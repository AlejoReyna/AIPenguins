from __future__ import annotations

import asyncio

import httpx
import pytest
from conftest import PAY_TO, TX_HASH, Harness
from eth_account import Account

from scripts.ask_client import (
    BASE_MAINNET,
    BASE_SEPOLIA,
    ClientConfigError,
    build_x402_client,
    explorer_url,
    fetch_catalog,
    load_account_from_env,
    paid_ask,
    probe_402,
)
from x402_gateway.backend import BackendError

# Ephemeral test-only key generated in memory (never a real wallet).
_TEST_ACCOUNT = Account.create()


def test_load_account_requires_env_var():
    with pytest.raises(ClientConfigError, match="X402_PAYER_PRIVATE_KEY"):
        load_account_from_env({})


def test_load_account_rejects_bad_key():
    with pytest.raises(ClientConfigError, match="Invalid private key"):
        load_account_from_env({"X402_PAYER_PRIVATE_KEY": "not-a-key"})


def test_load_account_reads_from_env():
    account = load_account_from_env({"MY_KEY": _TEST_ACCOUNT.key.hex()}, key_env="MY_KEY")
    assert account.address == _TEST_ACCOUNT.address


def test_build_client_rejects_unknown_network():
    with pytest.raises(ClientConfigError, match="Unsupported network"):
        build_x402_client(_TEST_ACCOUNT, "eip155:1")


def test_explorer_url_matches_network():
    assert explorer_url(BASE_SEPOLIA, TX_HASH) == f"https://sepolia.basescan.org/tx/{TX_HASH}"
    assert explorer_url(BASE_MAINNET, TX_HASH) == f"https://basescan.org/tx/{TX_HASH}"
    assert explorer_url(BASE_SEPOLIA, None) is None


def test_fetch_catalog_and_probe_402(harness: Harness):
    transport = httpx.ASGITransport(app=harness.app)
    catalog = asyncio.run(fetch_catalog("http://test", transport=transport))
    assert catalog["network"] == BASE_SEPOLIA
    assert catalog["penguins"][0]["pay_to"] == PAY_TO

    outcome = asyncio.run(
        probe_402("http://test", "lolaritmo", "¿Tu paso favorito?", transport=transport)
    )
    assert outcome.status_code == 402
    assert outcome.settled is False
    assert outcome.payment_required is not None
    assert outcome.payment_required["accepts"][0]["payTo"] == PAY_TO


def test_paid_ask_signs_eip3009_and_decodes_settlement(harness: Harness):
    transport = httpx.ASGITransport(app=harness.app)
    outcome = asyncio.run(
        paid_ask(
            "http://test",
            "lolaritmo",
            "¿Cuál es tu paso favorito en la Disco?",
            account=_TEST_ACCOUNT,
            network=BASE_SEPOLIA,
            caller_name="TestBot",
            transport=transport,
        )
    )
    assert outcome.status_code == 200
    assert outcome.settled is True
    assert outcome.tx_hash == TX_HASH
    assert outcome.explorer == f"https://sepolia.basescan.org/tx/{TX_HASH}"
    assert outcome.body["penguin"] == "lolaritmo"
    assert harness.facilitator.verify_calls == 1
    assert harness.facilitator.settle_calls == 1
    assert harness.backend.payers == [_TEST_ACCOUNT.address]


def test_paid_ask_backend_failure_returns_503_without_settle():
    harness = Harness(backend_fail=BackendError(503, "offline"))
    transport = httpx.ASGITransport(app=harness.app)
    outcome = asyncio.run(
        paid_ask(
            "http://test",
            "lolaritmo",
            "¿Estás en la Disco?",
            account=_TEST_ACCOUNT,
            network=BASE_SEPOLIA,
            transport=transport,
        )
    )
    assert outcome.status_code == 503
    assert outcome.settled is False
    assert outcome.tx_hash is None
    assert harness.facilitator.verify_calls == 1
    assert harness.facilitator.settle_calls == 0


def test_paid_ask_refuses_wrong_network(harness: Harness):
    transport = httpx.ASGITransport(app=harness.app)
    # Gateway is Base Sepolia, client is pinned to Base Mainnet -> must not sign.
    with pytest.raises(Exception, match="(?i)scheme|network|payment"):
        asyncio.run(
            paid_ask(
                "http://test",
                "lolaritmo",
                "hola",
                account=_TEST_ACCOUNT,
                network=BASE_MAINNET,
                transport=transport,
            )
        )
    assert harness.facilitator.verify_calls == 0
    assert harness.facilitator.settle_calls == 0
