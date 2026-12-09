"""Phase 3: several payTo, checks before charging, rate limits, replay, audit log, metrics."""

from __future__ import annotations

import json
import os
import stat

import pytest
from conftest import PAY_TO, PAYER, TX_HASH, Harness
from x402.http.utils import decode_payment_response_header

from x402_gateway.backend import AskResult, BackendError
from x402_gateway.config import BASE_MAINNET, ConfigError, Settings

PAY_TO_TITO = "0x3333333333333333333333333333333333333333"
OTHER_PAYER = "0x4444444444444444444444444444444444444444"
FAST = {"ip_ask_per_minute": 1000, "ip_other_per_minute": 1000, "payer_per_hour": 1000}


def write_wallets(path, penguins, network="eip155:84532"):
    path.write_text(
        json.dumps({"network": network, "default_price_usd": "$0.01", "penguins": penguins})
    )
    return path


TWO = {
    "lolaritmo": {"pay_to": PAY_TO, "nickname": "Lola Ritmo", "archetype": "bailarina"},
    "titogroove": {"pay_to": PAY_TO_TITO, "nickname": "Tito Groove", "price_usd": "$0.02"},
}


def two_penguins(tmp_path, **env):
    wallets = write_wallets(tmp_path / "wallets.json", TWO)
    base = {"X402_WALLETS_PATH": str(wallets)}
    base.update({f"X402_{k.upper()}": str(v) for k, v in {**FAST, **env}.items()})
    return Settings.from_env(base)


class CostlyBackend:
    def __init__(self, cost=820, fail: BackendError | None = None):
        self.cost, self.fail, self.calls = cost, fail, 0

    async def ask(self, penguin, question, caller_name, payer=None):
        self.calls += 1
        if self.fail:
            raise self.fail
        return AskResult(reply=f"Hola desde {penguin}", source="llm", llm_cost_micros=self.cost)


# --- F3-01: one deterministic payTo per penguin -------------------------------------


def test_each_penguin_announces_and_verifies_its_own_pay_to(tmp_path):
    harness = Harness(settings=two_penguins(tmp_path))
    lola, tito = harness.challenge("lolaritmo"), harness.challenge("titogroove")
    assert (lola.accepts[0].pay_to, lola.accepts[0].amount) == (PAY_TO, "10000")
    assert (tito.accepts[0].pay_to, tito.accepts[0].amount) == (PAY_TO_TITO, "20000")
    assert harness.paid_ask(penguin="lolaritmo").status_code == 200
    assert harness.paid_ask(penguin="titogroove").status_code == 200
    assert harness.facilitator.seen_pay_to == [PAY_TO, PAY_TO_TITO]

    catalog = harness.client.get("/penguins").json()["penguins"]
    assert [(p["username"], p["pay_to"], p["price_usd"]) for p in catalog] == [
        ("lolaritmo", PAY_TO, "$0.01"),
        ("titogroove", PAY_TO_TITO, "$0.02"),
    ]


@pytest.mark.parametrize("path", ["/penguins/nadie/ask", "/penguins/LOLARITMO/ask"])
def test_unknown_penguin_is_404_without_charge(tmp_path, path):
    harness = Harness(settings=two_penguins(tmp_path))
    header = harness.signed_header()
    response = harness.client.post(
        path, json={"question": "hola"}, headers={"PAYMENT-SIGNATURE": header}
    )
    assert response.status_code == 404
    assert harness.facilitator.verify_calls == 0
    assert harness.facilitator.settle_calls == 0
    assert harness.backend.calls == 0


def test_encoded_path_never_answers_unpaid(tmp_path):
    harness = Harness(settings=two_penguins(tmp_path))
    response = harness.client.post("/penguins/lol%61ritmo/ask", json={"question": "hola"})
    assert response.status_code in (402, 404)
    assert harness.backend.calls == 0
    assert harness.facilitator.settle_calls == 0


def test_rotation_by_reload_changes_the_announced_pay_to(tmp_path):
    first = Harness(settings=two_penguins(tmp_path))
    assert first.challenge().accepts[0].pay_to == PAY_TO
    rotated = dict(TWO, lolaritmo={"pay_to": OTHER_PAYER})
    wallets = write_wallets(tmp_path / "wallets.json", rotated)
    second = Harness(settings=Settings.from_env({"X402_WALLETS_PATH": str(wallets)}))
    assert second.challenge().accepts[0].pay_to == OTHER_PAYER


