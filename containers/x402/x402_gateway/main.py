"""Process entry point: ``uvicorn x402_gateway.main:app``."""

from __future__ import annotations

from .app import build_facilitator, create_app
from .backend import StubBackend
from .config import Settings

settings = Settings.from_env()
app = create_app(settings, StubBackend(), build_facilitator(settings))
