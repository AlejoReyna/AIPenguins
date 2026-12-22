"""Dialogue providers: Claude, Moonshot/Kimi or a local simulated fallback.

The model only writes short chat text and can never execute anything in the game,
the cluster or the database: the only move from a reply is publishing it after
sanitization. ``ClaudeClient.converse`` can also offer the read-only lookups of
``tools.py``; this module never runs them. HTTP uses a bounded async transport: cancellation closes its socket
without blocking the packet reader or leaving worker threads in flight.

``HttpProvider`` owns what both paid APIs share (spend reservation, bounded
retries, timeout, semaphore, metrics); each client only knows its wire format.

Claude (``ClaudeClient``), Messages API reference at platform.claude.com:
- endpoint: POST {base_url}/messages with ``x-api-key`` and ``anthropic-version``;
- system text travels in the top-level ``system`` field, and the conversation
  must open with a user turn;
- Haiku 5.5 thinks by default and that counts toward ``max_tokens``, so short
  replies send ``thinking: {"type": "disabled"}``; it takes no sampling parameters.

Kimi (``MoonshotClient``), checked against the published Kimi OpenAPI:
- endpoint: POST {base_url}/chat/completions with Bearer API key;
- model ``kimi-k2.6`` accepts ``thinking: {"type": "disabled"}`` for short
  answers; ``"auto"`` omits the field for model families without it;
- no sampling parameters are overridden;
- ``max_completion_tokens`` bounds the reply length.
"""
import asyncio
from collections import deque
from dataclasses import dataclass
import json
import random
from .http_client import post_json

from . import metrics as metrics_mod
from . import spend as spend_mod

RETRIABLE_KINDS = frozenset({'http_429', 'http_5xx', 'network'})
# Refusals made locally by the spend ledger: nothing was sent to the provider.
LOCAL_KINDS = frozenset({'budget', 'budget_state'})


@dataclass(frozen=True)
class ToolUse:
    """The model asked for lookups instead of answering. ``calls``: ({id, name, args}, ...)."""
    calls: tuple


class ProviderError(Exception):
    """Provider failure classification; ``kind`` is a metric label."""

    KINDS = ('timeout', 'network', 'http_429', 'http_5xx', 'http_4xx', 'empty', 'budget', 'budget_state')

    def __init__(self, kind, detail=''):
        super().__init__(f'{kind}: {detail}')
        if kind not in self.KINDS:
            raise ValueError(f'unknown provider error kind {kind}')
        self.kind = kind


