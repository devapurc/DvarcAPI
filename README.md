# Dvarc API

API para distribuir **versiones pre-hechas** del Dvarc Launcher y para guardar
las **skins y capas** de cada jugador. Cada versión puede decidir qué categorías
puede ampliar el usuario (mods, resource packs y shader packs); por defecto todas
quedan bloqueadas. El launcher pide un token al instalarse, lo guarda y lo envía
en cada petición. Las versiones se administran únicamente desde el sistema de
archivos del host; las skins y capas se suben por HTTP con el token.

## Requisitos

- Python 3.13+
- Windows/Linux

## Instalación y arranque

```powershell
cd D:\programacion\python\dvarcapi
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8765
```

O simplemente:

```powershell
.\run.ps1
```

- Documentación interactiva: `http://127.0.0.1:8765/docs`
- Salud: `GET /api/v1/health`

## Agregar una versión

Crear una carpeta dentro de `versions/` con el nombre de la versión (slug:
letras, números, `.`, `_`, `-`):

```
versions/
└─ survival-1/
   ├─ version.json
   ├─ icon.png                (opcional)
   ├─ mods/
   │  ├─ sodium.jar
   │  └─ iris.jar
   ├─ resourcepacks/
   │  └─ faithful.zip
   └─ shaderpacks/
      └─ bsl.zip
```

`versions/survival-1/version.json`:

```json
{
  "name": "Dvarc Survival",
  "description": "Pack oficial de supervivencia",
  "minecraft": "1.21.1",
  "loader": { "type": "fabric", "version": "0.16.9" },
  "java": 21,
  "memory": "4G",
  "icon": "icon.png",
  "allowedUsers": [],
  "editable": {
    "mods": true,
    "resourcepacks": false,
    "shaderpacks": false
  }
}
```

- `loader.type`: `fabric`, `quilt`, `forge`, `neoforge` o `vanilla`.
- `loader.version`: obligatorio salvo `vanilla`.
- `allowedUsers`: vacío = todos. Con nombres = solo los tokens vinculados a
  esos usuarios pueden listar y descargar la versión.
- `editable`: categorías que el usuario puede ampliar desde el launcher. Cada
  clave (`mods`, `resourcepacks`, `shaderpacks`) es un booleano y vale `false`
  si se omite. Las categorías bloqueadas se muestran como solo lectura; los
  archivos que incluye la versión siempre se verifican y reparan antes de
  iniciar el juego.
- No hace falta reiniciar: la API detecta los cambios por fecha de modificación
  y calcula el manifiesto (tamaño + SHA-256) automáticamente.

Los archivos permitidos son `.jar` en `mods/`, `.zip` en `resourcepacks/` y
`shaderpacks/`, más el icono.

## Eventos

Los eventos se guardan en `data/events.json` y solo se entregan a los usuarios
vinculados al token que los puede ver. La API sigue siendo de solo lectura: los
eventos se administran con `tools/admin.py` o editando el archivo.

```json
{
  "version": 1,
  "events": [
    {
      "id": "apertura-temporada-2",
      "name": "Apertura de temporada",
      "description": "Opcional",
      "startsAt": "2026-12-01T20:00:00-03:00",
      "discordUrl": "https://discord.gg/xxxx",
      "users": ["Steve", "Alex"]
    }
  ]
}
```

- `startsAt`: ISO 8601 **con offset obligatorio** (`Z` o `-03:00`). El sitio lo
  muestra en la zona horaria del navegador.
- `users`: usuarios que pueden ver el evento (sin distinguir mayúsculas). Lista
  vacía = visible para todos los tokens válidos.
- `discordUrl`: obligatorio, `https` y dominio `discord.gg`/`discord.com`.
- `id`: minúsculas, números y guiones. Se genera solo si se omite.
- No hace falta reiniciar: la API recarga el archivo cuando cambia. Las entradas
  inválidas se ignoran con un aviso en el log.

## Endpoints

| Endpoint | Método | Token | Descripción |
|---|---|---|---|
| `/api/v1/health` | GET | No | Estado y cantidad de versiones |
| `/api/v1/token` | GET | No | Emite un token nuevo |
| `/api/v1/token/bind?username=Steve` | GET | Sí | Vincula el token a una cuenta |
| `/api/v1/me` | GET | Sí | Cuentas vinculadas al token |
| `/api/v1/events` | GET | Sí | Eventos visibles para las cuentas del token |
| `/api/v1/events/{id}` | GET | Sí | Detalle de un evento visible |
| `/api/v1/versions` | GET | Sí | Versiones disponibles para el token |
| `/api/v1/versions/{id}` | GET | Sí | Detalle + manifiesto con SHA-256 |
| `/api/v1/versions/{id}/files/{ruta}` | GET | Sí | Descarga un archivo (soporta `Range`) |
| `/api/v1/appearance` | GET | Sí | Biblioteca de skins/capas y selección de una cuenta |
| `/api/v1/appearance/skins` | POST | Sí | Sube una skin (`multipart`: `file`, `name`, `model`) |
| `/api/v1/appearance/capes` | POST | Sí | Sube una capa (`multipart`: `file`, `name`) |
| `/api/v1/appearance/selection` | PUT | Sí | Selecciona skin/capa por SHA-256 para una cuenta |
| `/api/v1/appearance/assets/{id}.png` | GET | No | Descarga el PNG de una skin o capa |
| `/api/v1/players/{username}/appearance` | GET | No | Skin y capa públicas del jugador |

