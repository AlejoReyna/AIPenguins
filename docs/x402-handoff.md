# x402: estado y relevo para las Fases 5–6

Diseño: [`x402-wallets.md`](x402-wallets.md). Este documento resume lo construido en las
Fases 1–4, cómo verificarlo y qué falta. Cada fase se cerró con un validador independiente
contra la matriz de validación; los veredictos están resumidos abajo.

## Ramas (worktree `.local/x402-wallets`, nunca el checkout principal)

Apiladas, cada una sobre la anterior; ninguna está empujada ni tiene PR.

| Rama | Commit | Contenido |
|---|---|---|
| `docs/x402-wallets` | `7d7ea6a` (base) | Punto de partida (main de entonces). |
| `feat/x402-phase1` | `13bd654`, `ca0d6ef` | Diseño + gateway FastAPI con `PaymentMiddlewareASGI`, backend stub. |
| `feat/x402-phase2` | `5336983` | Puente stdlib `containers/bots/bots/x402_bridge.py` (`bots:9103`) + `BridgeBackend`. |
| `feat/x402-phase3` | `fa4f614` | Multi-pingüino, validación antes de `/verify`, rate limits, reentrega por nonce, `payments.jsonl`, `/metrics`. |
| `feat/x402-phase4` | ver `git log` | `infra/cluster/x402.tf` (opt-in) + cambios condicionales en `bots.tf` y `game.tf`. |

## Cómo verificar

```bash
# Gateway (Python 3.12, deps fijadas)
cd containers/x402
uv venv -p 3.12 .venv && VIRTUAL_ENV=.venv uv pip install -r requirements-dev.txt
.venv/bin/python -m pytest            # 115 tests
uvx ruff check . && uvx ruff format --check .

# Bots (stdlib; runner canónico, NO `unittest discover`)
uv run -p 3.11 --no-project python scripts/test-bots.py --quiet
# esperado: 471 run, 0 failures, 3 errors. Los 3 errores son preexistentes:
# test_lab_overlay_patch necesita vendor/houdini y vendor/dash, que no están en el worktree.

# Terraform
cd infra/cluster && terraform fmt -check . && terraform validate
```

### Plan offline sin tocar el Pi (método usado para F4-01/F4-02)

No hubo acceso al clúster. Se planificó desde estado vacío contra un kubeconfig falso
(`server: https://127.0.0.1:1`) con variables tipo producción, en **copias** del árbol
(`git ls-files -co -- infra monitoring containers/bots/cast`), y se compararon los
`planned_values` por dirección (`terraform show -json`) entre la rama base y la nueva:

1. Quitar en la copia los bloques `import { ... }` de `web.tf` y `bots-settings.tf` (consultan
   la API viva); hacerlo igual en base y rama.
2. `terraform init -backend-config=path=<scratch>/x.tfstate`, luego
   `terraform plan -refresh=false -lock=false -var-file=<vars> -out=<plan>` con `set -e`:
   **comprobar que el plan termina sin `Error:`** antes de comparar (un plan fallido deja el
   archivo `-out` anterior).
3. Resultado Fase 4: con `x402_enabled = false`, 43 = 43 recursos con valores idénticos; con
   `true` (Sepolia, `bridge`, 2 wallets), +9 recursos y solo cambian `kubernetes_deployment_v1.bots[0]`
   (puerto 9103 + `BOTS_X402_BRIDGE_PORT`) y `kubernetes_network_policy_v1.game[0]` (NotIn añade
   `x402-gateway` y `bots`).

Limitación: es estado vacío, no el estado real del Pi. Antes de cualquier `apply` real hay que
correr `terraform plan` contra el Pi (con las tfvars reales y los `import`) y revisarlo.

## Invariantes que no se pueden romper

- Solo se **reciben** pagos: `payTo` públicos; cero llaves privadas en el Pi, k3s o git.
- Credenciales CDP solo en el Secret manual `cdp-facilitator`; nunca en Terraform.
- `containers/bots/` sigue siendo stdlib puro (Python 3.11).
- Nunca `/settle` si `Brain`, `SpendLedger` u `OutputFilter` fallan: el puente responde 503/422
  explícito (sin línea enlatada) y el middleware no liquida con status >= 400. Cuidado: **liquida
  cualquier status < 400, incluidos redirects**; por eso `redirect_slashes=False` y el guard
  rechaza variantes no canónicas de la ruta.
