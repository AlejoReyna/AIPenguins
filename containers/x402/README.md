# x402-gateway (Fase 1)

Servicio HTTP aparte que cobra preguntas a los pingüinos con x402 v2. Diseño completo en
[`docs/x402-wallets.md`](../../docs/x402-wallets.md). `containers/bots/` no cambia y sigue
siendo stdlib puro; FastAPI, `x402` y `cdp-sdk` viven solo aquí.

Fase 1: un pingüino (`lolaritmo`), Base Sepolia, backend stub, solo **recibe** pagos.

| Ruta | Pago |
|---|---|
| `GET /healthz` | gratis |
| `GET /penguins` | gratis |
| `POST /penguins/lolaritmo/ask` | `$0.01` USDC (`exact`) |

Orden de un pago: `402` → el cliente firma → `/verify` → handler → `/settle` solo si el
handler respondió `< 400`. Si el backend falla (`503`/`422`), se agota el tiempo o el
facilitador no responde, **no** se llama a `/settle` y el cliente no paga. El hash de la
transacción viaja en el header `PAYMENT-RESPONSE`.

## Configuración (solo variables de entorno)

| Variable | Default | Notas |
|---|---|---|
| `X402_PAY_TO` | — (obligatoria) | Dirección pública `0x…`. Nunca una llave privada. |
| `X402_NETWORK` | `eip155:84532` | CAIP-2. Solo Base Sepolia o Base Mainnet (`eip155:8453`). |
| `X402_PRICE_USD` | `$0.01` | |
| `X402_FACILITATOR_URL` | `https://x402.org/facilitator` | Se usa cuando no hay credenciales CDP. |
| `X402_BACKEND` | `stub` | El stub se niega a arrancar fuera de Base Sepolia. |
| `X402_BACKEND_TIMEOUT_S` | `12` | |
| `CDP_API_KEY_ID`, `CDP_API_KEY_SECRET` | — | Solo desde el Secret manual `cdp-facilitator`; con ambas se usa el facilitador CDP. |

## Tests

```bash
cd containers/x402
uv venv -p 3.12 .venv && VIRTUAL_ENV=.venv uv pip install -r requirements-dev.txt
.venv/bin/python -m pytest
uvx ruff check . && uvx ruff format --check .
```

Los tests usan un facilitador simulado en memoria: no tocan la red ni mueven fondos.
