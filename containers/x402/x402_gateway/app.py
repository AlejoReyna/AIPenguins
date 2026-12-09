"""FastAPI app: free catalog, health and metrics; one paid ``/ask`` route per penguin.

Layers, outermost first:
1. payment-layer guard: any crash there is a 503, never a charge;
2. ``Guard`` (guard.py): IP rate limit, 404, input checks, replay — before /verify;
3. ``PaymentMiddlewareASGI``: 402 challenge -> /verify -> handler -> /settle,
   and /settle only when the handler answered < 400;
4. the handler: per-payer rate limit, then the backend (Brain via the bridge).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from x402 import x402ResourceServer
from x402.http import FacilitatorConfig, HTTPFacilitatorClient
from x402.http.middleware.fastapi import PaymentMiddlewareASGI
from x402.http.types import PaymentOption, RouteConfig
from x402.mechanisms.evm.exact import ExactEvmServerScheme

from .backend import AskBackend, BackendError
from .config import MAX_CALLER_CHARS, MAX_QUESTION_CHARS, Settings
from .guard import STATE_HANDLED, STATE_HANDLER_STATUS, STATE_LLM_COST, STATE_PAYER, Guard
from .observability import Metrics, PaymentLog, RateLimiter, ReplayCache, TimedFacilitator

log = logging.getLogger("x402_gateway")

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


class AskBody(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    caller_name: str | None = Field(default=None, max_length=MAX_CALLER_CHARS)


def payer_of(request: Request) -> str | None:
    """Payer address from the verified EVM ``exact`` payload, if well-formed."""
    payload = getattr(request.state, "payment_payload", None)
    authorization = getattr(payload, "payload", {}).get("authorization") if payload else None
    payer = authorization.get("from") if isinstance(authorization, dict) else None
    return payer if isinstance(payer, str) and _ADDRESS_RE.match(payer) else None


def build_facilitator(settings: Settings, env: Mapping[str, str] | None = None) -> Any:
    """CDP facilitator when its credentials are in the environment, else the public one.

    Credentials are only read from env (k3s Secret ``cdp-facilitator``).
    """
    env = os.environ if env is None else env
    if env.get("CDP_API_KEY_ID") and env.get("CDP_API_KEY_SECRET"):
        from cdp.x402 import create_facilitator_config  # imported lazily: noisy import

        return HTTPFacilitatorClient(create_facilitator_config())
    return HTTPFacilitatorClient(FacilitatorConfig(url=settings.facilitator_url))


def build_routes(settings: Settings) -> dict[str, RouteConfig]:
    """One explicit route per penguin, so the advertised and verified payTo always match."""
    return {
        f"POST {penguin.ask_path}": RouteConfig(
            accepts=PaymentOption(
                scheme="exact",
                pay_to=penguin.pay_to,
                price=penguin.price_usd,
                network=settings.network,
            ),
            description=penguin.ask_description,
            mime_type="application/json",
        )
        for penguin in settings.penguins
    }


def create_app(
    settings: Settings,
    backend: AskBackend,
    facilitator: Any,
    *,
    metrics: Metrics | None = None,
    replay: ReplayCache | None = None,
    clock=None,
) -> FastAPI:
    metrics = metrics or Metrics()
    payer_limit = RateLimiter(settings.payer_per_hour, 3600.0, clock=clock)
    server = x402ResourceServer(TimedFacilitator(facilitator, metrics))
    server.register(settings.network, ExactEvmServerScheme())

    # redirect_slashes=False: a 307 is < 400, so the payment middleware would settle it.
    app = FastAPI(
        title="x402-gateway",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.state.metrics = metrics
    app.add_middleware(PaymentMiddlewareASGI, routes=build_routes(settings), server=server)
    app.add_middleware(
        Guard,
        settings=settings,
        metrics=metrics,
        payment_log=PaymentLog(settings.payments_dir, metrics),
        replay=replay or ReplayCache(clock=clock),
        clock=clock,
    )

    # Outermost: an unreachable facilitator (or any payment-layer crash) is a
    # 503 the client can retry, never a charge. Nothing has been settled here.
    @app.middleware("http")
    async def payment_layer_unavailable(request: Request, call_next):
        try:
            return await call_next(request)
        except Exception:
            log.exception("payment layer failed")
            return JSONResponse({"error": "payment_layer_unavailable"}, status_code=503)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/penguins")
    async def penguins() -> dict[str, Any]:
        return {
            "network": settings.network,
            "penguins": [
                {
                    "username": p.username,
                    "nickname": p.display_name,
                    "archetype": p.archetype,
                    "topics": list(p.topics),
                    "pay_to": p.pay_to,
                    "network": settings.network,
                    "asset": "USDC",
                    "price_usd": p.price_usd,
                    "routes": {"ask": f"POST {p.ask_path}"},
                }
                for p in settings.penguins
            ],
        }

    @app.post("/penguins/{name}/ask")
    async def ask(name: str, body: AskBody, request: Request) -> JSONResponse:
        penguin = settings.penguin(name)
        if penguin is None:
            return JSONResponse({"error": "unknown_penguin"}, status_code=404)
        if getattr(request.state, "payment_payload", None) is None:
            # Defense in depth: never answer without a verified payment.
            return JSONResponse({"error": "payment_required"}, status_code=402)

        state = request.scope.setdefault("state", {})
        state[STATE_HANDLED] = True
        payer = payer_of(request)
        state[STATE_PAYER] = payer

        def fail(status: int, error: str, cost: int = 0) -> JSONResponse:
            state[STATE_HANDLER_STATUS] = status
            state[STATE_LLM_COST] = cost
            return JSONResponse({"error": error}, status_code=status)

        if not payer_limit.allow(payer or "unknown"):
            app.state.metrics.rate_limited.labels("payer").inc()
            return fail(429, "payer_rate_limited")
        try:
            result = await asyncio.wait_for(
                backend.ask(penguin.username, body.question, body.caller_name, payer),
                timeout=settings.backend_timeout_s,
            )
        except BackendError as error:
            return fail(error.status, error.reason, error.llm_cost_micros)
        except TimeoutError:
            return fail(503, "backend_timeout")
        except Exception:
            log.exception("backend failed")
            return fail(503, "backend_unavailable")

        if not result.reply.strip():
            return fail(503, "empty_reply", result.llm_cost_micros)

        state[STATE_HANDLER_STATUS] = 200
        state[STATE_LLM_COST] = result.llm_cost_micros
        return JSONResponse(
            {
                "penguin": penguin.username,
                "nickname": penguin.display_name,
                "reply": result.reply,
                "source": result.source,
                "room": result.room,
                # The settlement tx hash travels in the PAYMENT-RESPONSE header,
                # added by the middleware after /settle succeeds.
                "payment": {
                    "network": settings.network,
                    "pay_to": penguin.pay_to,
                    "amount_usd": penguin.price_usd.lstrip("$"),
                    "amount_atomic": str(penguin.price_atomic),
                },
            }
        )

    return app
