# `/party` en producción (aipenguins.xyz)

Cómo encender la escena de la disco en el Pi. En desarrollo se usa
`scripts/glaciar-dev.py` (ver `docs/dev-mode.md`); aquí todo pasa por el Secret de bots,
la base de datos del Pi y `scripts/deploy.py`.

## Qué hace falta

| Pieza | Dónde | Por defecto |
|---|---|---|
| Código de `/party` (mundo y bots) | imágenes `runtime` y `bots` | entra con el merge a `main` (CD) |
| Cinco cuentas `fiesta*` con vestido de fiesta y peluca | base de datos del Pi | no existen |
| Las cinco invitadas en el Secret `bot-credentials` | Kubernetes | no están |
| `LAB_PARTY_ENABLED`, volumen compartido `lab-party` y lista de jugadores | `infra/cluster/party.tf` | apagado |

`/party` solo responde a los IDs de `CP_PARTY_PLAYERS`. Terraform rechaza encenderla sin al
menos uno: en producción nunca queda abierta a cualquiera.

## Pasos (los ejecuta Alexis en el Mac, en la LAN del Pi)

1. **Merge del PR a `main`.** El CD despliega las imágenes nuevas con la fiesta apagada
   (plan `images-only`). Esperar a que el job `deploy` termine en verde.

2. **Abrir el túnel y revisar (solo lectura):**

   ```bash
   python3 scripts/tunnel.py start
   python3 scripts/provision-party-guests.py --private-dir ~/theCode/clubpenguin-lab/.local/bots
   ```

   Debe decir cuántas de las cinco cuentas existen y cuántas invitadas hay ya en el Secret.

3. **Crear y vestir a las invitadas (escribe en la base de prod y en el Secret):**

   ```bash
   python3 scripts/provision-party-guests.py --execute --private-dir ~/theCode/clubpenguin-lab/.local/bots
   ```

   Guarda las contraseñas en `.local/bots/party-credentials.json` (0600) antes de registrar,
   aplica `scripts/party-guests.sql`, prueba el login de cada una, respalda el Secret en
   `.local/bots/bot-credentials.before-party-<fecha>.json` y añade las cinco. Los bots que
   están corriendo no cambian hasta que su pod se reinicia (lo hace el paso 5).

4. **Encender el flag** en `~/.config/clubpenguin-lab/deploy.env` (lo leen el operador y el CD):

   ```text
   CP_PARTY_ENABLED=true
   CP_PARTY_PLAYERS=124,125,155
   ```

   124, 125 y 155 son los pingüinos de Alexis (155 es «Alexis, the dev», el de los videos); separa varios
   con comas.

5. **Plan y apply del operador** con el manifiesto que ya está desplegado:

   ```bash
   MANIFEST="$(ls -t ~/.clubpenguin-lab/backups/releases/*.json | head -1)"
   python3 scripts/deploy.py preflight
   python3 scripts/deploy.py plan --manifest "$MANIFEST"
   ```

   El plan esperado tiene tres cambios: `+ kubernetes_persistent_volume_claim_v1.party_bus[0]`,
   `~ kubernetes_deployment_v1.runtime["glaciar"]` (env y volumen) y
   `~ kubernetes_deployment_v1.bots[0]` (env y volumen). Pide respaldo porque toca el mundo;
   `apply` lo toma solo. Si aparece cualquier otra cosa, no aplicar.

   ```bash
   python3 scripts/deploy.py apply --expect-sha256 <sha del plan>
   python3 scripts/deploy.py verify --manifest "$MANIFEST"
   python3 scripts/deploy.py cleanup
   ```

   El mundo y los bots se reinician (unos segundos sin servidor).

6. **Probar:** entrar con uno de esos pingüinos a la disco y escribir `/party`. Si las invitadas no
   llegan, el propio juego avisa (bots que no responden o invitadas que faltan).

Los siguientes despliegues del CD conservan la fiesta porque leen el mismo `deploy.env`.

## Apagarla

`CP_PARTY_ENABLED=false` y otro plan/apply del operador. El plan borra el PVC `lab-party`
(solo guarda la escena actual), y el gate pide `--allow-destructive` con esa dirección exacta.
Las cuentas y el Secret pueden quedarse: sin el flag nadie las llama a la disco.
