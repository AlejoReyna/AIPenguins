"""Answer backends for paid questions.

The gateway only settles a payment when the backend returns a real answer.
Any failure must surface as :class:`BackendError` (mapped to 503/422 by the
app), never as a canned line with 200: the client must not pay for it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import httpx


@dataclass(frozen=True)
class AskResult:
    reply: str
    source: str
    room: str | None = None
    llm_cost_micros: int = 0


class BackendError(Exception):
    """The backend could not produce a billable answer."""

    def __init__(self, status: int, reason: str, llm_cost_micros: int = 0) -> None:
        if status not in (422, 503):
            raise ValueError("BackendError status must be 422 or 503")
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.llm_cost_micros = llm_cost_micros


class AskBackend(Protocol):
    async def ask(
        self, penguin: str, question: str, caller_name: str | None, payer: str | None = None
    ) -> AskResult: ...


class StubBackend:
    """Deterministic local answers, for tests and testnet bring-up only.

    Settings refuses this backend outside Base Sepolia.
    """

    async def ask(
        self, penguin: str, question: str, caller_name: str | None, payer: str | None = None
    ) -> AskResult:
        who = caller_name or "crack"
        return AskResult(
            reply=f"¡Hola, {who}! Aquí en la pista no se para. ¿Te animas a un giro?",
            source="stub",
            room=None,
        )


class BridgeBackend:
    """Calls the stdlib bridge inside the bots pod (``POST {url}/internal/ask``).

    Only a 200 with ``source == "llm"`` and a non-empty reply is billable. A
    422 from the bridge stays 422; anything else (busy, budget, provider error,
    timeout, unreachable, malformed) is 503.
    """

    def __init__(self, base_url: str, timeout_s: float, client: httpx.AsyncClient | None = None):
        self.url = base_url.rstrip("/") + "/internal/ask"
        self.client = client or httpx.AsyncClient(timeout=timeout_s)

    async def ask(
        self, penguin: str, question: str, caller_name: str | None, payer: str | None = None
    ) -> AskResult:
        body = {"penguin": penguin, "question": question, "caller_name": caller_name}
        if payer:
            body["payer"] = payer
        try:
            response = await self.client.post(self.url, json=body)
        except httpx.HTTPError as error:
            raise BackendError(503, "bridge_unreachable") from error
        try:
            document = response.json()
        except ValueError:
            document = {}
        if not isinstance(document, dict):
            document = {}
        spent = document.get("llm_cost_micros")
        spent = spent if isinstance(spent, int) and spent >= 0 else 0
        if response.status_code == 422:
            raise BackendError(422, str(document.get("error", "unprocessable")), spent)
        if response.status_code != 200:
            raise BackendError(
                503, str(document.get("error", f"bridge_{response.status_code}")), spent
            )
        reply, source = document.get("reply"), document.get("source")
        if source != "llm" or not isinstance(reply, str) or not reply.strip():
            raise BackendError(503, "bridge_not_llm")
        cost = document.get("llm_cost_micros")
        return AskResult(
            reply=reply,
            source="llm",
            room=document.get("room") if isinstance(document.get("room"), str) else None,
            llm_cost_micros=cost if isinstance(cost, int) and cost >= 0 else 0,
        )
