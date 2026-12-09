from __future__ import annotations

import asyncio

import pytest
from conftest import PAY_TO, TX_HASH, Harness
from x402.http.utils import decode_payment_response_header

from x402_gateway.app import build_routes
from x402_gateway.backend import BackendError
from x402_gateway.config import (
    BASE_MAINNET,
    BASE_SEPOLIA,
    MAX_DESCRIPTION_CHARS,
    ConfigError,
    Settings,
)

BASE_SEPOLIA_USDC = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"


# --- F1-06: free catalog and health -------------------------------------------------


def test_healthz_is_free(harness):
    response = harness.client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert harness.facilitator.verify_calls == 0


def test_catalog_is_free_and_lists_lolaritmo(harness):
    response = harness.client.get("/penguins")
    assert response.status_code == 200
    assert "payment-required" not in response.headers
    (penguin,) = response.json()["penguins"]
    assert penguin["username"] == "lolaritmo"
    assert penguin["pay_to"] == PAY_TO
    assert penguin["network"] == BASE_SEPOLIA
    assert penguin["price_usd"] == "$0.01"
    assert harness.facilitator.verify_calls == 0


# --- F1-03: unpaid request gets a 402 challenge -------------------------------------


def test_unpaid_ask_gets_402_with_pay_to_network_and_price(harness):
    response = harness.client.post("/penguins/lolaritmo/ask", json={"question": "hola"})
    assert response.status_code == 402
    required = harness.challenge()
    assert required.x402_version == 2
    (option,) = required.accepts
    assert option.scheme == "exact"
    assert option.network == BASE_SEPOLIA
    assert option.pay_to == PAY_TO
    assert option.amount == "10000"
    assert option.asset.lower() == BASE_SEPOLIA_USDC.lower()
    assert harness.backend.calls == 0
    assert harness.facilitator.verify_calls == 0
    assert harness.facilitator.settle_calls == 0


# --- F1-04: paid request ------------------------------------------------------------


def test_paid_ask_verifies_then_answers_then_settles(harness):
    response = harness.paid_ask()
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["penguin"] == "lolaritmo"
    assert body["reply"]
    assert body["payment"] == {
        "network": BASE_SEPOLIA,
        "pay_to": PAY_TO,
        "amount_usd": "0.01",
        "amount_atomic": "10000",
    }
    settled = decode_payment_response_header(response.headers["payment-response"])
    assert settled.success is True
    assert settled.transaction == TX_HASH
    assert harness.events == ["verify", "handler", "settle"]
    assert harness.facilitator.seen_pay_to == [PAY_TO]


def test_rejected_signature_never_reaches_handler():
    harness = Harness(verify_ok=False)
    response = harness.paid_ask()
    assert response.status_code == 402
    assert harness.backend.calls == 0
    assert harness.facilitator.settle_calls == 0


def test_failed_settlement_withholds_the_answer():
    harness = Harness(settle_ok=False)
    response = harness.paid_ask()
    assert response.status_code == 402
    assert "reply" not in response.text
    assert harness.events == ["verify", "handler", "settle"]


# --- F1-05: never charge when the backend fails -------------------------------------


@pytest.mark.parametrize(
    "failure,status",
    [
        (BackendError(503, "spend_denied"), 503),
        (BackendError(503, "provider_error"), 503),
        (BackendError(422, "output_filtered"), 422),
        (RuntimeError("boom"), 503),
    ],
)
def test_backend_failure_does_not_settle(failure, status):
    harness = Harness(backend_fail=failure)
    response = harness.paid_ask()
    assert response.status_code == status
    assert "payment-response" not in {k.lower() for k in response.headers}
    assert harness.facilitator.verify_calls == 1
    assert harness.facilitator.settle_calls == 0


def test_backend_timeout_does_not_settle():
    harness = Harness(timeout_s=0.05)

    async def slow(*_args):
        await asyncio.sleep(5)

    harness.backend.ask = slow
    response = harness.paid_ask()
    assert response.status_code == 503
    assert response.json() == {"error": "backend_timeout"}
    assert harness.facilitator.settle_calls == 0


def test_invalid_body_is_refused_before_verify(harness):
    header = harness.signed_header()
    response = harness.paid_ask(body={"question": "x" * 301}, header=header)
    assert response.status_code == 400
    assert response.json() == {"error": "question_too_long"}
    assert harness.backend.calls == 0
    assert harness.facilitator.verify_calls == 0
    assert harness.facilitator.settle_calls == 0


def test_unreachable_facilitator_is_503_without_charge():
    harness = Harness()

    def down():
        raise ConnectionError("facilitator down")

    harness.facilitator.get_supported = down
    response = harness.client.post(
        "/penguins/lolaritmo/ask",
        json={"question": "hola"},
        headers={"PAYMENT-SIGNATURE": "e30="},
    )
    assert response.status_code == 503
    assert response.json() == {"error": "payment_layer_unavailable"}
    assert harness.backend.calls == 0
    assert harness.facilitator.settle_calls == 0
    assert harness.client.get("/healthz").status_code == 200


# --- F1-02 / F1-07: configuration ---------------------------------------------------


def test_route_description_is_within_facilitator_limit():
    (route,) = build_routes(Settings.single(PAY_TO)).values()
    assert 0 < len(route.description) <= MAX_DESCRIPTION_CHARS


def test_pay_to_comes_from_env():
    settings = Settings.from_env({"X402_PAY_TO": PAY_TO})
    (penguin,) = settings.penguins
    assert penguin.pay_to == PAY_TO
    assert settings.network == BASE_SEPOLIA
    assert penguin.price_atomic == 10000


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"X402_PAY_TO": "0x123"},
        {"X402_PAY_TO": PAY_TO, "X402_NETWORK": "eip155:1"},
        {"X402_PAY_TO": PAY_TO, "X402_PRICE_USD": "0.01"},
        {"X402_PAY_TO": PAY_TO, "X402_BACKEND": "bridge"},
        # Never sell canned stub answers for real money.
        {"X402_PAY_TO": PAY_TO, "X402_NETWORK": BASE_MAINNET},
    ],
)
def test_invalid_config_is_rejected(env):
    with pytest.raises(ConfigError):
        Settings.from_env(env)


def test_public_facilitator_without_cdp_credentials():
    from x402_gateway.app import build_facilitator

    settings = Settings.single(PAY_TO, facilitator_url="https://facilitator.test")
    facilitator = build_facilitator(settings, env={})
    assert facilitator.url == "https://facilitator.test"
