"""CLI test client for the x402-gateway (Base Sepolia by default, Mainnet by explicit flag).

Security invariants:
- The payer private key is ONLY read from a local environment variable (default
  ``X402_PAYER_PRIVATE_KEY``), never from a CLI flag or a file inside the repo.
- The client is pinned to a single CAIP-2 network (``eip155:84532`` by default),
  so a testnet run can never sign a mainnet payment challenge.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from eth_account import Account
from x402 import x402Client
from x402.http.clients.httpx import x402AsyncTransport, x402HttpxClient
from x402.http.utils import decode_payment_required_header, decode_payment_response_header
from x402.mechanisms.evm.exact import register_exact_evm_client
from x402.mechanisms.evm.signers import EthAccountSigner

BASE_SEPOLIA = "eip155:84532"
BASE_MAINNET = "eip155:8453"
EXPLORERS = {
    BASE_SEPOLIA: "https://sepolia.basescan.org/tx/",
    BASE_MAINNET: "https://basescan.org/tx/",
}
DEFAULT_KEY_ENV = "X402_PAYER_PRIVATE_KEY"


class ClientConfigError(ValueError):
    """Invalid client invocation or missing environment variable."""


def explorer_url(network: str, tx_hash: str | None) -> str | None:
    if not tx_hash:
        return None
    prefix = EXPLORERS.get(network)
    return f"{prefix}{tx_hash}" if prefix else None


def load_account_from_env(
    env: Mapping[str, str] | None = None,
    *,
    key_env: str = DEFAULT_KEY_ENV,
):
    """Load an EVM LocalAccount strictly from an environment variable."""
    source = os.environ if env is None else env
    raw_key = source.get(key_env, "").strip()
    if not raw_key:
        raise ClientConfigError(
            f"Missing payer private key in environment variable {key_env!r}. "
            "Export it locally; never store keys in the repository."
        )
    try:
        return Account.from_key(raw_key)
    except Exception as error:
        raise ClientConfigError(f"Invalid private key in {key_env!r}") from error


def build_x402_client(account: Any, network: str) -> x402Client:
    if network not in EXPLORERS:
        raise ClientConfigError(f"Unsupported network {network!r}; use {tuple(EXPLORERS)}")
    client = x402Client()
    register_exact_evm_client(client, EthAccountSigner(account), networks=network)
    return client


@dataclass(frozen=True)
class AskOutcome:
    status_code: int
    body: Any
    tx_hash: str | None = None
    settled: bool = False
    network: str | None = None
    payer: str | None = None
    explorer: str | None = None
    payment_required: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status_code": self.status_code,
            "settled": self.settled,
            "tx_hash": self.tx_hash,
            "network": self.network,
            "payer": self.payer,
            "explorer_url": self.explorer,
            "body": self.body,
        }
        if self.payment_required is not None:
            result["payment_required"] = self.payment_required
        return result


def _json_or_text(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return response.text


async def fetch_catalog(
    base_url: str,
    *,
    timeout_s: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    url = base_url.rstrip("/") + "/penguins"
    async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as http:
        response = await http.get(url)
        response.raise_for_status()
        return response.json()


async def probe_402(
    base_url: str,
    penguin: str,
    question: str,
    *,
    caller_name: str | None = None,
    timeout_s: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AskOutcome:
    """Send an unsigned POST /penguins/{penguin}/ask and decode the 402 challenge."""
    url = f"{base_url.rstrip('/')}/penguins/{penguin}/ask"
    payload: dict[str, Any] = {"question": question}
    if caller_name:
        payload["caller_name"] = caller_name
    async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as http:
        response = await http.post(url, json=payload)
    required = None
    header = response.headers.get("payment-required")
    if header:
        decoded = decode_payment_required_header(header)
        required = decoded.model_dump(mode="json")
    return AskOutcome(
        status_code=response.status_code,
        body=_json_or_text(response),
        payment_required=required,
    )


async def paid_ask(
    base_url: str,
    penguin: str,
    question: str,
    *,
    account: Any,
    network: str = BASE_SEPOLIA,
    caller_name: str | None = None,
    timeout_s: float = 30.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AskOutcome:
    """Send a paid POST /penguins/{penguin}/ask, signing EIP-3009 on 402."""
    x402_client = build_x402_client(account, network)
    url = f"{base_url.rstrip('/')}/penguins/{penguin}/ask"
    payload: dict[str, Any] = {"question": question}
    if caller_name:
        payload["caller_name"] = caller_name
    if transport is not None:
        wrapped = x402AsyncTransport(x402_client, transport=transport)
        async with httpx.AsyncClient(transport=wrapped, timeout=timeout_s) as http:
            response = await http.post(url, json=payload)
    else:
        async with x402HttpxClient(x402_client, timeout=timeout_s) as http:
            response = await http.post(url, json=payload)

    tx_hash = None
    settled = False
    resp_network = network
    payer = account.address
    payment_header = response.headers.get("payment-response")
    if payment_header:
        settlement = decode_payment_response_header(payment_header)
        settled = bool(settlement.success)
        tx_hash = settlement.transaction or None
        resp_network = settlement.network or network
        payer = settlement.payer or payer
    return AskOutcome(
        status_code=response.status_code,
        body=_json_or_text(response),
        tx_hash=tx_hash,
        settled=settled,
        network=resp_network,
        payer=payer,
        explorer=explorer_url(resp_network, tx_hash),
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Test client for x402-gateway (reads payer private key only from env)."
    )
    parser.add_argument("--base-url", required=True, help="Gateway base URL (e.g. https://pay...)")
    parser.add_argument(
        "--network",
        default=BASE_SEPOLIA,
        choices=tuple(EXPLORERS),
        help="Expected CAIP-2 network (default: Base Sepolia eip155:84532).",
    )
    parser.add_argument(
        "--key-env",
        default=DEFAULT_KEY_ENV,
        help=f"Environment variable holding the payer private key (default: {DEFAULT_KEY_ENV}).",
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout in seconds.")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("catalog", help="Fetch GET /penguins (free).")

    ask_cmd = sub.add_parser("ask", help="POST /penguins/<name>/ask (402 -> sign -> 200).")
    ask_cmd.add_argument("--penguin", required=True, help="Penguin username (e.g. lolaritmo).")
    ask_cmd.add_argument("--question", required=True, help="Question text (<= 300 chars).")
    ask_cmd.add_argument("--caller", default="TestAgent", help="Optional caller_name.")
    ask_cmd.add_argument(
        "--dry-run-402",
        action="store_true",
        help="Do not sign: only fetch and decode the 402 PAYMENT-REQUIRED challenge.",
    )
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace) -> int:
    if args.command == "catalog":
        catalog = await fetch_catalog(args.base_url, timeout_s=args.timeout)
        print(json.dumps(catalog, ensure_ascii=False, indent=2))
        return 0

    if args.dry_run_402:
        outcome = await probe_402(
            args.base_url,
            args.penguin,
            args.question,
            caller_name=args.caller,
            timeout_s=args.timeout,
        )
        print(json.dumps(outcome.to_dict(), ensure_ascii=False, indent=2))
        return 0 if outcome.status_code == 402 else 1

    account = load_account_from_env(key_env=args.key_env)
    outcome = await paid_ask(
        args.base_url,
        args.penguin,
        args.question,
        account=account,
        network=args.network,
        caller_name=args.caller,
        timeout_s=args.timeout,
    )
    print(json.dumps(outcome.to_dict(), ensure_ascii=False, indent=2))
    return 0 if outcome.status_code == 200 and outcome.settled else 1


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parse_args(argv)
        return asyncio.run(_run(args))
    except ClientConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