class HttpProvider:
    """Shared paid-provider behaviour.

    Retries are bounded (429/5xx/network only), concurrency is gated by a
    semaphore, and every request is timed out. Token usage is exposed when the
    provider reports it, always as ``prompt_tokens`` / ``completion_tokens`` /
    ``cached_tokens`` so the ledger and the metrics read one shape.
    """

    name = ''
    label = ''
    path = ''
    supports_tools = False

    def __init__(self, base_url, api_key, model,
                 max_completion_tokens=120, timeout=30.0, retries=2,
                 retry_wait=2.0, thinking='disabled', max_concurrent=2,
                 registry=None, metrics=None, ledger=None):
        if not api_key:
            raise ValueError(f'{self.label} API key is required in api mode')
        self.base_url = base_url.rstrip('/')
        self.api_key = str(api_key)
        self.model = model
        self.max_completion_tokens = int(max_completion_tokens)
        self.timeout = float(timeout)
        self.retries = max(0, int(retries))
        self.retry_wait = float(retry_wait)
        self.thinking = thinking
        self.semaphore = asyncio.Semaphore(max(1, int(max_concurrent)))
        # Metrics facade for this client: never None in the service.
        self.metrics = metrics
        # spend.SpendLedger: every attempt reserves a cost first (None in unit tests).
        self.ledger = ledger

    def _payload(self, messages, max_completion_tokens=None, **options):
        raise NotImplementedError

    def _credentials(self):
        """(Authorization value or None, extra headers)."""
        raise NotImplementedError

    def _read(self, document):
        """(reply text, normalized usage) from a decoded 200 body, or ProviderError."""
        raise NotImplementedError

    async def _reserve(self, messages, priority, max_completion_tokens=None, tools=()):
        """Hold the estimated cost of one attempt, or raise a ``budget*`` ProviderError."""
        if self.ledger is None:
            return None
        try:
            # Tool definitions are billed as input too.
            sized = [*messages, *({'content': json.dumps(tool)} for tool in tools)]
            estimate = self.ledger.estimate_micros(sized, self.max_completion_tokens if max_completion_tokens is None else max_completion_tokens)
            return self.ledger.reserve(priority, estimate)
        except spend_mod.SpendDenied as denied:
            kind = 'budget_state' if denied.reason == 'state' else 'budget'
            if self.metrics:
                await self.metrics.spend_denied(denied.reason)
                await self.metrics.ledger_state(self.ledger.state_ok)
            raise ProviderError(kind, f'spend ledger refused ({denied.reason})') from None
        except (OSError, TypeError, ValueError):
            raise ProviderError('budget_state', 'budget ledger unavailable') from None

    async def _request(self, messages, priority, max_completion_tokens=None, **options):
        attempt = 0
        while True:
            attempt += 1
            started = _loop_time()
            reservation = None
            usage = None
            try:
                # A retry is a new request: it reserves (and may be refused) again.
                reservation = await self._reserve(messages, priority, max_completion_tokens, options.get('tools', ()))
                authorization, headers = self._credentials()
                status, body = await asyncio.wait_for(
                    post_json(self.base_url + self.path, authorization,
                              json.dumps(self._payload(messages, max_completion_tokens, **options), ensure_ascii=True).encode(),
                              headers=headers),
                    timeout=self.timeout)
                if status != 200:
                    raise ProviderError(_classify_http(status), 'provider rejected request')
                parsed = self._parse(body)
                usage = parsed[1]
                if self.metrics:
                    await self.metrics.provider_ok(_loop_time() - started)
                return parsed
            except asyncio.TimeoutError:
                error = ProviderError('timeout', 'request exceeded timeout')
            except (OSError, asyncio.IncompleteReadError):
                error = ProviderError('network', 'connection failed')
            except (ValueError, UnicodeError, asyncio.LimitOverrunError):
                error = ProviderError('empty', 'invalid or oversized response')
            except ProviderError as cause:
                error = cause
            finally:
                if reservation is not None:
                    # Failed attempts (and cancellation) retain their estimate:
                    # the remote service may already have processed the request.
                    charged = self.ledger.settle(reservation, usage)
                    if self.metrics:
                        await self.metrics.spend(priority, charged)
                        await self.metrics.ledger_state(self.ledger.state_ok)
            # Our own refusals never reached the provider: they are counted by
            # the ledger metrics, not as provider failures.
            if self.metrics and error.kind not in LOCAL_KINDS:
                await self.metrics.provider_error(error.kind)
            if error.kind in RETRIABLE_KINDS and attempt <= self.retries:
                await asyncio.sleep(_jittered(self.retry_wait, attempt))
                continue
            raise error

    def _parse(self, body):
        document = json.loads(body.decode('utf-8'))
        if not isinstance(document, dict):
            raise ProviderError('empty', 'unexpected response shape')
        return self._read(document)

    async def complete(self, messages, priority=spend_mod.P0, max_completion_tokens=None):
        """Return (reply_text, usage) or raise ProviderError.

        ``priority`` is the spend class (P0 a human addressed the bot, P1 a model
        greeting, P2 bot-to-bot chatter); lower classes are switched off first.
        """
        return await self._complete(messages, priority, max_completion_tokens)

    async def _complete(self, messages, priority, max_completion_tokens, **options):
        if priority not in spend_mod.PRIORITIES:
            raise ValueError(f'unknown spend priority {priority!r}')
        if max_completion_tokens is not None and (type(max_completion_tokens) is not int or not 16 <= max_completion_tokens <= 2048):
            raise ValueError('event completion limit must be an integer from 16 to 2048')
        async with self.semaphore:
            reply, usage = await self._request(messages, priority, max_completion_tokens, **options)
        if self.metrics and usage:
            def count(key):
                try:
                    return max(0, int(usage.get(key) or 0))
                except (ValueError, TypeError, OverflowError):
                    return 0
            prompt = count('prompt_tokens')
            completion = count('completion_tokens')
            if prompt:
                await self.metrics.add(metrics_mod.PROVIDER_PROMPT_TOKENS, prompt)
            if completion:
                await self.metrics.add(metrics_mod.PROVIDER_COMPLETION_TOKENS, completion)
        return reply, usage


