from __future__ import annotations

import secrets

import pytest
from fastapi.testclient import TestClient
from x402.http.utils import decode_payment_required_header, encode_payment_signature_header
from x402.schemas import (
    PaymentPayload,
    SettleResponse,
    SupportedKind,
    SupportedResponse,
    VerifyResponse,
)

from x402_gateway.app import create_app
from x402_gateway.backend import AskResult, BackendError, StubBackend
from x402_gateway.config import BASE_SEPOLIA, Settings
from x402_gateway.observability import ReplayCache

PAY_TO = "0x1111111111111111111111111111111111111111"
PAYER = "0x2222222222222222222222222222222222222222"
TX_HASH = "0x" + "ab" * 32


class FakeFacilitator:
    """In-memory facilitator: records every call into a shared event log."""

    def __init__(self, events: list[str], *, verify_ok: bool = True, settle_ok: bool = True):
        self.events = events
        self.verify_ok = verify_ok
        self.settle_ok = settle_ok
        self.verify_calls = 0
        self.settle_calls = 0
        self.seen_pay_to: list[str] = []

    def get_supported(self) -> SupportedResponse:
        return SupportedResponse(
            kinds=[SupportedKind(x402_version=2, scheme="exact", network=BASE_SEPOLIA)]
        )

    async def verify(self, payload, requirements) -> VerifyResponse:
        self.verify_calls += 1
        self.events.append("verify")
        self.seen_pay_to.append(requirements.pay_to)
        if not self.verify_ok:
            return VerifyResponse(is_valid=False, invalid_reason="invalid_signature")
        return VerifyResponse(is_valid=True, payer=PAYER)

    async def settle(self, payload, requirements) -> SettleResponse:
        self.settle_calls += 1
        self.events.append("settle")
        if not self.settle_ok:
            return SettleResponse(
                success=False,
                error_reason="insufficient_funds",
                transaction="",
                network=requirements.network,
            )
        return SettleResponse(
            success=True, transaction=TX_HASH, network=requirements.network, payer=PAYER
        )


class RecordingBackend:
    def __init__(self, events: list[str], *, fail: BackendError | Exception | None = None):
        self.events = events
        self.fail = fail
        self.calls = 0
        self.payers: list[str | None] = []

    async def ask(self, penguin, question, caller_name, payer=None) -> AskResult:
        self.calls += 1
        self.payers.append(payer)
        self.events.append("handler")
        if self.fail is not None:
            raise self.fail
        return await StubBackend().ask(penguin, question, caller_name)


class Harness:
    def __init__(
        self,
        *,
        backend_fail=None,
        verify_ok=True,
        settle_ok=True,
        timeout_s=12.0,
        backend=None,
        settings=None,
        clock=None,
        **overrides,
    ):
        self.events: list[str] = []
        limits = {"ip_ask_per_minute": 1000, "ip_other_per_minute": 1000, "payer_per_hour": 1000}
        limits.update(overrides)
        self.settings = settings or Settings.single(PAY_TO, backend_timeout_s=timeout_s, **limits)
        self.facilitator = FakeFacilitator(self.events, verify_ok=verify_ok, settle_ok=settle_ok)
        self.backend = backend or RecordingBackend(self.events, fail=backend_fail)
        self.replay = ReplayCache(clock=clock)
        self.app = create_app(
            self.settings, self.backend, self.facilitator, clock=clock, replay=self.replay
        )
        self.client = TestClient(self.app)

    def path(self, penguin="lolaritmo"):
        return f"/penguins/{penguin}/ask"

    def challenge(self, penguin="lolaritmo"):
        response = self.client.post(self.path(penguin), json={"question": "hola"})
        assert response.status_code == 402, response.text
        return decode_payment_required_header(response.headers["payment-required"])

    def signed_header(self, penguin="lolaritmo", payer=PAYER, nonce=None, signature=None):
        required = self.challenge(penguin)
        payload = PaymentPayload(
            x402_version=2,
            resource=required.resource,
            accepted=required.accepts[0],
            payload={
                "signature": signature or "0x" + "00" * 65,
                "authorization": {"from": payer, "nonce": nonce or "0x" + secrets.token_hex(32)},
            },
        )
        return encode_payment_signature_header(payload)

    def paid_ask(self, body=None, penguin="lolaritmo", header=None, **sign):
        header = header or self.signed_header(penguin, **sign)
        return self.client.post(
            self.path(penguin),
            json=body if body is not None else {"question": "¿Tu paso favorito?"},
            headers={"PAYMENT-SIGNATURE": header},
        )


@pytest.fixture
def harness() -> Harness:
    return Harness()
