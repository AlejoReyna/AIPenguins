"""Settings for x402-gateway, read from the environment only.

Phase 1 is receive-only: the gateway knows a public ``payTo`` address and
never a private key. Facilitator credentials (CDP_API_KEY_ID /
CDP_API_KEY_SECRET) come from a manually created k3s Secret, never from git
or Terraform.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

BASE_SEPOLIA = "eip155:84532"
BASE_MAINNET = "eip155:8453"
ALLOWED_NETWORKS = (BASE_SEPOLIA, BASE_MAINNET)

DEFAULT_FACILITATOR_URL = "https://x402.org/facilitator"
DEFAULT_PRICE_USD = "$0.01"

# Phase 1 serves exactly one penguin.
PENGUIN = "lolaritmo"
PENGUIN_NICKNAME = "Lola Ritmo"
PENGUIN_ARCHETYPE = "bailarina competitiva"
PENGUIN_ROOM = "Disco"

# The CDP facilitator rejects RouteConfig descriptions longer than this.
MAX_DESCRIPTION_CHARS = 500

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_PRICE_RE = re.compile(r"^\$\d+(\.\d{1,6})?$")
_INTERNAL_URL_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(:\d{1,5})?/?$")


class ConfigError(ValueError):
    """The environment does not describe a valid gateway."""


@dataclass(frozen=True)
class Settings:
    pay_to: str
    network: str = BASE_SEPOLIA
    price_usd: str = DEFAULT_PRICE_USD
    facilitator_url: str = DEFAULT_FACILITATOR_URL
    backend: str = "stub"
    backend_timeout_s: float = 12.0
    bots_internal_url: str = ""

    def __post_init__(self) -> None:
        if not _ADDRESS_RE.match(self.pay_to or ""):
            raise ConfigError("X402_PAY_TO must be a public EVM address (0x + 40 hex)")
        if self.network not in ALLOWED_NETWORKS:
            raise ConfigError(f"X402_NETWORK must be one of {ALLOWED_NETWORKS}")
        if not _PRICE_RE.match(self.price_usd):
            raise ConfigError("X402_PRICE_USD must look like $0.01")
        if self.backend not in ("stub", "bridge"):
            raise ConfigError("X402_BACKEND must be 'stub' or 'bridge'")
        if self.backend == "bridge" and not _INTERNAL_URL_RE.match(self.bots_internal_url):
            raise ConfigError("X402_BOTS_INTERNAL_URL must be http(s)://host:port for the bridge")
        if self.backend == "stub" and self.network != BASE_SEPOLIA:
            # Never take real money for canned answers.
            raise ConfigError("the stub backend is only allowed on Base Sepolia")
        if self.backend_timeout_s <= 0:
            raise ConfigError("X402_BACKEND_TIMEOUT_S must be positive")

    @property
    def price_atomic(self) -> int:
        """Price in USDC atomic units (6 decimals), e.g. $0.01 -> 10000."""
        whole, _, frac = self.price_usd[1:].partition(".")
        return int(whole) * 1_000_000 + int((frac + "000000")[:6])

    @property
    def ask_path(self) -> str:
        return f"/penguins/{PENGUIN}/ask"

    @property
    def ask_description(self) -> str:
        text = (
            f"Ask {PENGUIN_NICKNAME} ({PENGUIN_ARCHETYPE}), an AI penguin on the "
            "AIPenguins island, one short question and get an in-character reply."
        )
        assert len(text) <= MAX_DESCRIPTION_CHARS  # noqa: S101 - static text
        return text

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        try:
            timeout = float(env.get("X402_BACKEND_TIMEOUT_S", "12"))
        except ValueError as error:
            raise ConfigError("X402_BACKEND_TIMEOUT_S must be a number") from error
        return cls(
            pay_to=env.get("X402_PAY_TO", "").strip(),
            network=env.get("X402_NETWORK", BASE_SEPOLIA).strip(),
            price_usd=env.get("X402_PRICE_USD", DEFAULT_PRICE_USD).strip(),
            facilitator_url=env.get("X402_FACILITATOR_URL", DEFAULT_FACILITATOR_URL).strip(),
            backend=env.get("X402_BACKEND", "stub").strip(),
            backend_timeout_s=timeout,
            bots_internal_url=env.get("X402_BOTS_INTERNAL_URL", "").strip(),
        )