class MoonshotClient(HttpProvider):
    """OpenAI-compatible chat.completions client for the Kimi API."""

    name = 'moonshot'
    label = 'Moonshot'
    path = '/chat/completions'

    def __init__(self, base_url, api_key, model='kimi-k2.6', **settings):
        super().__init__(base_url, api_key, model, **settings)

    def _credentials(self):
        return 'Bearer ' + self.api_key, None

    def _payload(self, messages, max_completion_tokens=None):
        payload = {
            'model': self.model,
            'messages': messages,
            'max_completion_tokens': self.max_completion_tokens if max_completion_tokens is None else max_completion_tokens,
        }
        if self.thinking in ('enabled', 'disabled'):
            payload['thinking'] = {'type': self.thinking}
        return payload

    def _read(self, document):
        choices = document.get('choices')
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderError('empty', 'missing choices')
        message = choices[0].get('message')
        if not isinstance(message, dict) or not isinstance(message.get('content'), str) or not message['content'].strip():
            raise ProviderError('empty', 'missing content')
        usage = document.get('usage') or {}
        if not isinstance(usage, dict):
            usage = {}
        return message['content'], usage


class ClaudeClient(HttpProvider):
    """Claude Messages API client."""

    name = 'anthropic'
    label = 'Anthropic'
    path = '/messages'
    supports_tools = True
    API_VERSION = '2023-06-01'
    TOOL_TOKENS = 256  # a call plus its arguments needs more room than one chat line

    def __init__(self, base_url, api_key, model='claude-haiku-5-5', **settings):
        super().__init__(base_url, api_key, model, **settings)

    def _credentials(self):
        return None, {'x-api-key': self.api_key, 'anthropic-version': self.API_VERSION}

    async def converse(self, messages, tools, priority=spend_mod.P0, answer_now=False):
        """Like ``complete``, but the reply may be a :class:`ToolUse`.

        ``answer_now`` keeps the definitions (the history refers to them) and forbids
        another call, so a reply costs two completions at most.
        """
        return await self._complete(
            messages, priority, None if answer_now else max(self.max_completion_tokens, self.TOOL_TOKENS),
            tools=tuple(tools), answer_now=answer_now)

    def _payload(self, messages, max_completion_tokens=None, tools=(), answer_now=False):
        system, turns = [], []
        for item in messages:
            if item['role'] == 'system':
                system.append({'type': 'text', 'text': item['content']})
            elif turns or item['role'] == 'user':  # a trimmed memory may open with our own line
                turns.append({'role': item['role'], 'content': item['content']})
        payload = {
            'model': self.model,
            'max_tokens': self.max_completion_tokens if max_completion_tokens is None else max_completion_tokens,
            'messages': turns,
        }
        if system:
            payload['system'] = system
        if tools:
            payload['tools'] = list(tools)
            payload['tool_choice'] = {'type': 'none' if answer_now else 'auto'}
        if self.thinking in ('enabled', 'disabled'):
            payload['thinking'] = {'type': 'adaptive' if self.thinking == 'enabled' else 'disabled'}
        return payload

    def _read(self, document):
        if document.get('stop_reason') == 'refusal':
            raise ProviderError('empty', 'the model declined to answer')
        blocks = document.get('content')
        if not isinstance(blocks, list):
            raise ProviderError('empty', 'missing content')
        usage = self._usage(document.get('usage'))
        if document.get('stop_reason') == 'tool_use':
            calls = tuple({'id': block['id'], 'name': str(block.get('name')), 'args': block.get('input') or {}}
                          for block in blocks if isinstance(block, dict) and block.get('type') == 'tool_use'
                          and isinstance(block.get('id'), str))
            if not calls:
                raise ProviderError('empty', 'tool use without a call')
            return ToolUse(calls), usage
        reply = ''.join(block['text'] for block in blocks if isinstance(block, dict)
                        and block.get('type') == 'text' and isinstance(block.get('text'), str))
        if not reply.strip():
            raise ProviderError('empty', 'missing content')
        return _strip_fence(reply), usage

    @staticmethod
    def _usage(usage):
        """Claude reports cached input apart from ``input_tokens``; the ledger wants the total."""
        if not isinstance(usage, dict):
            return {}
        try:
            fresh, output = int(usage['input_tokens']), int(usage['output_tokens'])
            cached = int(usage.get('cache_read_input_tokens') or 0)
            written = int(usage.get('cache_creation_input_tokens') or 0)
        except (KeyError, TypeError, ValueError, OverflowError):
            return {}  # the ledger keeps its estimate
        return {'prompt_tokens': fresh + cached + written, 'completion_tokens': output, 'cached_tokens': cached}