El token se envía en la cabecera `X-Dvarc-Token` o como
`Authorization: Bearer <token>`.

## Skins y capas

Cada token tiene su propia biblioteca de skins y capas. Las imágenes se validan
como PNG (cabecera IHDR); las skins deben medir `64x32` o `64x64` y las capas
`64x32` o `22x17`. El SHA-256 evita duplicados y la selección referencia las
imágenes por ese hash, no por su ID.

- `POST /api/v1/appearance/skins` acepta `model=CLASSIC` o `model=SLIM`.
- `PUT /api/v1/appearance/selection` vincula automáticamente el nombre de
  usuario al token la primera vez. Si otra cuenta ya lo tiene, responde `409`.
  Los campos omitidos conservan la selección anterior; enviar `null` la borra.
- La biblioteca local se guarda en `data/appearance.json` y los PNG en
  `data/appearance/{skin|capa}/`. En Cloudflare se usa D1 + R2.

### Ejemplo con curl

```bash
TOKEN=$(curl -s http://127.0.0.1:8765/api/v1/token | jq -r .token)

curl -s -H "X-Dvarc-Token: $TOKEN" http://127.0.0.1:8765/api/v1/versions

curl -s -H "X-Dvarc-Token: $TOKEN" \
  "http://127.0.0.1:8765/api/v1/token/bind?username=Steve"

curl -s -H "X-Dvarc-Token: $TOKEN" \
  http://127.0.0.1:8765/api/v1/versions/survival-1/files/mods/sodium.jar \
  -o sodium.jar
```

## CORS

El sitio público (`https://dvarc.apurc.site`) consume la API desde otro origen.
Por defecto se permiten `https://dvarc.apurc.site`,
`http://127.0.0.1:5500` y `http://localhost:5500`. Se puede cambiar con
`DVARC_CORS_ORIGINS` (lista separada por comas).

## Reglas del token

- En disco solo se guarda el **SHA-256** del token (`data/tokens.json`).
- Un token puede tener varias cuentas vinculadas.
- Un nombre de usuario pertenece a **un solo token**. Gana el primero que se
  vinculó: si otro token intenta usar el mismo nombre, se responde `409` y el
  token nuevo se descarta cuando no tiene otras cuentas.
- Al agregar una cuenta en el launcher se llama a `/token/bind` automáticamente.
- `allowedUsers` permite restringir versiones por usuario en el futuro (ya
  implementado): el filtrado usa las cuentas vinculadas al token.

## Administración local

```powershell
.\.venv\Scripts\python.exe tools\admin.py validate
.\.venv\Scripts\python.exe tools\admin.py list-tokens
.\.venv\Scripts\python.exe tools\admin.py list-bindings
.\.venv\Scripts\python.exe tools\admin.py revoke-token <prefijo-del-hash>

# Eventos
.\.venv\Scripts\python.exe tools\admin.py events list
.\.venv\Scripts\python.exe tools\admin.py events validate
.\.venv\Scripts\python.exe tools\admin.py events add --name "Apertura" ^
    --start "2026-12-01T20:00:00-03:00" --discord https://discord.gg/xxxx ^
    --user Steve --user Alex --description "Primer evento"
.\.venv\Scripts\python.exe tools\admin.py events users apertura-a1b2 --user Steve
.\.venv\Scripts\python.exe tools\admin.py events remove apertura-a1b2
```

`events users` sin `--user` deja el evento visible para todos. `events validate`
reporta errores de formato, fechas sin offset, links que no son de Discord y
usuarios inválidos.

`validate` informa errores de `version.json`, loaders desconocidos y archivos.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Cubren: emisión de tokens, autenticación, vinculación idempotente, conflicto de
usuario (primer token gana), `allowedUsers`, manifiestos con SHA-256, descargas
con `Range`, rechazo de path traversal, eventos por usuario, recarga del archivo
de eventos, CORS y validación de eventos.

## Configuración

Copiar `.env.example` a `.env` o definir variables de entorno:

