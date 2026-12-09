"""Outer ASGI layer, in front of the payment middleware.

Everything here runs *before* the facilitator's ``/verify`` (so a refused
request is never charged): per-IP rate limit, unknown penguin (404), body
size and input checks (400/422), replay of an already-settled payment and
refusal of a duplicate still in flight. After the response it does the
accounting: metrics and one ``payments.jsonl`` line per verified payment.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import time
import uuid
from typing import Any
from urllib.parse import unquote

from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.responses import JSONResponse, Response
from x402.http.utils import decode_payment_response_header, decode_payment_signature_header

from .config import MAX_BODY_BYTES, Settings
from .moderation import InputRejected, check_ask
from .observability import CachedAnswer, Metrics, PaymentEvent, PaymentLog, RateLimiter, ReplayCache

_ASK_RE = re.compile(r"^/penguins/([^/]+)/ask$")

# Keys this layer reads from the shared ASGI scope state, written by the ask handler.
STATE_HANDLED = "x402_handled"
STATE_HANDLER_STATUS = "x402_handler_status"
STATE_PAYER = "x402_payer"
STATE_LLM_COST = "x402_llm_cost_micros"


def _normalized(path: str) -> str:
    """The loosest form a router could match: case, repeated and trailing slashes ignored."""
    # casefold, not lower: the SDK matches routes with re.IGNORECASE, where "ſ" == "s".
    return re.sub(r"/+", "/", path).casefold().rstrip("/") or "/"


def classify(path: str, raw_path: str | None = None) -> tuple[str, str | None]:
    """(endpoint, penguin name). For ``ask``, the name is None unless the path is canonical.

    Anything a router or the payment middleware might treat as an ask route
    (``/ask/``, ``/Ask``, ``//penguins``, ``%61``-encoded letters...) counts as
    ``ask``; only the exact, unencoded ``/penguins/<name>/ask`` gets a name.
    Non-canonical variants are refused before payment instead of reaching a
    redirect, which the middleware would settle (it only skips status >= 400).
    """
    candidates = (path, unquote(raw_path) if raw_path is not None else path)
    if any(_ASK_RE.match(_normalized(candidate)) for candidate in candidates):
        exact = _ASK_RE.match(path)
        canonical = exact is not None and (raw_path is None or raw_path == path)
        return "ask", exact.group(1) if canonical else None
    if path == "/penguins":
        return "penguins", None
    if path in ("/healthz", "/metrics"):
        return path[1:], None
    return "other", None


def nonce_of(header: str | None) -> tuple[str, str] | None:
    """(EIP-3009 nonce, lowercase payer) from a payment header, or None."""
    if not header:
        return None
    try:
        payload = decode_payment_signature_header(header)
    except Exception:  # noqa: BLE001 - malformed headers are the middleware's to reject
        return None
    authorization = getattr(payload, "payload", {}).get("authorization")
    if not isinstance(authorization, dict):
        return None
    nonce, payer = authorization.get("nonce"), authorization.get("from")
    if not (isinstance(nonce, str) and 0 < len(nonce) <= 130 and isinstance(payer, str)):
        return None
    return nonce, payer.lower()


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


class Guard:
    def __init__(
        self,
        app: Any,
        *,
        settings: Settings,
        metrics: Metrics,
        payment_log: PaymentLog,
        replay: ReplayCache,
        clock=None,
    ) -> None:
        self.app = app
        self.settings = settings
        self.metrics = metrics
        self.payment_log = payment_log
        self.replay = replay
        self.clock = clock or time.monotonic
        self.ask_limit = RateLimiter(settings.ip_ask_per_minute, 60.0, clock=self.clock)
        self.other_limit = RateLimiter(settings.ip_other_per_minute, 60.0, clock=self.clock)

    def client_ip(self, scope: dict, headers: dict[str, str]) -> str:
        if self.settings.trust_cf_connecting_ip:
            forwarded = headers.get("cf-connecting-ip", "")
            try:
                return str(ipaddress.ip_address(forwarded.strip()))
            except ValueError:
                pass
        client = scope.get("client")
        return client[0] if client else "unknown"

    async def __call__(self, scope: dict, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        raw = scope.get("raw_path")
        endpoint, name = classify(scope["path"], raw.decode("latin-1") if raw else None)
        penguin = self.settings.penguin(name) if name else None
        label = penguin.username if penguin else ("unknown" if endpoint == "ask" else "-")
        status_box = {"status": 500}

        async def counted_send(message):
            if message["type"] == "http.response.start":
                status_box["status"] = message["status"]
            await send(message)

        try:
            await self._dispatch(scope, receive, counted_send, endpoint, name, penguin)
        finally:
            self.metrics.requests.labels(label, endpoint, str(status_box["status"])).inc()

    async def _dispatch(self, scope, receive, send, endpoint, name, penguin) -> None:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}

        if endpoint == "healthz":
            await self.app(scope, receive, send)
            return
        if endpoint == "metrics":
            # Prometheus scrapes in-cluster; anything that came through Cloudflare is public.
            if "cf-connecting-ip" in headers or "cf-ray" in headers:
                await JSONResponse({"detail": "Not Found"}, 404)(scope, receive, send)
            else:
                body = generate_latest(self.metrics.registry)
                await Response(body, media_type=CONTENT_TYPE_LATEST)(scope, receive, send)
            return

        ip = self.client_ip(scope, headers)
        limiter = self.ask_limit if endpoint == "ask" else self.other_limit
        if not limiter.allow(ip):
            self.metrics.rate_limited.labels("ip").inc()
            response = JSONResponse(
                {"error": "rate_limited"},
                429,
                headers={"Retry-After": str(limiter.retry_after(ip))},
            )
            await response(scope, receive, send)
            return

        if endpoint != "ask":
            await self.app(scope, receive, send)
            return
        if penguin is None:
            # Unknown penguin or a non-canonical spelling of a known one: never reaches payment.
            await JSONResponse({"error": "unknown_penguin"}, 404)(scope, receive, send)
            return
        if scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            await JSONResponse({"error": "json_required"}, 415)(scope, receive, send)
            return

        body = await self._read_body(scope, receive, send, headers)
        if body is None:
            return
        try:
            check_ask(json.loads(body.decode("utf-8")), self.settings.blocklist)
        except (ValueError, UnicodeError):
            await JSONResponse({"error": "invalid_json"}, 400)(scope, receive, send)
            return
        except InputRejected as rejected:
            await JSONResponse({"error": rejected.reason}, rejected.status)(scope, receive, send)
            return

        signature = headers.get("payment-signature") or headers.get("x-payment")
        identity = nonce_of(signature)
        nonce = identity[0] if identity else None
        fingerprint = (
            (scope["path"], identity[1], _digest(signature.encode()), _digest(body))
            if identity
            else None
        )
        if nonce is not None:
            cached = self.replay.get(nonce)
            if cached is not None:
                # The nonce is public once settled (it is on-chain): re-deliver only to
                # the exact same signed payment, payer, path and question.
                if cached.fingerprint != fingerprint:
                    await JSONResponse({"error": "nonce_already_used"}, 409)(scope, receive, send)
                    return
                await send(
                    {
                        "type": "http.response.start",
                        "status": cached.status,
                        "headers": cached.headers,
                    }
                )
                await send({"type": "http.response.body", "body": cached.body})
                return
            if nonce in self.replay.inflight:
                await JSONResponse({"error": "duplicate_in_flight"}, 409)(scope, receive, send)
                return
            self.replay.inflight.add(nonce)
        try:
            await self._paid(scope, body, receive, send, penguin, nonce, fingerprint)
        finally:
            if nonce is not None:
                self.replay.inflight.discard(nonce)

    async def _read_body(self, scope, receive, send, headers) -> bytes | None:
        try:
            declared = int(headers.get("content-length", "0") or 0)
        except ValueError:
            declared = 0
        if declared > MAX_BODY_BYTES:
            await JSONResponse({"error": "body_too_large"}, 413)(scope, receive, send)
            return None
        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return None
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > MAX_BODY_BYTES:
                await JSONResponse({"error": "body_too_large"}, 413)(scope, receive, send)
                return None
            chunks.append(chunk)
            if not message.get("more_body", False):
                return b"".join(chunks)

    async def _paid(self, scope, body, receive, send, penguin, nonce, fingerprint) -> None:
        started = time.perf_counter()
        request_id = "req_" + uuid.uuid4().hex[:20]
        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        captured: dict[str, Any] = {"status": 500, "headers": [], "body": []}

        async def capture_send(message):
            if message["type"] == "http.response.start":
                captured["status"] = message["status"]
                captured["headers"] = list(message.get("headers", []))
            elif message["type"] == "http.response.body":
                captured["body"].append(message.get("body", b""))
            await send(message)

        scope.setdefault("state", {})
        await self.app(scope, replay_receive, capture_send)
        self._account(scope, penguin, nonce, fingerprint, request_id, started, captured)

    def _account(self, scope, penguin, nonce, fingerprint, request_id, started, captured) -> None:
        state = scope.get("state") or {}
        if not state.get(STATE_HANDLED):
            return  # no verified payment reached the handler: nothing to record
        cost = int(state.get(STATE_LLM_COST) or 0)
        if cost:
            self.metrics.llm_cost.labels(penguin.username).inc(cost)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in captured["headers"]}
        settlement = None
        if "payment-response" in headers:
            try:
                settlement = decode_payment_response_header(headers["payment-response"])
            except Exception:  # noqa: BLE001
                settlement = None
        handler_status = int(state.get(STATE_HANDLER_STATUS) or 0)
        if captured["status"] == 200 and settlement is not None and settlement.success:
            status, tx_hash = "settled", settlement.transaction
            self.metrics.revenue.labels(penguin.username, self.settings.network).inc(
                penguin.price_atomic
            )
            if nonce is not None:
                self.replay.put(
                    nonce,
                    CachedAnswer(
                        fingerprint,
                        200,
                        captured["headers"],
                        b"".join(captured["body"]),
                        self.clock(),
                    ),
                )
        elif handler_status >= 400:
            status, tx_hash = "handler_failed", None
        else:
            status, tx_hash = "settle_failed", None
        self.payment_log.write(
            PaymentEvent(
                request_id=request_id,
                penguin=penguin.username,
                network=self.settings.network,
                pay_to=penguin.pay_to,
                payer=state.get(STATE_PAYER),
                amount_micros=penguin.price_atomic if status == "settled" else 0,
                llm_cost_micros=cost,
                tx_hash=tx_hash,
                status=status,
                latency_ms=int((time.perf_counter() - started) * 1000),
            )
        )
