from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from conftest import PAY_TO, PAYER, Harness

from x402_gateway.backend import BackendError, BridgeBackend
from x402_gateway.config import BASE_MAINNET, ConfigError, Settings

URL = "http://bots-internal:9103"


def bridge(handler) -> BridgeBackend:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return BridgeBackend(URL, 5, client=client)


def answer(status: int, document) -> callable:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"url": str(request.url), "body": json.loads(request.content)})
        return httpx.Response(status, json=document)

    handler.seen = seen
    return handler


LLM_OK = {
    "penguin": "lolaritmo",
    "reply": "¡Vamos a la pista, crack!",
    "source": "llm",
    "room": "Disco",
    "llm_cost_micros": 820,
}


def test_llm_answer_is_returned_with_its_cost():
    handler = answer(200, LLM_OK)
    result = asyncio.run(bridge(handler).ask("lolaritmo", "hola", "Agente", PAYER))
    assert (result.reply, result.source, result.room, result.llm_cost_micros) == (
        "¡Vamos a la pista, crack!",
        "llm",
        "Disco",
        820,
    )
    (call,) = handler.seen
    assert call["url"] == URL + "/internal/ask"
    assert call["body"] == {
        "penguin": "lolaritmo",
        "question": "hola",
        "caller_name": "Agente",
        "payer": PAYER,
    }


@pytest.mark.parametrize(
    "status,document,expected",
    [
        (422, {"error": "output_filtered"}, (422, "output_filtered")),
        (422, {"error": "input_filtered"}, (422, "input_filtered")),
        (503, {"error": "busy"}, (503, "busy")),
        (503, {"error": "budget"}, (503, "budget")),
        (503, {"error": "provider_http_5xx"}, (503, "provider_http_5xx")),
        (404, {"error": "unknown_penguin"}, (503, "unknown_penguin")),
        (500, "oops", (503, "bridge_500")),
        (200, {**LLM_OK, "source": "local"}, (503, "bridge_not_llm")),
        (200, {**LLM_OK, "reply": "  "}, (503, "bridge_not_llm")),
        (200, ["not", "a", "dict"], (503, "bridge_not_llm")),
    ],
)
def test_every_non_llm_outcome_is_an_error(status, document, expected):
    with pytest.raises(BackendError) as caught:
        asyncio.run(bridge(answer(status, document)).ask("lolaritmo", "hola", None))
    assert (caught.value.status, caught.value.reason) == expected


def test_unreachable_bridge_is_503():
    def down(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(BackendError) as caught:
        asyncio.run(bridge(down).ask("lolaritmo", "hola", None))
    assert (caught.value.status, caught.value.reason) == (503, "bridge_unreachable")


def test_paid_flow_settles_only_on_bridge_llm_answer():
    handler = answer(200, LLM_OK)
    harness = Harness(backend=bridge(handler))
    response = harness.paid_ask()
    assert response.status_code == 200
    assert response.json()["reply"] == LLM_OK["reply"]
    assert harness.facilitator.settle_calls == 1
    assert handler.seen[0]["body"]["payer"] == PAYER


@pytest.mark.parametrize("status,error", [(422, "output_filtered"), (503, "budget")])
def test_paid_flow_bridge_failure_never_settles(status, error):
    harness = Harness(backend=bridge(answer(status, {"error": error})))
    response = harness.paid_ask()
    assert response.status_code == status
    assert response.json() == {"error": error}
    assert harness.facilitator.verify_calls == 1
    assert harness.facilitator.settle_calls == 0


def test_bridge_settings():
    settings = Settings.from_env(
        {"X402_PAY_TO": PAY_TO, "X402_BACKEND": "bridge", "X402_BOTS_INTERNAL_URL": URL}
    )
    assert settings.bots_internal_url == URL
    # Mainnet is only possible with real answers from the bridge.
    Settings.single(PAY_TO, network=BASE_MAINNET, backend="bridge", bots_internal_url=URL)
    for url in ("", "bots:9103", "ftp://bots:9103", "http://bots:9103/path?x=1"):
        with pytest.raises(ConfigError):
            Settings.single(PAY_TO, backend="bridge", bots_internal_url=url)