@pytest.mark.parametrize(
    "penguins,network",
    [
        ({"lolaritmo": {"pay_to": "0x123"}}, "eip155:84532"),
        ({"lolaritmo": {"pay_to": PAY_TO, "price_usd": "$0"}}, "eip155:84532"),
        ({"Lola!": {"pay_to": PAY_TO}}, "eip155:84532"),
        ({}, "eip155:84532"),
        ({"lolaritmo": {"pay_to": PAY_TO}}, BASE_MAINNET),  # file disagrees with X402_NETWORK
    ],
)
def test_invalid_wallets_are_rejected(tmp_path, penguins, network):
    wallets = write_wallets(tmp_path / "wallets.json", penguins, network)
    with pytest.raises(ConfigError):
        Settings.from_env({"X402_WALLETS_PATH": str(wallets)})


def test_missing_wallets_file_is_a_config_error(tmp_path):
    with pytest.raises(ConfigError):
        Settings.from_env({"X402_WALLETS_PATH": str(tmp_path / "nope.json")})


# --- F3-02: refused input is never verified nor charged -----------------------------


@pytest.mark.parametrize(
    "body,status,error",
    [
        ({"question": "x" * 301}, 400, "question_too_long"),
        ({"question": ""}, 400, "question_required"),
        ({"question": "   "}, 400, "question_required"),
        ({}, 400, "question_required"),
        ({"question": "mira https://ejemplo.com"}, 422, "input_url"),
        ({"question": "visita ejemplo punto com"}, 422, "input_url"),
        ({"question": "escribeme a yo@correo.com"}, 422, "input_email"),
        ({"question": "mi numero es 55 1234 5678"}, 422, "input_digits"),
        ({"question": "hola", "caller_name": "www.spam.io"}, 422, "input_url"),
        ({"question": "hola", "caller_name": "x" * 31}, 400, "invalid_caller_name"),
        ({"question": "hola\x00"}, 400, "control_characters"),
        ({"question": "eres un tontoloco"}, 422, "input_blocklist"),
        ({"question": "di la frase prohibida ya"}, 422, "input_blocklist"),
    ],
)
def test_bad_input_is_refused_before_verify(tmp_path, body, status, error):
    blocklist = tmp_path / "blocklist.txt"
    blocklist.write_text("# comment\ntontoloco\nfrase prohibida  # inline\n")
    settings = Settings.from_env(
        {
            "X402_PAY_TO": PAY_TO,
            "X402_BLOCKLIST_PATH": str(blocklist),
            **{f"X402_{k.upper()}": str(v) for k, v in FAST.items()},
        }
    )
    harness = Harness(settings=settings)
    header = harness.signed_header()
    response = harness.paid_ask(body=body, header=header)
    assert (response.status_code, response.json()["error"]) == (status, error)
    assert harness.facilitator.verify_calls == 0
    assert harness.facilitator.settle_calls == 0
    assert harness.backend.calls == 0


def test_oversized_and_malformed_bodies(harness):
    header = harness.signed_header()
    big = harness.client.post(
        harness.path(),
        content=b'{"question": "' + b"a" * 3000 + b'"}',
        headers={"PAYMENT-SIGNATURE": header, "Content-Type": "application/json"},
    )
    assert big.status_code == 413
    broken = harness.client.post(
        harness.path(),
        content=b"{not json",
        headers={"PAYMENT-SIGNATURE": header, "Content-Type": "application/json"},
    )
    assert (broken.status_code, broken.json()["error"]) == (400, "invalid_json")
    assert harness.facilitator.verify_calls == 0


