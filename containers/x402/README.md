# x402-gateway (Fases 1–3)

Servicio HTTP aparte que cobra preguntas a los pingüinos con x402 v2. Diseño completo en
[`docs/x402-wallets.md`](../../docs/x402-wallets.md). `containers/bots/` sigue
siendo stdlib puro; FastAPI, `x402` y `cdp-sdk` viven solo aquí.

Solo **recibe** pagos. Desde la Fase 3 sirve varios pingüinos, uno por entrada de `X402_WALLETS_PATH`. Fase 1 usa un backend stub (solo Base Sepolia);
Fase 2 añade `X402_BACKEND=bridge`, que pregunta a la `Brain` real a través del puente
`containers/bots/bots/x402_bridge.py` (`POST /internal/ask` en `bots:9103`).

| Ruta | Pago |
|---|---|
| `GET /healthz` | gratis |
| `GET /penguins` | gratis |
| `GET /metrics` | gratis, solo dentro del clúster (404 si llega por Cloudflare) |
| `POST /penguins/{nombre}/ask` | precio del pingüino en USDC (`exact`), `$0.01` por defecto |

Orden de un pago: `402` → el cliente firma → `/verify` → handler → `/settle` solo si el
handler respondió `< 400`. Si el backend falla (`503`/`422`), se agota el tiempo o el
facilitador no responde, **no** se llama a `/settle` y el cliente no paga. El hash de la
transacción viaja en el header `PAYMENT-RESPONSE`.

## Configuración (solo variables de entorno)

| Variable | Default | Notas |
|---|---|---|
| `X402_WALLETS_PATH` | — | JSON público `{network, default_price_usd, penguins: {nombre: {pay_to, price_usd?, nickname?, archetype?, topics?}}}`. Su `network` debe coincidir con `X402_NETWORK`. |
| `X402_PAY_TO` | — | Sin `X402_WALLETS_PATH`: dirección pública `0x…` de `lolaritmo`. Nunca una llave privada. |
| `X402_NETWORK` | `eip155:84532` | CAIP-2. Solo Base Sepolia o Base Mainnet (`eip155:8453`). |
| `X402_PRICE_USD` | `$0.01` | |
| `X402_FACILITATOR_URL` | `https://x402.org/facilitator` | Se usa cuando no hay credenciales CDP. |
| `X402_BACKEND` | `stub` | `stub` o `bridge`. El stub se niega a arrancar fuera de Base Sepolia. |
| `X402_BOTS_INTERNAL_URL` | — | Con `bridge`: `http://bots-internal:9103`. Solo cuenta como cobrable un `200` con `source: "llm"`. |
| `X402_BACKEND_TIMEOUT_S` | `12` | |
| `X402_PAYMENTS_DIR` | — (apagado) | Directorio de `payments-YYYY-MM-DD.jsonl` (0600). Un fallo al escribir nunca tumba la petición. |
| `X402_BLOCKLIST_PATH` | — | Mismo formato que `bots-filter`. |
| `X402_TRUST_CF_CONNECTING_IP` | `false` | `true` detrás de Cloudflare Tunnel: limita por `CF-Connecting-IP`. |
| `X402_IP_ASK_PER_MINUTE` / `X402_IP_OTHER_PER_MINUTE` | `10` / `30` | Por IP, antes de `/verify`. `/healthz` nunca se limita. |
| `X402_PAYER_PER_HOUR` | `20` | Por wallet pagadora, después de `/verify` y antes de la `Brain`. |
| `CDP_API_KEY_ID`, `CDP_API_KEY_SECRET` | — | Solo desde el Secret manual `cdp-facilitator`; con ambas se usa el facilitador CDP. |

## Tests

```bash
cd containers/x402
uv venv -p 3.12 .venv && VIRTUAL_ENV=.venv uv pip install -r requirements-dev.txt
.venv/bin/python -m pytest
uvx ruff check . && uvx ruff format --check .
```

Los tests usan un facilitador simulado en memoria: no tocan la red ni mueven fondos.

## Antes de cobrar (Fase 3)

Todo esto ocurre antes de `/verify`, así que nunca se cobra: límite por IP (`429`),
pingüino desconocido (`404`), cuerpo > 2 KiB (`413`), JSON inválido o pregunta vacía/larga
(`400`), y URL, correo, handle, dígitos o blocklist en la pregunta o el nombre (`422`, mismos
patrones que el `OutputFilter` de `bots`, con un test de paridad). Un pago ya liquidado que
se reenvía con el mismo nonce (5 min) recibe la misma respuesta sin otra llamada al LLM ni
otro `/settle`; un duplicado aún en curso recibe `409`.

Cada pago verificado deja una línea en `payments.jsonl` con `status` `settled`,
`handler_failed` o `settle_failed`, en micro-USD, sin la pregunta, la respuesta ni ids de
jugadores. Métricas: `x402_requests_total`, `x402_revenue_micros_total`,
`x402_llm_cost_micros_total`, `x402_facilitator_duration_seconds`,
`x402_settle_errors_total`, `x402_rate_limited_total`, `x402_audit_write_errors_total`.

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
