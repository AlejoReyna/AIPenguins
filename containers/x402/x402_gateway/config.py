"""Settings for x402-gateway, read from the environment and one public wallets file.

Receive-only: the gateway knows public ``payTo`` addresses and never a
private key. Facilitator credentials (CDP_API_KEY_ID / CDP_API_KEY_SECRET)
come from a manually created k3s Secret, never from git or Terraform.

Wallets come from ``X402_WALLETS_PATH`` (the ``bots-x402-wallets`` ConfigMap)::

    {"network": "eip155:84532", "default_price_usd": "$0.01",
     "penguins": {"lolaritmo": {"pay_to": "0x...", "price_usd": "$0.01",
                                "nickname": "Lola Ritmo", "archetype": "...",
                                "topics": ["baile"]}}}

Without that file, ``X402_PAY_TO`` configures the single phase-1 penguin.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

BASE_SEPOLIA = "eip155:84532"
BASE_MAINNET = "eip155:8453"
ALLOWED_NETWORKS = (BASE_SEPOLIA, BASE_MAINNET)

DEFAULT_FACILITATOR_URL = "https://x402.org/facilitator"
DEFAULT_PRICE_USD = "$0.01"

# Phase-1 penguin, used when no wallets file is configured.
DEFAULT_PENGUIN = "lolaritmo"
DEFAULT_NICKNAME = "Lola Ritmo"
DEFAULT_ARCHETYPE = "bailarina competitiva"

# The CDP facilitator rejects RouteConfig descriptions longer than this.
MAX_DESCRIPTION_CHARS = 500
MAX_QUESTION_CHARS = 300
MAX_CALLER_CHARS = 30
MAX_BODY_BYTES = 2048

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_PRICE_RE = re.compile(r"^\$\d+(\.\d{1,6})?$")
_INTERNAL_URL_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(:\d{1,5})?/?$")
_USERNAME_RE = re.compile(r"^[a-z0-9]{2,20}$")
_TEXT_RE = re.compile(r"^[^\x00-\x1f<>]{1,40}$")


class ConfigError(ValueError):
    """The environment does not describe a valid gateway."""


def _price_atomic(price_usd: str) -> int:
    whole, _, frac = price_usd[1:].partition(".")
    return int(whole) * 1_000_000 + int((frac + "000000")[:6])


@dataclass(frozen=True)
class Penguin:
    username: str
    pay_to: str
    price_usd: str = DEFAULT_PRICE_USD
    nickname: str = ""
    archetype: str = ""
    topics: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _USERNAME_RE.match(self.username):
            raise ConfigError(f"penguin username {self.username!r} must be 2-20 of [a-z0-9]")
        if not _ADDRESS_RE.match(self.pay_to or ""):
            raise ConfigError(f"{self.username}: pay_to must be a public EVM address (0x + 40 hex)")
        if not _PRICE_RE.match(self.price_usd) or _price_atomic(self.price_usd) <= 0:
            raise ConfigError(f"{self.username}: price must look like $0.01")
        for value in (self.nickname, self.archetype, *self.topics):
            if value and not _TEXT_RE.match(value):
                raise ConfigError(f"{self.username}: catalog text must be short plain text")
        if len(self.topics) > 8:
            raise ConfigError(f"{self.username}: at most 8 topics")

    @property
    def display_name(self) -> str:
        return self.nickname or self.username

    @property
    def price_atomic(self) -> int:
        """Price in USDC atomic units (6 decimals) == micro-USD: $0.01 -> 10000."""
        return _price_atomic(self.price_usd)

    @property
    def ask_path(self) -> str:
        return f"/penguins/{self.username}/ask"

    @property
    def ask_description(self) -> str:
        who = self.display_name + (f" ({self.archetype})" if self.archetype else "")
        text = (
            f"Ask {who}, an AI penguin on the AIPenguins island, one short question "
            "and get an in-character reply."
        )
        if len(text) > MAX_DESCRIPTION_CHARS:
            raise ConfigError(f"{self.username}: route description exceeds facilitator limit")
        return text


@dataclass(frozen=True)
class Settings:
    penguins: tuple[Penguin, ...]
    network: str = BASE_SEPOLIA
    facilitator_url: str = DEFAULT_FACILITATOR_URL
    backend: str = "stub"
    backend_timeout_s: float = 12.0
    bots_internal_url: str = ""
    payments_dir: str = ""
    trust_cf_connecting_ip: bool = False
    ip_ask_per_minute: int = 10
    ip_other_per_minute: int = 30
    payer_per_hour: int = 20
    blocklist: tuple[str, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        if not self.penguins:
            raise ConfigError("no penguins configured (X402_WALLETS_PATH or X402_PAY_TO)")
        names = [p.username for p in self.penguins]
        if len(set(names)) != len(names):
            raise ConfigError("duplicate penguin in wallets")
        if self.network not in ALLOWED_NETWORKS:
            raise ConfigError(f"X402_NETWORK must be one of {ALLOWED_NETWORKS}")
        if self.backend not in ("stub", "bridge"):
            raise ConfigError("X402_BACKEND must be 'stub' or 'bridge'")
        if self.backend == "bridge" and not _INTERNAL_URL_RE.match(self.bots_internal_url):
            raise ConfigError("X402_BOTS_INTERNAL_URL must be http(s)://host:port for the bridge")
        if self.backend == "stub" and self.network != BASE_SEPOLIA:
            # Never take real money for canned answers.
            raise ConfigError("the stub backend is only allowed on Base Sepolia")
        if self.backend_timeout_s <= 0:
            raise ConfigError("X402_BACKEND_TIMEOUT_S must be positive")
        for name in ("ip_ask_per_minute", "ip_other_per_minute", "payer_per_hour"):
            if getattr(self, name) < 1:
                raise ConfigError(f"{name} must be at least 1")

    @classmethod
    def single(cls, pay_to: str, **kwargs) -> Settings:
        """The phase-1 shape: one penguin from ``X402_PAY_TO``."""
        price = kwargs.pop("price_usd", DEFAULT_PRICE_USD)
        penguin = Penguin(
            DEFAULT_PENGUIN, pay_to, price, DEFAULT_NICKNAME, DEFAULT_ARCHETYPE, ("baile",)
        )
        return cls(penguins=(penguin,), **kwargs)

    def penguin(self, username: str) -> Penguin | None:
        return next((p for p in self.penguins if p.username == username), None)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env

        def number(name: str, default: str, kind=int):
            try:
                return kind(env.get(name, default))
            except ValueError as error:
                raise ConfigError(f"{name} must be a number") from error

        network = env.get("X402_NETWORK", BASE_SEPOLIA).strip()
        wallets_path = env.get("X402_WALLETS_PATH", "").strip()
        if wallets_path:
            penguins = load_wallets(Path(wallets_path), network)
        else:
            pay_to = env.get("X402_PAY_TO", "").strip()
            price = env.get("X402_PRICE_USD", DEFAULT_PRICE_USD).strip()
            penguins = (
                Penguin(
                    DEFAULT_PENGUIN, pay_to, price, DEFAULT_NICKNAME, DEFAULT_ARCHETYPE, ("baile",)
                ),
            )
        blocklist_path = env.get("X402_BLOCKLIST_PATH", "").strip()
        return cls(
            penguins=penguins,
            network=network,
            facilitator_url=env.get("X402_FACILITATOR_URL", DEFAULT_FACILITATOR_URL).strip(),
            backend=env.get("X402_BACKEND", "stub").strip(),
            backend_timeout_s=number("X402_BACKEND_TIMEOUT_S", "12", float),
            bots_internal_url=env.get("X402_BOTS_INTERNAL_URL", "").strip(),
            payments_dir=env.get("X402_PAYMENTS_DIR", "").strip(),
            trust_cf_connecting_ip=env.get("X402_TRUST_CF_CONNECTING_IP", "").lower()
            in ("1", "true", "yes"),
            ip_ask_per_minute=number("X402_IP_ASK_PER_MINUTE", "10"),
            ip_other_per_minute=number("X402_IP_OTHER_PER_MINUTE", "30"),
            payer_per_hour=number("X402_PAYER_PER_HOUR", "20"),
            blocklist=load_blocklist(Path(blocklist_path)) if blocklist_path else (),
        )


def load_wallets(path: Path, network: str) -> tuple[Penguin, ...]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ConfigError(f"X402_WALLETS_PATH unreadable ({type(error).__name__})") from error
    if not isinstance(document, dict) or not isinstance(document.get("penguins"), dict):
        raise ConfigError("wallets file must be an object with a 'penguins' object")
    file_network = document.get("network")
    if file_network is not None and file_network != network:
        raise ConfigError("wallets file network does not match X402_NETWORK")
    default_price = document.get("default_price_usd", DEFAULT_PRICE_USD)
    penguins = []
    for username, entry in sorted(document["penguins"].items()):
        if not isinstance(entry, dict):
            raise ConfigError(f"{username}: wallet entry must be an object")
        topics = entry.get("topics", [])
        if not isinstance(topics, list) or not all(isinstance(t, str) for t in topics):
            raise ConfigError(f"{username}: topics must be a list of strings")
        penguins.append(
            Penguin(
                username=str(username),
                pay_to=str(entry.get("pay_to", "")),
                price_usd=str(entry.get("price_usd", default_price)),
                nickname=str(entry.get("nickname", "")),
                archetype=str(entry.get("archetype", "")),
                topics=tuple(topics),
            )
        )
    if not penguins:
        raise ConfigError("wallets file lists no penguins")
    return tuple(penguins)


def load_blocklist(path: Path) -> tuple[str, ...]:
    """Same format as the bots-filter list: one entry per line, ``#`` comments."""
    from .moderation import fold

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise ConfigError(f"X402_BLOCKLIST_PATH unreadable ({type(error).__name__})") from error
    entries = [fold(line.split("#", 1)[0]) for line in lines]
    return tuple(dict.fromkeys(e for e in entries if e))
