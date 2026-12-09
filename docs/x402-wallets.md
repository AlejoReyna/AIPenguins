# Wallets x402 para pingüinos de IA (Diseño)

> **Estado:** Propuesta de diseño (sin implementación de código aún).
> **Alcance de Fase 1:** Solo **recepción** de micropagos HTTP 402 (protocolo **x402 v2**) en **Base Sepolia** (`eip155:84532`, USDC de prueba), con promoción a **Base Mainnet** (`eip155:8453`) mediante cambio de configuración únicamente.

Este documento diseña cómo dotar a los pingüinos de IA de AIPenguins (`containers/bots/`) de direcciones públicas para cobrar consultas HTTP externas mediante [x402](https://docs.cdp.coinbase.com/x402) sin tocar el cliente Flash/Ruffle ni el flujo del juego, sin introducir llaves privadas en la Raspberry Pi ni en Git, y reutilizando la `Brain`, el `OutputFilter` y el `SpendLedger` existentes.

---

## Principios y restricciones

1. **El juego no cambia.** Los jugadores dentro de Glaciar no tienen wallet ni ven flujos de pago. Quienes pagan son agentes de IA o usuarios externos vía HTTP.
2. **Fase 1 es solo recepción (`payTo` público).** Ninguna llave privada vive en la Raspberry Pi, en k3s ni en el repositorio.
3. **Secretos fuera de Terraform y Git.** Las credenciales del facilitador CDP (`CDP_API_KEY_ID`, `CDP_API_KEY_SECRET`) se crean manualmente como Secret de k3s, siguiendo exactamente la misma convención que `bot-credentials`, `moonshot-api`, `bots-dialog-salt` y `cloudflared-token`.
4. **Reutilización con único dueño del estado.** Las respuestas pasan por la misma `Brain` (siguiendo el patrón de `bots/phone.py`), respetan `OutputFilter` (`bots/safety.py`) y contabilizan el costo LLM en el mismo `SpendLedger` (`bots/spend.py`).
5. **Fail-closed y sin cobrar por fallos.** Si el LLM, el `SpendLedger` o el filtro de seguridad fallan, el servicio responde error (`503`/`422`) **antes** de la liquidación (`/settle`) para que el cliente no pague por una respuesta fallida.
6. **Red configurable (CAIP-2).** Toda la capa x402 usa identificadores CAIP-2 (`eip155:84532` en testnet → `eip155:8453` en mainnet) y URL de facilitador por configuración.

---

## 1. Diagrama de componentes y topología

### Decisión clave: ¿mismo proceso o servicio aparte?

**Recomendación: servicio HTTP separado (`x402-gateway` en `containers/x402/`)** que se comunica por HTTP interno de clúster con un puente liviano en `bots` (`:9103`).

| Criterio | Mismo proceso (`bots`) | Servicio aparte (`x402-gateway` → `bots:9103`) |
|---|---|---|
| **Dependencias e imagen** | Rompe el diseño stdlib-only de `containers/bots/Dockerfile`; añade `fastapi`, `uvicorn`, `pydantic`, `httpx`, `x402[evm,fastapi]`, `cdp-sdk` al pod del juego. | `bots` sigue siendo Python 3.11 stdlib puro (`192Mi` límite). Las dependencias Web3/FastAPI quedan aisladas en `x402-gateway`. |
| **Estabilidad del mundo** | Un bug, spike HTTP o reinicio del gateway desconecta a los 26 pingüinos de Houdini (`replicas = 1`, `strategy = Recreate`). | Reiniciar, escalar o rotar wallets en `x402-gateway` no toca las sesiones AS2 ni el event loop de `bots`. |
| **Aislamiento de secretos** | Un solo pod tendría `bot-credentials`, `MOONSHOT_API_KEY`, `BOTS_DIALOG_LOG_SALT` y `CDP_API_KEY_*`. | `x402-gateway` solo ve `CDP_API_KEY_*` y direcciones públicas `payTo`. `bots` solo ve `MOONSHOT_API_KEY` y `bot-credentials`. |
| **Dueño de `SpendLedger` y `Brain`** | Directo en memoria. | Sigue siendo único en `bots`: `x402-gateway` llama a `POST http://bots-internal:9103/internal/ask`, evitando contención sobre el PVC `ReadWriteOnce` `bots-budget`. |

### Arquitectura en k3s (Raspberry Pi 5)

```mermaid
flowchart LR
  Client(["Agente IA / Cliente HTTP"]) -->|"HTTPS (PAYMENT-SIGNATURE)"| CF["Cloudflare Tunnel<br/>(cloudflared)"]

  subgraph Pi["Raspberry Pi 5 · k3s (namespace: clubpenguin)"]
    CF -->|"TCP 8000<br/>(NetPol: x402-from-cloudflared)"| GW["x402-gateway<br/>FastAPI + PaymentMiddlewareASGI<br/>x402ResourceServer + ExactEvmServerScheme"]
    GW -->|"TCP 9103 interno<br/>(NetPol: bots-from-x402)"| Bridge["bots pod (:9103)<br/>x402_bridge → ExternalAskBrain<br/>OutputFilter + SpendLedger"]
    GW --- PayPVC[("PVC x402-payments<br/>payments.jsonl")]
    CM["ConfigMap:<br/>bots-x402-wallets"] --> GW
    CDPSec["Secret manual:<br/>cdp-facilitator"] --> GW
    Bridge --- BudgetPVC[("PVC bots-budget<br/>budget.json")]
    Bridge <-->|"TCP 6112 / 9876"| Houdini["Houdini<br/>(sin cambios)"]
  end

  GW -->|"HTTPS 443<br/>POST /v2/x402/verify<br/>POST /v2/x402/settle"| Fac["CDP x402 Facilitator<br/>(Base Sepolia / Base Mainnet)"]
  Bridge -->|"HTTPS 443"| LLM[("Moonshot Kimi K2.6")]
  Prom["Prometheus<br/>(monitoring-lab)"] -.->|"scrape :8000/metrics"| GW
  Prom -.->|"scrape :9102/metrics"| Bridge
```

### Ingress y NetworkPolicies en k3s

El clúster ya expone tráfico público mediante **Cloudflare Tunnel** (`infra/cluster/cloudflared.tf`), sin exponer puertos del Pi directamente a Internet:

- **Hostname dedicado en el túnel existente** (ej. `pay.aipenguins.xyz` o `api.aipenguins.xyz`) apuntando a `http://x402-gateway.clubpenguin.svc.cluster.local:8000`.
  - Ventaja: no toca `containers/web/`, `nginx`, `start-nginx.sh` ni `web.tf`, y evita que reglas de caché o límites de headers de nginx interfieran con `PAYMENT-SIGNATURE` / `PAYMENT-RESPONSE`.
- **NetworkPolicies aditivas** (mismo patrón estricto de `infra/cluster/bots.tf` y `cloudflared.tf`):
  1. `x402-from-cloudflared` (Ingress en `app: x402-gateway`): solo permite TCP `8000` desde `app: cloudflared` y desde `monitoring-lab` (scrape Prometheus).
  2. `x402-egress` (Egress en `app: x402-gateway`): solo permite DNS (`kube-dns:53`), TCP `9103` hacia `app: bots`, y HTTPS `443` público excluyendo rangos privados (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `127.0.0.0/8`) para hablar con el facilitador CDP.
  3. `bots-from-x402` (Ingress en `app: bots`): solo permite TCP `9103` desde `app: x402-gateway`. El puerto `9103` nunca se expone fuera del namespace.

### Cómo se arma `x402-gateway` con el SDK actual de Python

El paquete `x402[evm,fastapi]` (junto con `cdp-sdk` para autenticar contra el facilitador de Coinbase) expone las primitivas v2:

- `HTTPFacilitatorClient(create_facilitator_config())` (toma `CDP_API_KEY_ID` y `CDP_API_KEY_SECRET` del entorno; en tests o testnet sin credenciales CDP puede usar `FacilitatorConfig(url=...)`).
- `x402ResourceServer(facilitator_client)` registrando `server.register(NETWORK, ExactEvmServerScheme())` donde `NETWORK` es `"eip155:84532"` (Base Sepolia) o `"eip155:8453"` (Base Mainnet).
- `PaymentMiddlewareASGI(app, routes=routes, server=server)`:
  - `routes` es un diccionario `dict[str, RouteConfig]` construido al arrancar a partir del ConfigMap de wallets, con **una entrada explícita por pingüino habilitado** (ej. `"POST /penguins/lolaritmo/ask"` → `PaymentOption(scheme="exact", pay_to="0x...", price="$0.01", network=NETWORK)`).
  - Registrar una ruta explícita por pingüino (en lugar de un wildcard con `pay_to` mutado en runtime) garantiza que el `payTo` anunciado en el desafío `402` y el verificado en `/verify` + `/settle` sean deterministas y coincidan byte a byte.
  - Mantener `description` ≤ 500 caracteres en cada `RouteConfig` (el facilitador CDP valida estrictamente ese límite y rechaza con `400` descripciones más largas).
  - Evaluar `sync_facilitator_on_start=False` (o manejo tolerante en startup) para que una caída transitoria del facilitador no impida que el pod arranque y sirva `/healthz` y `GET /penguins`.

---

## 2. Endpoints, precios y reutilización de `Brain`

### Tabla de endpoints públicos (`x402-gateway:8000`)

| Método y ruta | Pago x402 | Precio inicial | Descripción |
|---|---|---|---|
| `GET /healthz`, `GET /readyz` | Gratis | — | Probes de k3s (`/readyz` verifica alcance a `bots:9103` y carga del mapa de wallets). |
| `GET /penguins` | Gratis | — | Catálogo público de pingüinos cobrando por x402: `username`, `nickname`, `archetype`, `topics`, `pay_to`, `network`, `asset`, `price_usd` y rutas disponibles. |
| `POST /penguins/{nombre}/ask` | **Requerido** (`exact`) | **`$0.01`** (USDC) | Envía una pregunta al pingüino y devuelve su respuesta en personaje generada por `Brain`. |
| `POST /penguins/{nombre}/tip` *(opcional, PR 5)* | **Requerido** (`exact`) | **`$0.05`** (o tiers fijos) | Propina directa al `pay_to` del pingüino; devuelve agradecimiento en personaje (sin costo LLM obligatorio o P1) y opcionalmente una pose (`dance`/`wave`) si el bot está conectado. |

### Contrato de `POST /penguins/{nombre}/ask`

**Request:**
```http
POST /penguins/lolaritmo/ask HTTP/1.1
Content-Type: application/json
PAYMENT-SIGNATURE: <base64 payload EIP-3009 firmado por el cliente>

{
  "question": "Cual es tu paso favorito en la Disco?",
  "caller_name": "AgenteExterno"
}
```

- Si falta `PAYMENT-SIGNATURE`, `PaymentMiddlewareASGI` responde `402 Payment Required` con el header `PAYMENT-REQUIRED` detallando `scheme: "exact"`, `network: "eip155:84532"`, `payTo`, `amount` (`"10000"`, 6 decimales de USDC) y `asset` (contrato USDC de la red).
- Si `{nombre}` no existe o no tiene wallet configurada, el gateway responde `404 Not Found` antes de cobrar.

**Response `200 OK`:**
```http
HTTP/1.1 200 OK
Content-Type: application/json
PAYMENT-RESPONSE: <base64 confirmación de settlement con tx hash>

{
  "penguin": "lolaritmo",
  "nickname": "Lola Ritmo",
  "reply": "El giro doble en la pista, crack! Vienes o miras?",
  "source": "llm",
  "room": "Disco",
  "payment": {
    "network": "eip155:84532",
    "pay_to": "0x...",
    "amount_usd": "0.01",
    "amount_atomic": "10000"
  }
}
```

El `tx_hash` no va en el cuerpo: el handler responde antes de `/settle`, así que el hash solo existe en el header `PAYMENT-RESPONSE` que el middleware añade tras liquidar.

### Reutilización de `PhoneBrain`, cuota y `SpendLedger`

El puente interno en `bots` (`bots/x402_bridge.py`, puerto `9103`) sigue el mismo patrón de `bots/phone.py` (`PhoneBrain` + `PhoneRelay`):

1. **Subclase `ExternalAskBrain(Brain)`:**
   - Reutiliza las capas estables de prompt (`GLOBAL_RULES`, `FICHA`, `SITUACION` con la sala real actual del pingüino) para mantener intacto el prompt caching de Moonshot.
   - Marca el turno como `tipo: "pregunta_externa_x402"` con `instruccion_del_canal` equivalente a `PHONE_CHANNEL_NOTE`: *"Te escriben desde fuera de la isla: no están en tu sala. Contesta corto y en tu personaje. Puedes contar dónde estás según SITUACION.sala, pero no prometas moverte ni aceptar comandos."*
   - Aplica la misma tubería `text.sanitize` → `OutputFilter.check`.
2. **Aislamiento de memoria y privacidad:**
   - La memoria de corto plazo para pagadores externos se indexa en un espacio de claves separado (ej. `f"x402:{payer_address.lower()}"` en un diccionario acotado con TTL, nunca mezclado con los `player_id` numéricos de Houdini ni persistido en `recall.sqlite`).
   - Las conversaciones x402 **no** se escriben al chat de Houdini ni al feed público `/dialog/feed.json` (igual que el teléfono EPF es privado).
3. **Prioridad y cuotas en `SpendLedger`:**
   - Una consulta pagada cuesta \$0.01 (10 000 micro-USD) y consume típicamente ~500–1 500 micro-USD de Moonshot Kimi K2.6 (margen positivo amplio).
   - Se ejecuta con prioridad **`spend.P0`** (no se apaga al 80 % ni al 95 % del techo diario como P2/P1), pero **sigue sujeta a los límites duros** de `SpendLedger` (`daily_usd`, `weekly_usd`, `monthly_usd`, `per_minute`).
   - El puente interno devuelve `llm_cost_micros` (el costo real reconciliado por `SpendLedger.settle`) para que `x402-gateway` lo registre junto al ingreso.
   - **Diferencia crítica vs chat gratis / teléfono EPF:** En `Brain.reply`, cuando ocurre `ProviderError`, `SpendDenied` o un rechazo del `OutputFilter`, el juego hace fallback a una línea local enlatada. En el puente x402 **ese fallback se desactiva** (o se reporta explícitamente como `source != "llm"`): `x402-gateway` convierte ese resultado en `503 Service Unavailable` / `422 Unprocessable Entity` para abortar la liquidación del pago.

---

## 3. Mapeo pingüino → dirección `payTo` y rotación

### Estructura de configuración en Terraform y k3s

En Fase 1, las direcciones `payTo` son **datos públicos** (se anuncian en `GET /penguins` y en cada respuesta `402`). Por lo tanto, viven en un **ConfigMap** gestionado por Terraform (`infra/cluster/x402.tf`), no en un Secret:

```hcl
# Ejemplo conceptual en infra/cluster/x402.tf (no aplicar aún)
variable "x402_enabled" {
  type    = bool
  default = false
}

variable "x402_network" {
  description = "CAIP-2 network id: eip155:84532 (Base Sepolia) o eip155:8453 (Base Mainnet)."
  type        = string
  default     = "eip155:84532"
  validation {
    condition     = contains(["eip155:84532", "eip155:8453"], var.x402_network)
    error_message = "Solo se permiten Base Sepolia (eip155:84532) o Base Mainnet (eip155:8453)."
  }
}

variable "x402_default_price_usd" {
  type    = string
  default = "$0.01"
}

variable "x402_penguin_wallets" {
  description = "Mapa username de containers/bots/cast/*.json -> direccion EVM payTo publica."
  type        = map(string)
  default     = {}
  validation {
    condition = alltrue([
      for addr in values(var.x402_penguin_wallets) : can(regex("^0x[0-9a-fA-F]{40}$", addr))
    ])
    error_message = "Cada payTo debe ser una direccion EVM valida de 40 hex."
  }
}
```

- El ConfigMap `bots-x402-wallets` monta `/etc/x402/wallets.json` en `x402-gateway` en modo solo lectura (`read_only = true`), conteniendo `{ "network": "...", "default_price_usd": "$0.01", "penguins": { "lolaritmo": { "pay_to": "0x...", "price_usd": "$0.01" } } }`.
- Las credenciales del facilitador CDP se inyectan mediante `secret_key_ref` desde el Secret externo `cdp-facilitator` creado a mano en el Pi:
  ```bash
  kubectl -n clubpenguin create secret generic cdp-facilitator \
    --from-literal=CDP_API_KEY_ID='...' \
    --from-literal=CDP_API_KEY_SECRET='...'
  ```
- **Cambio de testnet a mainnet:** únicamente cambiar `x402_network = "eip155:8453"`, actualizar `x402_penguin_wallets` con direcciones de mainnet y verificar que `cdp-facilitator` tenga credenciales habilitadas para producción. Cero cambios de código.

### Procedimiento de rotación de una dirección `payTo`

1. Generar la nueva dirección fuera del Pi (hardware wallet / derivación BIP-44 offline / nueva cuenta en CDP Portal).
2. Actualizar la entrada del pingüino en `x402_penguin_wallets` en `terraform.tfvars` y ejecutar el plan/apply habitual (CD o manual).
3. El Deployment `x402-gateway` lleva la anotación:
   ```hcl
   "checksum/wallets" = sha256(jsonencode(kubernetes_config_map_v1.x402_wallets[0].data))
   ```
   (exactamente el mismo patrón que `checksum/cast` en `infra/cluster/bots.tf`), lo que dispara un rolling update automático y recarga la tabla `routes` de `PaymentMiddlewareASGI`.
4. **Requests en vuelo durante la rotación:** x402 es stateless. Si un cliente recibió un `402` con la dirección anterior segundos antes del rollout y envía su firma al pod nuevo, `/verify` rechazará el mismatch de `payTo` sin liquidar fondos y devolverá un nuevo `402` con la dirección actualizada para que el cliente reintente automáticamente.

---

## 4. Custodia de llaves y plan para Fase 2

### Fase 1: Recepción sin custodia en el Pi

- **Cero llaves privadas en la Raspberry Pi, en k3s ni en Git.**
- **Origen recomendado de las direcciones públicas:**
  - *Opción A (autocustodia offline):* Una única frase semilla en hardware wallet (o almacenamiento frío del operador), derivando 1 dirección por pingüino con índices BIP-44 fijos (`m/44'/60'/0'/0/{bot_index}`). Solo se exportan las direcciones públicas `0x...` a `terraform.tfvars`.
  - *Opción B (CDP Server Wallets en modo pasivo):* Crear las cuentas en Coinbase CDP Portal (`cdp.evm.get_or_create_account(name="penguin-lolaritmo")`) desde la máquina del operador y copiar solo las direcciones públicas al Pi. Facilita la transición a Fase 2 sin cambiar direcciones.
- **Superficie de riesgo en Fase 1:** Si el Pi es comprometido, el atacante **no puede robar fondos acumulados**. El peor escenario es modificar el `payTo` en memoria en el pod (detectable mediante auditoría periódica de `GET /penguins` contra el ConfigMap en Git) o abusar de la API de Moonshot (acotado por `SpendLedger`).

### Fase 2: Pingüinos que también gastan (x402 client / acciones autónomas)

En Fase 2, un pingüino podría pagar recursos externos vía x402 (p. ej. comprar datos, dar propinas a otros agentes o pagar servicios MCP). Eso requiere **capacidad de firma**.

#### Comparativa: CDP Server Wallets v2 vs Secret local en k3s

| Dimensión | CDP Server Wallets v2 (`cdp-sdk`) — **Recomendado** | Secret local en k3s (`eth-account` en el Pi) |
|---|---|---|
| **Dónde vive la llave privada** | En TEEs administrados por Coinbase; nunca entra al Pi ni a la RAM del contenedor. | En etcd de k3s en la SD/NVMe del Pi y en la RAM del proceso Python. |
| **Controles de gasto independientes** | **Wallet Policies v2** en servidor (límite por tx, tope diario, allowlist de contratos/destinos, red fija). Incluso si el pod es comprometido, CDP rechaza transacciones fuera de política. | Solo controles locales en código; un atacante con acceso al pod extrae la llave y vacía la wallet completa sin límites. |
| **Rotación y respaldos** | Centralizado en CDP; las credenciales en el Pi (`CDP_API_KEY_*`, `CDP_WALLET_SECRET`) son revocables sin mover fondos on-chain. | Rotar implica barrer fondos de hasta 26 direcciones y recrear Secrets manualmente. |
| **Dependencias y riesgos** | Dependencia de Coinbase (disponibilidad, términos de servicio, latencia de firma remota). | Cero dependencia externa para firmar, pero riesgo catastrófico ante compromiso físico o lógico del Pi. |

#### Controles obligatorios antes de activar Fase 2

1. **Separación Tesorería vs Caja Chica (Hot Wallet):** Las direcciones donde se reciben ingresos de Fase 1 **nunca** se usan directamente para gastar. Cada pingüino gastador tiene una wallet de gasto separada fondeada con saldo acotado (ej. ≤ \$5 USDC).
2. **Doble límite (defensa en profundidad):**
   - Límite local en `SpendLedger` (extensión `onchain_spend_micros` por pingüino y global).
   - Límite remoto en **CDP Wallet Policies v2** (máximo por firma, tope acumulado 24 h, solo red Base, solo token USDC, allowlist de receptores aprobados).
3. **El modelo nunca firma ni elige montos libremente:** Siguiendo el principio #4 de `docs/bots.md` (*"The model proposes, the code decides"*), el LLM solo puede proponer una intención cerrada de catálogo; el código determinista valida el precio, la allowlist y los presupuestos antes de invocar la firma.

---

## 5. Abuso, moderación y manejo de fallos

### Rate limiting (dos capas)

1. **Capa pre-pago (por IP):**
   - Reglas de rate limit en Cloudflare (borde del túnel) + limitador ligero en `x402-gateway` por IP de origen (`CF-Connecting-IP`): ej. `30 req/min` en `GET /penguins` y `10 req/min` en `POST /penguins/{nombre}/ask`.
   - Evita que un atacante sature el endpoint disparando miles de `402` o floods de `/verify` contra la cuota del facilitador CDP.
2. **Capa post-verificación (por dirección `payer`):**
   - Extraer la dirección `payer` del payload x402 verificado y aplicar cuota por wallet (ej. máx. `20 req/hora` por `payer` y concurrencia máxima global `MAX_INFLIGHT = 8`, igual que `bots/phone.py`).
   - Evita que un único pagador con fondos acapare los slots de `bots` o agote el `per_minute` de Moonshot afectando a los jugadores dentro de Glaciar.

### Moderación de entrada y salida

- **Pre-validación antes de `/settle` (idealmente antes de `/verify`):**
  - Tamaño máximo del body (ej. `2 KiB`), `question` obligatoria y ≤ `300` caracteres (mismo límite que `brain.py` y `phone.py`), `caller_name` ≤ `30` caracteres sanitizado.
  - Ejecutar `OutputFilter.check(question)` (URLs, correos, handles, secuencias largas de dígitos, blocklist de `bots-filter`) en el input; si dispara, responder `400 Bad Request` **sin cobrar**.
- **Filtro de salida:**
  - Toda respuesta generada por `ExternalAskBrain` pasa por `text.sanitize` y `OutputFilter.check`. Si el modelo produce texto bloqueado, **no** se sustituye por una línea local con `200 OK`; se rechaza internamente para evitar cobrar al cliente por una respuesta vacía/enlatada.
- **Aislamiento del juego:**
  - Las consultas x402 nunca se envían al servidor Houdini ni se publican en `/dialog/feed.json`. Un externo no puede usar el canal pagado para inyectar mensajes a jugadores reales.

### ¿Qué pasa si el pago se verifica/liquida pero la `Brain` falla?

El ciclo de vida de `PaymentMiddlewareASGI` en x402 v2 sigue el orden:

```mermaid
sequenceDiagram
  participant C as Cliente x402
  participant GW as x402-gateway (PaymentMiddlewareASGI)
  participant F as CDP Facilitator
  participant B as bots (:9103 · Brain + SpendLedger)

  C->>GW: POST /penguins/lolaritmo/ask + PAYMENT-SIGNATURE
  GW->>GW: Valida ruta, JSON, longitud (<=300), rate limit IP
  GW->>F: POST /v2/x402/verify (no mueve fondos aún)
  F-->>GW: valid=true, payer=0x...
  GW->>B: POST /internal/ask (timeout ~12s)
  alt Brain responde OK (source="llm", pasa OutputFilter)
    B-->>GW: 200 {reply, llm_cost_micros}
    GW->>F: POST /v2/x402/settle (ejecuta transferencia on-chain)
    F-->>GW: settled=true, transaction=0x...
    GW->>GW: Registra payments.jsonl + métricas Prometheus
    GW-->>C: 200 OK + PAYMENT-RESPONSE (tx_hash) + {reply}
  else Brain falla (SpendDenied / ProviderError / timeout / filtro)
    B-->>GW: 503 / 422 {error_reason}
    Note over GW,F: NO se llama a /settle — el cliente NO paga
    GW->>GW: Registra evento handler_failed + métricas
    GW-->>C: 503 Service Unavailable (sin cobro)
  end
```

**Casos borde residuales y mitigación:**

1. **`settlement_pending` en `/settle`:** Si el facilitador transmitió la tx pero no confirmó dentro del timeout síncrono, el SDK realiza **un reintento idempotente con exactamente el mismo payload** (nunca pedir nueva firma).
2. **`/settle` falla después de que `Brain` ya respondió** (p. ej. el pagador drenó su saldo entre `/verify` y `/settle`): `PaymentMiddlewareASGI` no devuelve la respuesta al cliente y responde error (`402`/`502`). El costo hundido de Moonshot (~$0.001) queda registrado en `SpendLedger` y en la métrica `x402_settle_errors_total`; si una dirección `payer` acumula varios fallos de settlement (ej. ≥ 3 en 1 h), se la bloquea temporalmente por abuso.
3. **Corte de red tras `/settle` exitoso antes de que el cliente reciba el `200`:** `x402-gateway` guarda un caché idempotente breve en memoria (TTL 5 min) indexado por el `nonce` de la autorización EIP-3009 con `(tx_hash, reply)` para auditoría y re-entrega segura si aplica, sin volver a invocar el LLM.

---

## 6. Observabilidad (pagos + `SpendLedger`)

### Separación de almacenamiento (preservando el fail-closed de `SpendLedger`)

En `infra/cluster/bots.tf`, `bots-budget` (`64Mi`, `prevent_destroy = true`) está aislado de `bots-dialog` (`1Gi`) precisamente para que un disco lleno en logs **nunca** provoque `SpendDenied('state')` en el ledger de gasto. Mantenemos la misma regla:

- `budget.json` **no cambia de esquema** (sigue guardando únicamente costos de inferencia y cuotas de `bots`, preservando compatibilidad con rollbacks).
- `x402-gateway` escribe un log append-only propio **`/var/lib/x402/payments-YYYY-MM-DD.jsonl`** (permisos `0600`, PVC dedicado `x402-payments` de `256Mi`, retención/rotación diaria).
- Si `payments.jsonl` no puede escribirse, se registra error en stdout y en métrica `x402_audit_write_errors_total` (alerta operativa), sin tumbar `bots`.

### Esquema de cada evento en `payments-YYYY-MM-DD.jsonl`

```json
{
  "ts": "2026-12-08T21:15:04Z",
  "request_id": "req_01J...",
  "penguin": "lolaritmo",
  "endpoint": "ask",
  "network": "eip155:84532",
  "asset": "USDC",
  "pay_to": "0x...",
  "payer": "0x...",
  "amount_micros": 10000,
  "llm_cost_micros": 820,
  "tx_hash": "0x...",
  "status": "settled",
  "latency_ms": 1420
}
```

- **Unidades consistentes:** tanto `amount_micros` (ingreso x402) como `llm_cost_micros` (costo reconciliado por `SpendLedger`) usan **enteros en micro-USD (`1e-6 USD`)**, exactamente igual que `bots/spend.py`.
- **Privacidad:** no se guarda el texto de la pregunta ni la respuesta en el log de pagos, ni se vincula `payer` con cuentas de jugadores de Houdini.

### Métricas Prometheus (`x402-gateway:8000/metrics`)

Scrapeadas por el Prometheus existente en `monitoring-lab`:

- `x402_requests_total{penguin, endpoint, status}` — conteo por código (`402`, `200`, `400`, `429`, `503`).
- `x402_revenue_micros_total{penguin, network}` — ingresos USDC liquidados en micro-USD (comparable 1:1 con el gasto de Moonshot en Grafana).
- `x402_llm_cost_micros_total{penguin}` — costo LLM atribuido al tráfico x402, para graficar **margen neto** (`revenue - llm_cost`).
- `x402_facilitator_duration_seconds{op}` — histograma de latencia para `verify` y `settle`.
- `x402_settle_errors_total{reason}` — fallos de liquidación y detección de wallets abusivas.

---

## 7. Plan de PRs pequeños

Cada PR es independiente, revisable y desplegable sin riesgo para el juego en producción (`x402_enabled = false` por defecto hasta el PR 4/5):

| PR | Alcance | Validación / Criterio de aceptación |
|---|---|---|
| **PR 1: MVP `/ask` para 1 pingüino en testnet** | Crear `containers/x402/` (Dockerfile ARM64 + FastAPI + `x402[evm,fastapi]` + `PaymentMiddlewareASGI`). Exponer `GET /healthz`, `GET /penguins` y `POST /penguins/{nombre}/ask` para **un solo pingüino** (p. ej. `lolaritmo`) en Base Sepolia (`eip155:84532`), con dirección `payTo` por variable de entorno `X402_PAY_TO` y backend de respuesta inyectable (stub local para arrancar). | Suite `pytest` con **facilitador simulado** (mock de `/verify` y `/settle`): (1) sin header → `402` con `payTo` y `$0.01`; (2) firma válida → `200` + `PAYMENT-RESPONSE`; (3) backend devuelve `503` → `/settle` **no** se llama. Cero cambios en Terraform ni en `bots`. |
| **PR 2: Puente interno `bots:9103` (`ExternalAskBrain` + `SpendLedger`)** | Añadir `containers/bots/bots/x402_bridge.py` (stdlib puro, mismo estilo que `MetricsServer` y `PhoneRelay`), reusando `Brain`, `OutputFilter` y `SpendLedger` (sin fallback silencioso 200 en error) y devolviendo `llm_cost_micros`. Conectar `x402-gateway` al puente por `X402_BOTS_INTERNAL_URL`. | Tests unitarios en `tests/test_x402_bridge.py`: verifica persona card, `OutputFilter`, reserva/reconciliación en `SpendLedger`, error explícito en `SpendDenied`/`ProviderError`, y que nada se escribe a `dialog_log` ni a Houdini. |
| **PR 3: Catálogo multi-pingüino, límites y observabilidad** | Cargar mapa de wallets desde archivo JSON (`X402_WALLETS_PATH`), `GET /penguins` dinámico, rate limit por IP y por `payer`, pre-validación de input antes de `/verify`, caché idempotente breve por nonce, `payments.jsonl` y `/metrics` Prometheus. | Tests cubriendo múltiples pingüinos con distinto `payTo`, rotación por recarga, rate limit `429`, bloqueo de input con URL/blocklist (`400` sin `/settle`) y emisión de métricas/JSONL. |
| **PR 4: Terraform en k3s (testnet, opt-in)** | Añadir `infra/cluster/x402.tf` (`x402_enabled = false` por defecto): Deployment `x402-gateway`, Service, PVC `x402-payments`, ConfigMap `bots-x402-wallets` con `checksum/wallets`, NetworkPolicies (`x402-from-cloudflared`, `x402-egress`, `bots-from-x402`) y referencia a Secret manual `cdp-facilitator`. Documentar creación manual del Secret y ruta en Cloudflare Tunnel. | `terraform validate` y `terraform plan` limpio con `x402_enabled = false` (cero diff en prod) y con `x402_enabled = true` en plan de prueba. |
| **PR 5: Prueba E2E en Base Sepolia + `/tip` opcional + Grafana** | Activar en testnet en el Pi con USDC de faucet en Base Sepolia, añadir panel "Economía x402" en `monitoring/` (ingresos vs gasto Moonshot) y, si se desea, endpoint `POST /penguins/{nombre}/tip`. | Transacción real verificada en Base Sepolia BaseScan, entrada en `payments.jsonl`, y paneles visibles en Grafana. |
| **PR 6: Promoción a Base Mainnet (solo config)** | Cambiar `x402_network` a `eip155:8453` y actualizar `x402_penguin_wallets` en `terraform.tfvars` con direcciones de mainnet. | Pago real de `$0.01` USDC en Base Mainnet liquidado y verificado sin cambios de código. |

---

## Referencias

- Documentación oficial x402 (Coinbase Developer Platform): https://docs.cdp.coinbase.com/x402
- Especificación y SDK de referencia (x402 Foundation): https://github.com/x402-foundation/x402
- Diseño actual de bots y `SpendLedger`: [docs/bots.md](bots.md)
- Infraestructura de despliegue en k3s: `infra/cluster/bots.tf`, `infra/cluster/bots-settings.tf`, `infra/cluster/cloudflared.tf`

---

## Activación en k3s (Fase 4)

`infra/cluster/x402.tf` no crea nada mientras `x402_enabled = false` (por defecto). Al activarlo:

1. **Imagen.** El pipeline de releases aún no construye `x402`; se publica a mano desde `containers/x402`:
   `docker build --platform linux/arm64 -t <registry_prefix>/x402:<tag> . && docker push <registry_prefix>/x402:<tag>`.
2. **Secret manual** `cdp-facilitator` (claves `CDP_API_KEY_ID`, `CDP_API_KEY_SECRET`). En Base Sepolia es opcional (se usa el facilitador público `x402.org`); en mainnet es obligatorio y el pod no arranca sin él.
3. **tfvars:** `x402_enabled`, `x402_image_tag`, `x402_network`, `x402_penguin_wallets` (claves = cards de `containers/bots/cast`). El modo `bridge` exige `bots_provider_mode = "api"`; `stub` solo existe en Sepolia. El plan falla si falta algo de esto.
4. **Cloudflare Tunnel:** hostname público (p. ej. `pay.<dominio>`) → `http://x402-gateway.clubpenguin.svc.cluster.local:8000`, con regla de ruta `^/(penguins|healthz)`; **nunca** `/metrics` (el gateway además responde 404 a `/metrics` cuando llega por Cloudflare).

Qué cambia en recursos existentes solo con `x402_enabled = true`:
- `bots`: puerto `9103` y `BOTS_X402_BRIDGE_PORT=9103` (con `x402_backend = "bridge"`).
- `game-ingress`: excluye `x402-gateway` y `bots`, que pasan a tener políticas propias: al gateway solo llegan `cloudflared` y Prometheus (`x402-from-cloudflared`); al puente `:9103` solo el gateway (`bots-from-x402`); `bots-metrics` sigue admitiendo `:9102` desde `monitoring-lab`. Así `X402_TRUST_CF_CONNECTING_IP=true` es seguro: nadie más alcanza el pod para falsificar esa cabecera.

Apagar después de haberlo activado: el PVC `x402-payments` tiene `prevent_destroy` (es el registro de auditoría de cobros), así que `x402_enabled = false` hará fallar el plan. Primero respalda los `payments-*.jsonl`, luego quita el `prevent_destroy` a mano o saca el PVC del estado (`terraform state rm`).