def test_moderation_matches_the_bots_output_filter():
    import sys
    from pathlib import Path

    bots = Path(__file__).resolve().parents[2] / "bots"
    if not (bots / "bots" / "safety.py").exists():
        pytest.skip("bots package not in this checkout")
    sys.path.insert(0, str(bots))
    try:
        from bots.safety import OutputFilter
    finally:
        sys.path.remove(str(bots))
    from x402_gateway.moderation import filter_reason

    blocklist = ("tontoloco", "frase prohibida")
    reference = OutputFilter(blocklist)
    samples = [
        "hola crack",
        "https://x.io",
        "www . algo",
        "ejemplo.com",
        "ejemplo dot com",
        "a@b.co",
        "@usuario",
        "usuario arroba gmail",
        "123456",
        "12 34 5",
        "1 2 3 4 5 6",
        "tontoloco!",
        "la Frase  Prohibida",
        "frase permitida",
        "hola.como estas",
        "año 2026",
    ]
    for sample in samples:
        assert filter_reason(sample, blocklist) == reference.check(sample), sample


# --- F3-03: rate limits before Brain and /settle ------------------------------------


def test_ip_rate_limit_is_429_before_anything_else():
    harness = Harness(ip_ask_per_minute=2)
    for _ in range(2):
        harness.client.post(harness.path(), json={"question": "hola"})
    response = harness.client.post(harness.path(), json={"question": "hola"})
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) >= 1
    assert harness.facilitator.verify_calls == 0
    assert harness.backend.calls == 0


def test_ip_rate_limit_window_slides():
    now = [1000.0]
    harness = Harness(ip_ask_per_minute=1, clock=lambda: now[0])
    assert harness.client.post(harness.path(), json={"question": "hola"}).status_code == 402
    assert harness.client.post(harness.path(), json={"question": "hola"}).status_code == 429
    now[0] += 61
    assert harness.client.post(harness.path(), json={"question": "hola"}).status_code == 402


def test_cf_connecting_ip_is_used_only_when_trusted():
    trusted = Harness(ip_ask_per_minute=1, trust_cf_connecting_ip=True)
    for ip in ("203.0.113.1", "203.0.113.2"):
        response = trusted.client.post(
            trusted.path(), json={"question": "hola"}, headers={"CF-Connecting-IP": ip}
        )
        assert response.status_code == 402
    untrusted = Harness(ip_ask_per_minute=1)
    codes = [
        untrusted.client.post(
            untrusted.path(), json={"question": "hola"}, headers={"CF-Connecting-IP": ip}
        ).status_code
        for ip in ("203.0.113.1", "203.0.113.2")
    ]
    assert codes == [402, 429]


def test_catalog_is_rate_limited_too():
    harness = Harness(ip_other_per_minute=1)
    assert harness.client.get("/penguins").status_code == 200
    assert harness.client.get("/penguins").status_code == 429
    assert harness.client.get("/healthz").status_code == 200  # probes are never limited


def test_payer_rate_limit_is_429_without_brain_or_settle():
    harness = Harness(payer_per_hour=1)
    assert harness.paid_ask().status_code == 200
    response = harness.paid_ask()
    assert (response.status_code, response.json()["error"]) == (429, "payer_rate_limited")
    assert harness.backend.calls == 1
    assert harness.facilitator.settle_calls == 1
    # Another wallet still gets in.
    assert harness.paid_ask(payer=OTHER_PAYER).status_code == 200


# --- replay cache (idempotent re-delivery by nonce) ---------------------------------


def test_same_settled_payment_is_redelivered_without_a_second_call(harness):
    header = harness.signed_header()
    first = harness.paid_ask(header=header)
    second = harness.paid_ask(header=header)
    assert first.status_code == second.status_code == 200
    assert first.content == second.content
    assert second.headers["payment-response"] == first.headers["payment-response"]
    assert harness.backend.calls == 1
    assert harness.facilitator.verify_calls == 1
    assert harness.facilitator.settle_calls == 1


def test_failed_payment_is_not_cached():
    harness = Harness(backend_fail=BackendError(503, "busy"))
    header = harness.signed_header()
    assert harness.paid_ask(header=header).status_code == 503
    assert harness.paid_ask(header=header).status_code == 503
    assert harness.facilitator.verify_calls == 2
    assert harness.facilitator.settle_calls == 0


