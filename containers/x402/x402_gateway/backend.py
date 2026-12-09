"""Answer backends for paid questions.

The gateway only settles a payment when the backend returns a real answer.
Any failure must surface as :class:`BackendError` (mapped to 503/422 by the
app), never as a canned line with 200: the client must not pay for it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class AskResult:
    reply: str
    source: str
    room: str | None = None
    llm_cost_micros: int = 0


class BackendError(Exception):
    """The backend could not produce a billable answer."""

    def __init__(self, status: int, reason: str) -> None:
        if status not in (422, 503):
            raise ValueError("BackendError status must be 422 or 503")
        super().__init__(reason)
        self.status = status
        self.reason = reason


class AskBackend(Protocol):
    async def ask(self, penguin: str, question: str, caller_name: str | None) -> AskResult: ...


class StubBackend:
    """Deterministic local answers, for tests and testnet bring-up only.

    Settings refuses this backend outside Base Sepolia.
    """

    async def ask(self, penguin: str, question: str, caller_name: str | None) -> AskResult:
        who = caller_name or "crack"
        return AskResult(
            reply=f"¡Hola, {who}! Aquí en la pista no se para. ¿Te animas a un giro?",
            source="stub",
            room="Disco",
        )