- Antes de `/verify`: límite por IP, 404 de pingüino/ruta no canónica, cuerpo ≤ 2 KiB, JSON,
  filtro de entrada. Después de `/verify` y antes de la `Brain`: límite por payer.
- La reentrega por nonce solo sirve a la misma petición firmada idéntica (path, payer,
  sha256 del header y del cuerpo); otro uso del nonce → 409. El nonce es público on-chain.
- `budget.json` no cambia de esquema; `payments.jsonl` va en su propio PVC.

## Decisiones tomadas por el dueño

- Pingüino desconectado o fuera de sala → `503 offline` sin gasto (no se contesta con `sala: null`).
- Las fases siguientes las ejecuta otro agente; este documento es el relevo.

## Pendiente

### Fase 5 — E2E en Base Sepolia + Grafana (+ `/tip` opcional)

Necesita al dueño:
1. Direcciones `payTo` públicas de Base Sepolia por pingüino (solo `0x…`).
2. Una wallet pagadora aparte con USDC de faucet (y algo de ETH de Sepolia); su llave se queda
   en la máquina del operador.
3. Docker encendido: el pipeline de releases **no** construye `x402`; hay que construir y
   publicar a mano (`docker build --platform linux/arm64 -t <registry_prefix>/x402:<tag> containers/x402`).
   La imagen nunca se ha construido aún.
4. Hostname público en Cloudflare Tunnel → `http://x402-gateway.clubpenguin.svc.cluster.local:8000`,
   solo `^/(penguins|healthz)`, nunca `/metrics`.
5. Aprobación explícita del plan real contra el Pi antes del `apply` (reinicia el pod `bots`).
6. Opcional en testnet: Secret `cdp-facilitator`.

Trabajo técnico: panel "Economía x402" en `monitoring/` (`x402_revenue_micros_total` vs
`x402_llm_cost_micros_total` y gasto del `SpendLedger`), cliente x402 de prueba, verificación de
F5-01..F5-03 (tx en BaseScan, RAM/CPU del gateway, chat en juego normal, cruce de `tx_hash` entre
`payments-*.jsonl`, `budget.json` y Grafana).

### Fase 6 — Base Mainnet (solo config)

`x402_network = "eip155:8453"`, direcciones mainnet en `x402_penguin_wallets`, Secret
`cdp-facilitator` obligatorio (el pod no arranca sin él en mainnet), `x402_backend = "bridge"`
(Terraform rechaza `stub` en mainnet). Verificar con un pago real de `$0.01`.

## Observaciones abiertas (no bloqueantes)

Validador Fase 4: **APROBADO PARA FASE 5**, sin blockers. Además de base vs rama con prodlike,
comprobó con x402 apagado los defaults, solo juego, party con blocklist y puffle (todo
`changed=[]`), 13 casos negativos y que `checksum/wallets` cambia al rotar un payTo. Tras el
veredicto se corrigieron dos observaciones: el pod del gateway ya no lleva `game_labels`
(game-ingress confía en esa etiqueta para entrar a postgres/redis/houdini) y `$0.00` se rechaza
en el plan. Siguen abiertas:

- `fs_group` no se aplica a hostPath de local-path; la escritura en `/var/lib/x402` depende de
  que el provisioner cree el directorio 0777 (igual que bots).
- Read-only root sin probar en ejecución: al publicar la imagen, correr
  `docker run --read-only --user 10402:10402 --tmpfs /tmp ...` con `CDP_API_KEY_*` puestas.
- `docs/architecture.md` no lista aún las 3 NetworkPolicies nuevas.
- `docs/architecture.md` menciona una política `egress-internal-only` aplicada a mano; revisar el
  estado vivo antes de activar.

- Homoglifos (`．com`, `ｈｔｔｐｓ://`) pasan la validación del gateway; en paridad con
  `bots/safety.py`. El `OutputFilter` del puente devuelve 422 sin liquidar. Arreglo posible: NFKC
  antes de los regex en ambos lados.
- El servidor HTTP del puente no limita conexiones simultáneas (no consume slots de preguntas).
- Si el gateway agota su timeout (12 s), el LLM del puente (timeout 10 s) puede terminar y
  cobrarse en el ledger sin `/settle`; acotado y fail-closed.
- Los topes USD diario/semanal del `SpendLedger` son compartidos: el tráfico x402 (P0) adelanta el
  corte de P2/P1. Vigilarlo con el panel de la Fase 5.
- Concurrencia hacia Moonshot: jugadores + hasta 2 de x402; si la API key tiene límite, es compartido.