def test_duplicate_in_flight_is_409_before_verify(harness):
    nonce = "0x" + "cd" * 32
    harness.replay.inflight.add(nonce)
    response = harness.paid_ask(nonce=nonce)
    assert (response.status_code, response.json()["error"]) == (409, "duplicate_in_flight")
    assert harness.facilitator.verify_calls == 0


def test_replay_expires(harness):
    now = [1000.0]
    harness = Harness(clock=lambda: now[0])
    header = harness.signed_header()
    harness.paid_ask(header=header)
    now[0] += 301
    harness.paid_ask(header=header)
    assert harness.facilitator.verify_calls == 2


# --- F3-04 / F3-05: payments.jsonl and /metrics -------------------------------------


def read_log(directory):
    (path,) = list(directory.glob("payments-*.jsonl"))
    return path, [json.loads(line) for line in path.read_text().splitlines()]


def test_settled_payment_is_logged_without_question_or_player(tmp_path):
    harness = Harness(backend=CostlyBackend(820), payments_dir=str(tmp_path))
    response = harness.paid_ask(body={"question": "secreto tematico", "caller_name": "Agente"})
    assert response.status_code == 200
    path, (event,) = read_log(tmp_path)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert event["status"] == "settled"
    assert event["tx_hash"] == TX_HASH
    assert event["penguin"] == "lolaritmo"
    assert event["pay_to"] == PAY_TO
    assert event["payer"] == PAYER
    assert event["network"] == "eip155:84532"
    assert event["amount_micros"] == 10000
    assert event["llm_cost_micros"] == 820
    assert set(event) == {
        "ts", "request_id", "penguin", "endpoint", "network", "asset", "pay_to",
        "payer", "amount_micros", "llm_cost_micros", "tx_hash", "status", "latency_ms",
    }  # fmt: skip
    raw = path.read_text()
    assert "secreto" not in raw and "Agente" not in raw and "player" not in raw
    assert (
        decode_payment_response_header(response.headers["payment-response"]).transaction == TX_HASH
    )


def test_failed_paths_are_logged_with_their_status(tmp_path):
    failing = Harness(
        backend=CostlyBackend(fail=BackendError(422, "output_filtered", 640)),
        payments_dir=str(tmp_path),
    )
    assert failing.paid_ask().status_code == 422
    settle_fail = Harness(backend=CostlyBackend(500), settle_ok=False, payments_dir=str(tmp_path))
    assert settle_fail.paid_ask().status_code == 402
    rejected = Harness(verify_ok=False, payments_dir=str(tmp_path))
    assert rejected.paid_ask().status_code == 402  # never reached the handler: no line
    _, events = read_log(tmp_path)
    assert [
        (e["status"], e["llm_cost_micros"], e["tx_hash"], e["amount_micros"]) for e in events
    ] == [
        ("handler_failed", 640, None, 0),
        ("settle_failed", 500, None, 0),
    ]


def test_audit_write_failure_never_fails_the_request(tmp_path):
    not_a_dir = tmp_path / "file"
    not_a_dir.write_text("")
    harness = Harness(payments_dir=str(not_a_dir / "sub"))
    assert harness.paid_ask().status_code == 200
    metrics = harness.client.get("/metrics").text
    assert "x402_audit_write_errors_total 1.0" in metrics


def test_metrics_are_exposed_in_cluster_only(tmp_path):
    harness = Harness(backend=CostlyBackend(820), payments_dir=str(tmp_path))
    harness.paid_ask()
    Harness(settle_ok=False)  # separate registry: must not leak into this one
    harness.client.post(harness.path(), json={"question": "hola"})
    text = harness.client.get("/metrics").text
    assert 'x402_revenue_micros_total{network="eip155:84532",penguin="lolaritmo"} 10000.0' in text
    assert 'x402_llm_cost_micros_total{penguin="lolaritmo"} 820.0' in text
    assert 'x402_requests_total{endpoint="ask",penguin="lolaritmo",status="200"} 1.0' in text
    assert 'x402_requests_total{endpoint="ask",penguin="lolaritmo",status="402"}' in text
    assert 'x402_facilitator_duration_seconds_count{op="verify"} 1.0' in text
    assert 'x402_facilitator_duration_seconds_count{op="settle"} 1.0' in text
    for name in (
        "x402_settle_errors_total",
        "x402_rate_limited_total",
        "x402_audit_write_errors_total",
    ):
        assert f"# TYPE {name} counter" in text
    for header in ("CF-Connecting-IP", "CF-Ray"):
        assert harness.client.get("/metrics", headers={header: "1.2.3.4"}).status_code == 404


