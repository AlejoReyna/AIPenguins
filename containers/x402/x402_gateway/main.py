"""Process entry point: ``uvicorn x402_gateway.main:app``."""

from __future__ import annotations

from .app import build_facilitator, create_app
from .backend import BridgeBackend, StubBackend
from .config import Settings

settings = Settings.from_env()
backend = (
    BridgeBackend(settings.bots_internal_url, settings.backend_timeout_s)
    if settings.backend == "bridge"
    else StubBackend()
)
app = create_app(settings, backend, build_facilitator(settings))
