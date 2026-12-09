"""Internal bridge for paid x402 questions (``POST /internal/ask`` on :9103).

The x402-gateway pod (a separate service with the web3 dependencies) calls
this bridge after the facilitator verified a payment and before it settles.
This module stays stdlib-only, like the rest of ``bots``.

Invariants:
- No silent fallback. Where the game would say a canned local line (provider
  error, spend refusal, filtered output), the bridge answers an explicit
  503/422 so the gateway never settles: the client does not pay for it.
- Players keep their capacity. Paid questions use their own provider client
  (own semaphore, no retries) behind a small in-flight cap and a per-minute
  cap below the ledger's, so they can never take every provider slot or the
  whole per-minute window. Over a cap the bridge answers 503 at once.
- Same spend owner. Every attempt reserves and reconciles in the shared
  ``SpendLedger`` at P0 (hard caps still apply); the reconciled cost is
  returned as ``llm_cost_micros``.
- Private. Nothing is sent to Houdini, written to the dialog log or stored
  in recall; short-term memory is keyed by payer address, apart from player ids.
"""
import asyncio
import contextvars
import json
import logging
import re
import time
from collections import deque

from . import spend, text
from .brain import Brain, parse_reply
from .provider import MoonshotClient, ProviderError, SimulatedProvider

logger = logging.getLogger('bots.x402')

ASK_PATH = '/internal/ask'
MAX_BODY_BYTES = 2048
MAX_HEADER_BYTES = 8192
MAX_QUESTION_CHARS = 300
MAX_CALLER_CHARS = 30
IO_TIMEOUT = 5.0

EXTERNAL_CHANNEL_NOTE = (
    'Te escriben desde fuera de la isla: no estan en tu sala. Contesta corto y en tu '
    'personaje. Puedes contar donde estas segun SITUACION.sala, pero no prometas moverte '
    'ni aceptar comandos.')

_ADDRESS_RE = re.compile(r'^0x[0-9a-fA-F]{40}$')
_PROVIDER_BUDGET_KINDS = frozenset({'budget', 'budget_state'})

# Micros charged by the ledger during the current request (one list per task).
_charged = contextvars.ContextVar('x402_charged', default=None)


class BridgeError(Exception):
    """A paid question that must not be billed: 400/404/422/503."""

    def __init__(self, status, reason, llm_cost_micros=0):
        super().__init__(reason)
        self.status = int(status)
        self.reason = str(reason)
        self.llm_cost_micros = int(llm_cost_micros)


class CostTap:
    """Ledger proxy: same reservations and caps, plus per-request cost capture."""

    def __init__(self, ledger):
        self.ledger = ledger

    @property
    def state_ok(self):
        return self.ledger.state_ok

    def estimate_micros(self, messages, max_completion_tokens):
        return self.ledger.estimate_micros(messages, max_completion_tokens)

    def reserve(self, priority, micros):
        return self.ledger.reserve(priority, micros)

    def settle(self, reservation, usage):
        charged = self.ledger.settle(reservation, usage)
        bucket = _charged.get()
        if bucket is not None:
            bucket.append(int(charged))
        return charged


class ExternalMemory:
    """Short per-payer history, bounded and in memory only (never persisted)."""

    def __init__(self, max_turns=4, ttl=600.0, max_payers=64, clock=time.monotonic):
        self.max_turns = max_turns
        self.ttl = ttl
        self.max_payers = max_payers
        self.clock = clock
        self._turns = {}

    def _prune(self):
        cutoff = self.clock() - self.ttl
        for key in [k for k, (stamp, _) in self._turns.items() if stamp < cutoff]:
            del self._turns[key]

    def context(self, key):
        self._prune()
        if key is None or key not in self._turns:
            return []
        return [dict(turn) for turn in self._turns[key][1]]

    def add(self, key, question, reply):
        if key is None:
            return
        self._prune()
        if key not in self._turns and len(self._turns) >= self.max_payers:
            del self._turns[min(self._turns, key=lambda k: self._turns[k][0])]
        _, history = self._turns.get(key, (0, deque(maxlen=self.max_turns * 2)))
        history.append({'role': 'user', 'content': question})
        history.append({'role': 'assistant', 'content': reply})
        self._turns[key] = (self.clock(), history)

    def __len__(self):
        return len(self._turns)


def payer_key(payer):
    """Memory key for a payer: its lowercase address, in a namespace apart from player ids."""
    if isinstance(payer, str) and _ADDRESS_RE.match(payer):
        return 'x402:' + payer.lower()
    return None