| Variable | Default | Descripción |
|---|---|---|
| `DVARC_HOST` | `127.0.0.1` | Interfaz de escucha |
| `DVARC_PORT` | `8765` | Puerto |
| `DVARC_VERSIONS_DIR` | `versions` | Carpeta de versiones |
| `DVARC_DATA_DIR` | `data` | Carpeta de tokens |
| `DVARC_TOKEN_RATE_LIMIT` | `10` | Tokens por ventana y por IP (0 = sin límite) |
| `DVARC_TOKEN_RATE_WINDOW` | `60` | Ventana en segundos |
| `DVARC_PUBLIC_BASE_URL` | vacío | URL pública para manifiestos absolutos |
| `DVARC_CORS_ORIGINS` | `https://dvarc.apurc.site,http://127.0.0.1:5500,http://localhost:5500` | Orígenes permitidos por CORS |

Las rutas relativas se resuelven contra la carpeta del proyecto, no contra el
directorio de trabajo.

## Cloudflare Workers + D1 + R2

La migración mantiene los endpoints y el formato de respuestas, pero cambia el
almacenamiento de producción:

- D1 (`DB`) guarda tokens, vinculaciones, eventos y el rate limit distribuido.
- R2 (`VERSIONS_BUCKET`) guarda los manifiestos y archivos de cada versión.
- El bucket R2 no es público: las descargas siguen pasando por la API y exigen
  `X-Dvarc-Token` o `Authorization: Bearer`.

La configuración ya está en `wrangler.jsonc` con los recursos existentes:
`dvarc-db` (`878ed6a2-9591-45d8-952b-832c77dcaa04`) y `dvarc-versions`.

### Preparar el entorno

Se necesita Node.js, `npx`, `uv` y una cuenta autenticada con Wrangler:

```powershell
npx wrangler login
uv sync
```

Aplicar la migración de D1:

```powershell
npx wrangler d1 migrations apply dvarc-db --remote
```

El Worker también crea las tablas que falten en el primer acceso a D1
(`CREATE TABLE IF NOT EXISTS`). Gracias a eso, un despliegue nuevo no devuelve
500 si la migración remota todavía no se aplicó; aun así, aplicar la migración
es la vía recomendada para mantener el esquema versionado.

Generar el SQL desde los datos locales y aplicarlo. El archivo generado no se
versiona y los JSON originales no se modifican:

Antes de generar el SQL, revisa `data/tokens.json` en el entorno local. Ese
archivo contiene hashes de autenticación y está ignorado por Git; no debe
publicarse ni copiarse a un repositorio.

```powershell
uv run python tools/generate_d1_import.py
npx wrangler d1 execute dvarc-db --remote --file=d1-import.sql
```

Subir las versiones primero en modo de planificación:

```powershell
uv run python tools/upload_versions.py
```

Si la lista es correcta, ejecutar la subida explícitamente:

```powershell
uv run python tools/upload_versions.py --apply
```

Para administrar eventos existentes en D1 sin crear endpoints públicos de
escritura:

```powershell
uv run python tools/admin_d1.py --database dvarc-db list
uv run python tools/admin_d1.py --database dvarc-db add apertura --name "Apertura" `
  --start "2026-12-01T20:00:00-03:00" --discord https://discord.gg/dvarc
uv run python tools/admin_d1.py --database dvarc-db edit apertura --name "Apertura 2" `
  --start "2026-12-02T20:00:00-03:00" --discord https://discord.gg/dvarc
uv run python tools/admin_d1.py --database dvarc-db edit-users apertura --user Steve
uv run python tools/admin_d1.py --database dvarc-db remove apertura
uv run python tools/admin_d1.py --database dvarc-db delete-token <SHA256>
```

`delete-token` es una operación administrativa local que ejecuta una eliminación
explícita en D1; no existe un endpoint público equivalente.

`wrangler r2 object put` tiene un límite de tamaño para subidas grandes. Para
archivos que superen el límite publicado de Wrangler (315 MB en el flujo usado
por este proyecto), usa el endpoint S3-compatible de R2 con credenciales
guardadas fuera del repositorio:

```powershell
aws s3api put-object `
  --endpoint-url "https://<ACCOUNT_ID>.r2.cloudflarestorage.com" `
  --bucket dvarc-versions `
  --key "versions/<version>/<path>" `
  --body "<archivo>" `
  --metadata sha256=<SHA256>
```

El metadata `sha256` es obligatorio: el Worker no publica archivos R2 que no
tengan un SHA-256 válido de 64 caracteres hexadecimales.

### Ejecutar y desplegar

El Worker usa la integración ASGI oficial de Python Workers; no se ejecuta
Uvicorn dentro de Cloudflare:

```powershell
uv run pywrangler dev
uv run pywrangler deploy
```

También se puede usar Wrangler para observar el despliegue:

```powershell
npx wrangler tail dvarc-api
```

Para desarrollo local, D1 y R2 usan las simulaciones de Wrangler. Para probar
contra los recursos reales, conservar las opciones `--remote` en las
migraciones y usar el despliegue publicado.

## Nota de seguridad

`GET /api/v1/token` es público: cualquiera puede obtener un token, así que el
token identifica instalaciones y cuentas, pero no es por sí solo un control de
acceso. Para restringir contenido, usar `allowedUsers` en `version.json` y
vincular las cuentas autorizadas.
