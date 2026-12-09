"""Metrics, the append-only payments log, rate limits and the replay cache.

All amounts are integer micro-USD (USDC has 6 decimals, so atomic units ==
micro-USD), the same unit as ``bots/spend.py``. The payments log never holds
the question, the reply or any player id, and writing it can never fail a
request: an error is logged and counted.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Histogram

log = logging.getLogger("x402_gateway")


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry(auto_describe=True)
        self.requests = Counter(
            "x402_requests_total",
            "Gateway responses by penguin, endpoint and status code.",
            ["penguin", "endpoint", "status"],
            registry=self.registry,
        )
        self.revenue = Counter(
            "x402_revenue_micros_total",
            "Settled USDC revenue in micro-USD.",
            ["penguin", "network"],
            registry=self.registry,
        )
        self.llm_cost = Counter(
            "x402_llm_cost_micros_total",
            "Reconciled LLM cost of paid questions in micro-USD (settled or not).",
            ["penguin"],
            registry=self.registry,
        )
        self.facilitator = Histogram(
            "x402_facilitator_duration_seconds",
            "Facilitator call latency.",
            ["op"],
            buckets=(0.1, 0.25, 0.5, 1, 2, 4, 8, 16),
            registry=self.registry,
        )
        self.settle_errors = Counter(
            "x402_settle_errors_total",
            "Failed settlements by reason.",
            ["reason"],
            registry=self.registry,
        )
        self.rate_limited = Counter(
            "x402_rate_limited_total",
            "Requests refused with 429 by scope (ip or payer).",
            ["scope"],
            registry=self.registry,
        )
        self.audit_errors = Counter(
            "x402_audit_write_errors_total",
            "payments.jsonl writes that failed.",
            registry=self.registry,
        )


class TimedFacilitator:
    """Facilitator proxy: latency histogram and settlement error counts."""

    def __init__(self, inner: Any, metrics: Metrics) -> None:
        self.inner = inner
        self.metrics = metrics

    def get_supported(self):
        return self.inner.get_supported()

    async def verify(self, payload, requirements):
        started = time.perf_counter()
        try:
            return await self.inner.verify(payload, requirements)
        finally:
            self.metrics.facilitator.labels("verify").observe(time.perf_counter() - started)

    async def settle(self, payload, requirements):
        started = time.perf_counter()
        try:
            result = await self.inner.settle(payload, requirements)
        except Exception:
            self.metrics.settle_errors.labels("exception").inc()
            raise
        finally:
            self.metrics.facilitator.labels("settle").observe(time.perf_counter() - started)
        if not result.success:
            self.metrics.settle_errors.labels(_label(result.error_reason or "unknown")).inc()
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def _label(value: str) -> str:
    cleaned = "".join(c if c.isalnum() or c == "_" else "_" for c in str(value).lower())
    return cleaned[:40] or "unknown"


@dataclass
class PaymentEvent:
    request_id: str
    penguin: str
    network: str
    pay_to: str
    payer: str | None
    amount_micros: int
    llm_cost_micros: int
    tx_hash: str | None
    status: str  # settled | handler_failed | settle_failed
    latency_ms: int
    endpoint: str = "ask"
    asset: str = "USDC"

    def document(self, now: dt.datetime) -> dict[str, Any]:
        return {
            "ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "request_id": self.request_id,
            "penguin": self.penguin,
            "endpoint": self.endpoint,
            "network": self.network,
            "asset": self.asset,
            "pay_to": self.pay_to,
            "payer": self.payer,
            "amount_micros": self.amount_micros,
            "llm_cost_micros": self.llm_cost_micros,
            "tx_hash": self.tx_hash,
            "status": self.status,
            "latency_ms": self.latency_ms,
        }


class PaymentLog:
    """``payments-YYYY-MM-DD.jsonl`` (UTC), mode 0600, one JSON object per line."""

    def __init__(self, directory: str, metrics: Metrics, clock=None) -> None:
        self.directory = Path(directory) if directory else None
        self.metrics = metrics
        self.clock = clock or (lambda: dt.datetime.now(dt.UTC))

    def write(self, event: PaymentEvent) -> bool:
        if self.directory is None:
            return False
        now = self.clock()
        path = self.directory / f"payments-{now:%Y-%m-%d}.jsonl"
        line = json.dumps(event.document(now), separators=(",", ":"), sort_keys=True) + "\n"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
            return True
        except OSError as error:
            # Never fails the request (the money already moved, or never will).
            self.metrics.audit_errors.inc()
            log.error("payments log write failed (%s)", type(error).__name__)
            return False


class RateLimiter:
    """Sliding-window counter per key, with a bounded number of keys."""

    def __init__(self, limit: int, window_s: float, max_keys: int = 10_000, clock=None) -> None:
        self.limit = limit
        self.window = window_s
        self.max_keys = max_keys
        self.clock = clock or time.monotonic
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def allow(self, key: str) -> bool:
        now = self.clock()
        hits = self._hits.pop(key, None) or deque()
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        allowed = len(hits) < self.limit
        if allowed:
            hits.append(now)
        self._hits[key] = hits
        while len(self._hits) > self.max_keys:
            self._hits.popitem(last=False)
        return allowed

    def retry_after(self, key: str) -> int:
        hits = self._hits.get(key)
        if not hits:
            return 1
        return max(1, int(hits[0] + self.window - self.clock()) + 1)


@dataclass
class CachedAnswer:
    # (path, payer, sha256(payment header), sha256(body)) of the settled request.
    fingerprint: tuple[str, str, str, str] | None
    status: int
    headers: list[tuple[bytes, bytes]]
    body: bytes
    stored_at: float


class ReplayCache:
    """Settled answers by EIP-3009 nonce (TTL 5 min), plus nonces still in flight.

    A client that lost the 200 after a successful settle can resend the same
    signed payment and get the same answer back, without a second LLM call or
    settlement. A concurrent duplicate is refused before verification.
    """

    def __init__(self, ttl_s: float = 300.0, max_entries: int = 2048, clock=None) -> None:
        self.ttl = ttl_s
        self.max_entries = max_entries
        self.clock = clock or time.monotonic
        self._answers: OrderedDict[str, CachedAnswer] = OrderedDict()
        self.inflight: set[str] = set()

    def get(self, nonce: str) -> CachedAnswer | None:
        self._expire()
        return self._answers.get(nonce)

    def put(self, nonce: str, answer: CachedAnswer) -> None:
        self._answers[nonce] = answer
        self._answers.move_to_end(nonce)
        while len(self._answers) > self.max_entries:
            self._answers.popitem(last=False)

    def _expire(self) -> None:
        cutoff = self.clock() - self.ttl
        while self._answers:
            nonce, answer = next(iter(self._answers.items()))
            if answer.stored_at >= cutoff:
                break
            del self._answers[nonce]