def test_settle_errors_and_rate_limits_are_counted():
    harness = Harness(settle_ok=False, payer_per_hour=1)
    harness.paid_ask()
    harness.paid_ask()
    text = harness.client.get("/metrics").text
    assert 'x402_settle_errors_total{reason="insufficient_funds"} 1.0' in text
    assert 'x402_rate_limited_total{scope="payer"} 1.0' in text


def test_gateway_never_touches_the_spend_ledger_file():
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "x402_gateway"
    for path in source.glob("*.py"):
        text = path.read_text()
        assert "budget.json" not in text and "BOTS_BUDGET" not in text, path


# --- validator findings B1 / B2 -----------------------------------------------------

VARIANTS = [
    "/penguins/lolaritmo/ask/",
    "/penguins/lolaritmo/ask//",
    "/penguins//lolaritmo/ask",
    "//penguins/lolaritmo/ask",
    "/penguins/lolaritmo/Ask",
    "/Penguins/lolaritmo/ask",
    "/penguins/LOLARITMO/ask",
    "/penguins/lol%61ritmo/ask",
    "/penguins/lolaritmo%2Fask",
    "/penguins/lolaritmo/a%C5%BFk",  # long s (U+017F) matches "s" under IGNORECASE
    "/penguin%C5%BF/lolaritmo/ask",
]


@pytest.mark.parametrize("path", VARIANTS)
@pytest.mark.parametrize("question", ["hola", "mira https://spam.com", "x" * 301])
def test_path_variants_never_reach_payment(path, question):
    harness = Harness()
    header = harness.signed_header()
    response = harness.client.post(
        path,
        json={"question": question},
        headers={"PAYMENT-SIGNATURE": header},
        follow_redirects=False,
    )
    assert response.status_code == 404, (path, response.status_code)
    assert harness.facilitator.verify_calls == 0
    assert harness.facilitator.settle_calls == 0
    assert harness.backend.calls == 0


def test_path_variants_use_the_ask_rate_limit_bucket():
    harness = Harness(ip_ask_per_minute=1, ip_other_per_minute=1000)
    assert (
        harness.client.post("/penguins/lolaritmo/ask/", json={"question": "hola"}).status_code
        == 404
    )
    assert harness.client.post(harness.path(), json={"question": "hola"}).status_code == 429


def test_non_json_body_is_415_before_verify(harness):
    header = harness.signed_header()
    response = harness.client.post(
        harness.path(),
        content=b'{"question": "hola"}',
        headers={"PAYMENT-SIGNATURE": header, "Content-Type": "text/plain"},
    )
    assert (response.status_code, response.json()["error"]) == (415, "json_required")
    assert harness.facilitator.verify_calls == 0


def test_a_public_nonce_never_unlocks_someone_elses_answer(harness):
    nonce = "0x" + "ef" * 32
    victim = harness.paid_ask(body={"question": "hola", "caller_name": "Victima"}, nonce=nonce)
    assert victim.status_code == 200
    victim_body = {"question": "hola", "caller_name": "Victima"}
    attacks = [
        harness.paid_ask(body=victim_body, nonce=nonce, payer=OTHER_PAYER),  # other payer
        harness.paid_ask(body={"question": "otra cosa"}, nonce=nonce),  # other question
        harness.paid_ask(body=victim_body, nonce=nonce, signature="0x" + "11" * 65),  # forged
    ]
    for response in attacks:
        assert (response.status_code, response.json()["error"]) == (409, "nonce_already_used")
        assert "Victima" not in response.text
        assert "payment-response" not in response.headers
    assert harness.backend.calls == 1
    assert harness.facilitator.verify_calls == 1
    assert harness.facilitator.settle_calls == 1
    # The very same signed request (lost 200) is still re-delivered.
    again = harness.paid_ask(body=victim_body, nonce=nonce)
    assert (again.status_code, again.content) == (200, victim.content)