def _strip_fence(reply):
    """Scenes and scripts parse the reply as JSON, so a Markdown fence around it is dropped."""
    lines = reply.strip().splitlines()
    if len(lines) >= 3 and lines[0] in ('```', '```json') and lines[-1] == '```':
        return '\n'.join(lines[1:-1])
    return reply


CLIENTS = {client.name: client for client in (MoonshotClient, ClaudeClient)}


def make_client(settings, **overrides):
    """The client for a ``config.ProviderConfig``; ``overrides`` replace single settings."""
    values = {key: getattr(settings, key) for key in (
        'base_url', 'api_key', 'model', 'max_completion_tokens', 'timeout', 'retries',
        'retry_wait', 'thinking', 'max_concurrent')}
    values.update(overrides)
    return CLIENTS[settings.name](**values)


class SimulatedProvider:
    """Deterministic stand-in used by tests: no network, no balance spent.

    Replies never echo player input. ``fail_kinds`` replays a failure scene:
    call 1 (index 0) raises fail_kinds[0], call 2 fail_kinds[1], and so on.
    """

    DEFAULT_REPLIES = (
        'Bienvenido a la isla del laboratorio. Pasea por el Muelle y saluda.',
        'Por el pueblo hay un salon de actividades; entre todos llegamos lejos.',
        'Si buscas aventuras, la agencia de espies guarda misiones secretas.',
    )

    def __init__(self, replies=None, latency=0.0, fail_kinds=None,
                 model='kimi-k2.6', max_completion_tokens=120, record_messages=True):
        self.replies = tuple(replies or self.DEFAULT_REPLIES)
        self.latency = float(latency)
        self.fail_kinds = list(fail_kinds or [])
        self.calls = 0
        self.messages_received = deque(maxlen=16)
        self.record_messages = record_messages
        self.model = model

    def next_reply(self):
        """Deterministic: fail_kinds replay first, then replies cycle in order."""
        if self.calls <= len(self.fail_kinds):
            # calls was already advanced past this failure index.
            raise ProviderError(self.fail_kinds[self.calls - 1], 'simulated failure')
        index = (self.calls - 1 - len(self.fail_kinds)) % len(self.replies)
        return self.replies[index]

    async def complete(self, messages, priority=spend_mod.P0, max_completion_tokens=None):
        self.calls += 1
        if self.record_messages:
            self.messages_received.append([dict(item) for item in messages])
        if self.latency:
            await asyncio.sleep(self.latency)
        return (self.next_reply(),
                {'prompt_tokens': 64, 'completion_tokens': 12})


def _loop_time():
    return asyncio.get_running_loop().time()


def _jittered(base, attempt):
    """Backoff jitter so sibling failures do not retry in lockstep."""
    cap = base * min(4.0, 2 ** max(0, attempt - 1))
    return random.uniform(0.3, 1.0) * cap


def _classify_http(status):
    if status == 429:
        return 'http_429'
    if 500 <= status <= 599:
        return 'http_5xx'
    return 'http_4xx'
