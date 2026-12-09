# x402-gateway (Fases 1–2)

Servicio HTTP aparte que cobra preguntas a los pingüinos con x402 v2. Diseño completo en
[`docs/x402-wallets.md`](../../docs/x402-wallets.md). `containers/bots/` sigue
siendo stdlib puro; FastAPI, `x402` y `cdp-sdk` viven solo aquí.

Un pingüino (`lolaritmo`), solo **recibe** pagos. Fase 1 usa un backend stub (solo Base Sepolia);
Fase 2 añade `X402_BACKEND=bridge`, que pregunta a la `Brain` real a través del puente
`containers/bots/bots/x402_bridge.py` (`POST /internal/ask` en `bots:9103`).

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
| `X402_BACKEND` | `stub` | `stub` o `bridge`. El stub se niega a arrancar fuera de Base Sepolia. |
| `X402_BOTS_INTERNAL_URL` | — | Con `bridge`: `http://bots-internal:9103`. Solo cuenta como cobrable un `200` con `source: "llm"`. |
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

## Puente en `bots` (Fase 2)

Apagado salvo que `BOTS_X402_BRIDGE_PORT` tenga un puerto, y nunca activo con el proveedor
simulado. Usa su propio cliente Moonshot (sin reintentos) contra el mismo `SpendLedger`
(prioridad P0, mismos topes), así que no ocupa los slots de los jugadores.

| Variable (pod `bots`) | Default | Notas |
|---|---|---|
| `BOTS_X402_BRIDGE_PORT` | `0` (apagado) | `9103` en k3s. |
| `BOTS_X402_MAX_INFLIGHT` | `1` | 1 o 2 preguntas pagadas a la vez; el exceso es `503 busy` inmediato. |
| `BOTS_X402_MAX_PER_MINUTE` | `max(1, tope_por_minuto // 3)` | Debe quedar por debajo del tope por minuto del ledger. |
| `BOTS_X402_PROVIDER_TIMEOUT` | `10` | Segundos; menor que `X402_BACKEND_TIMEOUT_S` (12). |

Errores del puente: `400` petición inválida, `404` pingüino desconocido, `422`
`input_filtered`/`output_filtered`, `503` `offline`/`busy`/`rate`/`budget`/`provider_*`/`simulated_provider`.
Ninguno trae una línea local: el gateway los convierte en `503`/`422` y no liquida.