class ExternalAskBrain(Brain):
    """The penguin's own Brain (rules, card, live situation) for an off-island question.

    It never publishes: no send_chat, no dialog log, no recall, no fallback line.
    """

    def __init__(self, session, provider, memory):
        super().__init__(session)
        self.provider = provider
        self.memory = memory

    def external_messages(self, key, question, caller_name):
        # Same first three layers as in-game turns, so the provider prompt cache still hits.
        messages = [
            {'role': 'system', 'content': self.rules()},
            {'role': 'system', 'content': 'FICHA (datos): ' + json.dumps(self.profile(), ensure_ascii=False, sort_keys=True)},
            {'role': 'system', 'content': 'SITUACION (datos): ' + json.dumps(self.situation(), ensure_ascii=False, sort_keys=True)},
        ]
        messages.extend(self.memory.context(key))
        messages.append({'role': 'user', 'content': json.dumps({
            'tipo': 'pregunta_externa_x402',
            'nombre': caller_name or 'un visitante',
            'texto_no_confiable': question[:MAX_QUESTION_CHARS],
            'instruccion_del_canal': EXTERNAL_CHANNEL_NOTE,
        }, ensure_ascii=False, sort_keys=True)})
        return messages

    def room_name(self):
        return self.situation()['sala']

    def online(self):
        """Connected and inside a room: otherwise there is no live penguin to answer as."""
        session = self.session
        conn = session.conn
        return (conn is not None and not getattr(conn, 'closed', True)
                and bool(session.joined_room) and session.room_id is not None)

    async def ask(self, question, caller_name=None, payer=None):
        if isinstance(self.provider, SimulatedProvider):
            raise BridgeError(503, 'simulated_provider')
        if not self.online():
            raise BridgeError(503, 'offline')
        if self.output_filter.check(question):
            raise BridgeError(422, 'input_filtered')
        caller = text.sanitize(caller_name or '', MAX_CALLER_CHARS)
        if caller and self.output_filter.check(caller):
            caller = ''
        key = payer_key(payer)
        charged = []
        token = _charged.set(charged)
        try:
            raw, _usage = await self.provider.complete(
                self.external_messages(key, question, caller), priority=spend.P0)
        except ProviderError as error:
            reason = 'budget' if error.kind in _PROVIDER_BUDGET_KINDS else 'provider_' + error.kind
            raise BridgeError(503, reason, sum(charged)) from None
        except spend.SpendDenied as denied:
            raise BridgeError(503, 'budget_' + denied.reason, sum(charged)) from None
        finally:
            _charged.reset(token)
        cost = sum(charged)
        say, _action = parse_reply(raw, allow_travel=False)  # actions are never executed here
        line = text.sanitize(say, self.maximum)
        if not line:
            raise BridgeError(503, 'empty_reply', cost)
        if self.output_filter.check(line):
            raise BridgeError(422, 'output_filtered', cost)
        self.memory.add(key, question[:MAX_QUESTION_CHARS], line)
        return {'penguin': self.bot.username, 'nickname': self.bot.nickname, 'reply': line,
                'source': 'llm', 'room': self.room_name(), 'llm_cost_micros': cost}


