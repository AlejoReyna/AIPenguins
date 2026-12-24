# Moderación del chat y límites de registro

## Qué se guarda y qué no

El servidor **no guarda el chat**. Houdini ya no escribe las líneas en su log
(`experiments/puffle_sim/houdini_patch.py`), y la detección nueva solo escribe una fila
cuando una línea rompe las reglas de AI Penguins:

| Categoría | Qué cubre |
|---|---|
| `abuso_infantil` | contenido sexual con menores |
| `violacion` | violación |
| `abuso_sexual` | abuso o acoso sexual, pedir packs o nudes |
| `ilicito` | vender o comprar drogas, armas, tarjetas clonadas; doxxear, hackear cuentas |

Las groserías no son una categoría y pasan normal.

Cada línea del chat del mundo (`m#sm`) pasa por `production/lab/moderation.py` antes que
/party, los pingüinos de IA y el envío a la sala. Las últimas líneas de cada jugador se
guardan **solo en memoria** durante 90 segundos para atrapar una frase partida en varios
mensajes. Si una línea coincide:

* no se muestra en la sala (los moderadores conectados sí la ven, como con el filtro de Houdini);
* se guarda en `lab_moderation_flag` esa línea y, si hizo falta, las líneas previas del mismo
  jugador que completaron la frase; nada más;
* a la tercera en la misma sesión el jugador queda silenciado hasta que se desconecte.

Nada se banea solo: las reglas son listas de palabras, atrapan lo obvio y algunos trucos
(acentos, números por letras, letras repetidas o separadas), pero pueden fallar en ambos
sentidos. Cada fila es una pista para que una persona la revise.

La tabla se crea sola al arrancar el mundo. Las filas de más de 90 días se borran al
arrancar (`LAB_MODERATION_RETENTION_DAYS`). `LAB_MODERATION_ENABLED=0` apaga todo.

### Revisar

```sh
kubectl -n clubpenguin exec postgres-0 -- psql -U houdini -d houdini -c \
  "SELECT id, created_at, penguin_id, username, category, message FROM lab_moderation_flag
   WHERE NOT reviewed ORDER BY created_at DESC LIMIT 50"
# marcar como revisada
kubectl -n clubpenguin exec postgres-0 -- psql -U houdini -d houdini -c \
  "UPDATE lab_moderation_flag SET reviewed = true WHERE id = 123"
```

Aparte de esto, los mensajes que un jugador manda a un pingüino de IA pueden quedar en la
bitácora de diálogos (`human_text`, `docs/bots.md`) mientras su interruptor esté prendido.

## Registro: correo opcional y una cuenta por conexión

El correo es opcional y solo sirve para recuperar la contraseña. El registro siempre guarda `''`:
si la persona escribió uno, le llega un enlace, y el correo se guarda cuando lo abre
(`containers/runtime/lab_account_email.py`, detalles en `docs/operations.md`).

Contra los registros en masa, `containers/runtime/lab_signup_limit.py` permite **1 cuenta por conexión
cada 24 horas**:

* nginx pasa la IP real (`CF-Connecting-IP` del túnel) en `X-Lab-Client-IP`, y la sobrescribe
  siempre, así que el navegador no puede inventarla.
* En Redis se guarda solo un HMAC de la IP, con caducidad de 24 horas. La IP nunca se guarda.
* IPv6 se agrupa por /64.
* Las IPs privadas (LAN, el clúster, CI y los scripts que crean bots) no tienen límite; por el túnel
  todos los jugadores llegan con IP pública.
* Si Redis falla, el registro sigue abierto.

Ajustes en el entorno de `dash`: `LAB_SIGNUP_MAX_PER_IP` (0 lo apaga),
`LAB_SIGNUP_IP_WINDOW_HOURS`, `LAB_SIGNUP_IP_SECRET` (por defecto `POSTGRES_PASSWORD`).
Ojo: en datos móviles muchas personas comparten IP (CGNAT), así que alguien puede toparse
con el límite sin haber creado nada.
