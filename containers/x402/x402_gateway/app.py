"""FastAPI app: free catalog and health, one paid ``/ask`` route per penguin.

Order of a paid request (enforced by ``PaymentMiddlewareASGI``):
402 challenge -> client signs -> facilitator ``/verify`` -> handler ->
facilitator ``/settle`` only if the handler answered < 400.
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
from .config import (
    MAX_DESCRIPTION_CHARS,
    PENGUIN,
    PENGUIN_ARCHETYPE,
    PENGUIN_NICKNAME,
    PENGUIN_ROOM,
    Settings,
)

log = logging.getLogger("x402_gateway")


class AskBody(BaseModel):
    question: str = Field(min_length=1, max_length=300)
    caller_name: str | None = Field(default=None, max_length=30)


_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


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
    description = settings.ask_description
    if len(description) > MAX_DESCRIPTION_CHARS:
        raise ValueError("route description exceeds facilitator limit")
    return {
        f"POST {settings.ask_path}": RouteConfig(
            accepts=PaymentOption(
                scheme="exact",
                pay_to=settings.pay_to,
                price=settings.price_usd,
                network=settings.network,
            ),
            description=description,
            mime_type="application/json",
        )
    }


def create_app(settings: Settings, backend: AskBackend, facilitator: Any) -> FastAPI:
    server = x402ResourceServer(facilitator)
    server.register(settings.network, ExactEvmServerScheme())

    app = FastAPI(title="x402-gateway", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(PaymentMiddlewareASGI, routes=build_routes(settings), server=server)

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
                    "username": PENGUIN,
                    "nickname": PENGUIN_NICKNAME,
                    "archetype": PENGUIN_ARCHETYPE,
                    "pay_to": settings.pay_to,
                    "network": settings.network,
                    "asset": "USDC",
                    "price_usd": settings.price_usd,
                    "routes": {"ask": f"POST {settings.ask_path}"},
                }
            ],
        }

    @app.post(settings.ask_path)
    async def ask(body: AskBody, request: Request) -> JSONResponse:
        try:
            result = await asyncio.wait_for(
                backend.ask(PENGUIN, body.question, body.caller_name, payer_of(request)),
                timeout=settings.backend_timeout_s,
            )
        except BackendError as error:
            return JSONResponse({"error": error.reason}, status_code=error.status)
        except TimeoutError:
            return JSONResponse({"error": "backend_timeout"}, status_code=503)
        except Exception:
            log.exception("backend failed")
            return JSONResponse({"error": "backend_unavailable"}, status_code=503)

        if not result.reply.strip():
            return JSONResponse({"error": "empty_reply"}, status_code=503)

        requirements = getattr(request.state, "payment_requirements", None)
        return JSONResponse(
            {
                "penguin": PENGUIN,
                "nickname": PENGUIN_NICKNAME,
                "reply": result.reply,
                "source": result.source,
                "room": result.room or PENGUIN_ROOM,
                # The settlement tx hash travels in the PAYMENT-RESPONSE header,
                # added by the middleware after /settle succeeds.
                "payment": {
                    "network": settings.network,
                    "pay_to": settings.pay_to,
                    "amount_usd": settings.price_usd.lstrip("$"),
                    "amount_atomic": str(
                        requirements.amount if requirements else settings.price_atomic
                    ),
                },
            }
        )

    return app