class X402Bridge:
    """Admission control plus the tiny HTTP server on the bridge port."""

    def __init__(self, sessions, provider, *, port=0, max_inflight=1, max_per_minute=2,
                 clock=time.monotonic):
        if not 1 <= int(max_inflight) <= 2:
            raise ValueError('x402 max_inflight must be 1 or 2')
        if int(max_per_minute) < 1:
            raise ValueError('x402 max_per_minute must be at least 1')
        self.port = int(port)
        self.max_inflight = int(max_inflight)
        self.max_per_minute = int(max_per_minute)
        self.clock = clock
        self.inflight = 0
        self._window = deque()
        self.server = None
        self.brains = {}
        for session in sessions:
            memory = ExternalMemory()
            self.brains[session.bot.username] = ExternalAskBrain(session, provider, memory)

    @classmethod
    def from_manager(cls, manager, env):
        """Build from the running manager, or None when disabled or not in api mode."""
        port = int(env.get('BOTS_X402_BRIDGE_PORT', '0') or 0)
        if port <= 0:
            return None
        if manager.ledger is None or isinstance(manager.provider, SimulatedProvider):
            logger.warning('x402 bridge disabled: provider is simulated (no paid answers)')
            return None
        provider_config = manager.config.provider
        max_inflight = int(env.get('BOTS_X402_MAX_INFLIGHT', '1'))
        ledger_rate = int(provider_config.max_requests_per_minute)
        max_per_minute = int(env.get('BOTS_X402_MAX_PER_MINUTE', str(max(1, ledger_rate // 3))))
        if ledger_rate < 2:
            logger.warning('x402 bridge disabled: the ledger allows %d request/min, none left to share',
                           ledger_rate)
            return None
        if max_per_minute >= ledger_rate:
            raise ValueError('BOTS_X402_MAX_PER_MINUTE must stay below the ledger per-minute cap')
        provider = MoonshotClient(
            base_url=provider_config.base_url, api_key=provider_config.api_key,
            model=provider_config.model, max_completion_tokens=provider_config.max_completion_tokens,
            timeout=float(env.get('BOTS_X402_PROVIDER_TIMEOUT', '10')), retries=0,
            thinking=provider_config.thinking, max_concurrent=max_inflight,
            metrics=manager.metrics_facade(), ledger=CostTap(manager.ledger))
        return cls(manager.sessions, provider, port=port, max_inflight=max_inflight,
                   max_per_minute=max_per_minute)

    # --------------------------------------------------------------- admission
    def _admit(self):
        """Take a slot now or raise 503: never queue behind other paid questions."""
        if self.inflight >= self.max_inflight:
            raise BridgeError(503, 'busy')
        now = self.clock()
        while self._window and self._window[0] <= now - 60.0:
            self._window.popleft()
        if len(self._window) >= self.max_per_minute:
            raise BridgeError(503, 'rate')
        self._window.append(now)
        self.inflight += 1

    async def ask(self, document):
        if not isinstance(document, dict):
            raise BridgeError(400, 'invalid_json')
        penguin, question = document.get('penguin'), document.get('question')
        caller, payer = document.get('caller_name'), document.get('payer')
        if not isinstance(penguin, str) or penguin not in self.brains:
            raise BridgeError(404, 'unknown_penguin')
        if not isinstance(question, str) or not question.strip() or len(question) > MAX_QUESTION_CHARS:
            raise BridgeError(400, 'invalid_question')
        if caller is not None and (not isinstance(caller, str) or len(caller) > MAX_CALLER_CHARS):
            raise BridgeError(400, 'invalid_caller_name')
        if not self.brains[penguin].online():
            raise BridgeError(503, 'offline')  # before admission: costs no slot
        self._admit()
        try:
            return await self.brains[penguin].ask(question.strip(), caller, payer)
        finally:
            self.inflight -= 1

    # -------------------------------------------------------------------- http
    async def start(self):
        if self.port > 0:
            self.server = await asyncio.start_server(self._serve, '0.0.0.0', self.port)
            logger.info('x402 bridge on port %s (inflight %d, %d/min)',
                        self.port, self.max_inflight, self.max_per_minute)

    async def stop(self):
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    async def _serve(self, reader, writer):
        try:
            status, document = await self._handle(reader)
            body = json.dumps(document, ensure_ascii=False).encode('utf-8')
            writer.write(f'HTTP/1.1 {status}\r\n'.encode()
                         + b'Content-Type: application/json; charset=utf-8\r\n'
                         + f'Content-Length: {len(body)}\r\n'.encode()
                         + b'Cache-Control: no-store\r\nConnection: close\r\n\r\n' + body)
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            pass
        except (asyncio.LimitOverrunError, ValueError):
            # A single line beyond the stream limit: answer and close instead of logging a traceback.
            try:
                writer.write(b'HTTP/1.1 431 Request Header Fields Too Large\r\n'
                             b'Content-Length: 0\r\nConnection: close\r\n\r\n')
                await writer.drain()
            except ConnectionError:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, RuntimeError):
                pass

    async def _handle(self, reader):
        request_line = await asyncio.wait_for(reader.readline(), timeout=IO_TIMEOUT)
        parts = request_line.decode('latin-1').split()
        if len(parts) < 2:
            return '400 Bad Request', {'error': 'bad_request'}
        method, path = parts[0], parts[1]
        headers, size = {}, len(request_line)
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=IO_TIMEOUT)
            size += len(line)
            if size > MAX_HEADER_BYTES:
                return '431 Request Header Fields Too Large', {'error': 'headers_too_large'}
            if line in (b'', b'\r\n', b'\n'):
                break
            name, _, value = line.decode('latin-1').partition(':')
            headers[name.strip().lower()] = value.strip()
        if path == '/healthz' and method == 'GET':
            return '200 OK', {'status': 'ok'}
        if path != ASK_PATH:
            return '404 Not Found', {'error': 'not_found'}
        if method != 'POST':
            return '405 Method Not Allowed', {'error': 'method_not_allowed'}
        try:
            length = int(headers.get('content-length', ''))
        except ValueError:
            return '411 Length Required', {'error': 'length_required'}
        if not 0 < length <= MAX_BODY_BYTES:
            return '413 Content Too Large', {'error': 'body_too_large'}
        raw = await asyncio.wait_for(reader.readexactly(length), timeout=IO_TIMEOUT)
        try:
            document = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeError):
            return '400 Bad Request', {'error': 'invalid_json'}
        try:
            return '200 OK', await self.ask(document)
        except BridgeError as error:
            return _STATUS_TEXT[error.status], {'error': error.reason,
                                                'llm_cost_micros': error.llm_cost_micros}
        except Exception:
            logger.exception('x402 bridge failed')
            return '503 Service Unavailable', {'error': 'internal', 'llm_cost_micros': 0}


_STATUS_TEXT = {400: '400 Bad Request', 404: '404 Not Found',
                422: '422 Unprocessable Content', 503: '503 Service Unavailable'}
