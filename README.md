# Telegram Picks Filter & AI Agent

Sistema asíncrono en Python para filtrar canales deportivos de Telegram en **modo solo lectura**, clasificar publicaciones (texto e imágenes) con **Gemini 2.5 Flash** mediante *Structured Outputs*, persistir historial y feedback en **SQLite (modo WAL)** y recibir alertas limpias junto con un **Agente IA conversacional** en un bot privado de **aiogram v3**.

---

## Arquitectura y flujo

```mermaid
flowchart LR
    TG[Canales / Grupos Telegram] --> T[Telethon\nSolo lectura]
    T --> B[MessageBatcher\nAgrupación por ventana]
    B --> P[Prefilter\nDescarte barato]
    P --> G[Gemini 2.5 Flash\nMultimodal + Few-shot]
    G --> DB[(SQLite WAL\npicks.db)]
    G -->|PICK_ACTIVO nuevo| N[Bot aiogram v3\nNotificaciones + Botones]
    U[Dueño\nOWNER_TELEGRAM_ID] <--> N
    U <--> A[Agente IA\nFunction Calling]
    A <--> DB
```

1. **Ingesta pasiva (`ReadOnlyTelegramListener`)**: escucha únicamente los `telegram_chat_id` habilitados en `config/channels.json` mediante MTProto (Telethon). Nunca envía mensajes desde tu cuenta personal.
2. **Agrupación (`MessageBatcher`)**: junta álbumes de fotos y ráfagas consecutivas de mensajes dentro de `BATCH_WINDOW_SECONDS` en un solo `IncomingBundle`.
3. **Prefiltro (`prefilter_bundle`)**: descarta contenido sin valor evidente antes de gastar tokens en Gemini.
4. **Clasificación multimodal (`PickClassifier`)**: analiza texto e imágenes con `gemini-2.5-flash`, usando los últimos ejemplos de feedback (`UTIL` / `SPAM`) como calibración *few-shot*, y devuelve una de tres categorías:
   - `PICK_ACTIVO`: pronóstico ejecutable con selecciones, cuota, stake y resumen.
   - `RESULTADO_SEGUIMIENTO`: capturas de aciertos, resúmenes o actualizaciones posteriores (se guarda para métricas, **no** dispara alerta).
   - `SPAM_PROMO`: publicidad, promos o relleno (se guarda para `/spam_stats`, **no** dispara alerta).
5. **Persistencia (`PicksRepository`)**: almacena mensajes brutos, tickets, selecciones y feedback en SQLite asíncrono con modo WAL y protección frente a duplicados.
6. **Limpieza garantizada**: el pipeline ejecuta `cleanup_bundle_media()` dentro de un bloque `finally` para eliminar siempre las imágenes temporales, incluso si el prefiltro descarta el bundle o falla la clasificación.
7. **Bot privado y Agente IA (`aiogram` v3 + `PicksAgent`)**: notifica solo picks activos nuevos al `OWNER_TELEGRAM_ID`, permite marcar estado/feedback mediante botones inline y responde preguntas en lenguaje natural usando herramientas tipadas (*Function Calling*).

---

## Requisitos

- **Python 3.11+** (Linux x86_64 o ARM64; apto para VPS económicos y servidores ARM como Oracle Cloud Ampere o Graviton).
- Credenciales de **Telegram MTProto** (`TG_API_ID` y `TG_API_HASH`) obtenidas en [my.telegram.org](https://my.telegram.org) (*API development tools*).
- Token de un bot privado creado con **@BotFather** (`TG_BOT_TOKEN`).
- Tu ID numérico de Telegram (`OWNER_TELEGRAM_ID`), consultable con `@userinfobot`.
- Clave API de **Google Gemini** (`GEMINI_API_KEY`) desde [Google AI Studio](https://aistudio.google.com/apikey).

---

## Instalación paso a paso

```bash
git clone https://github.com/smlromero/FSpam-V1.git
cd FSpam-V1

python3 -m venv .venv
source .venv/bin/activate

pip install --upgrade pip
pip install -r requirements.txt
```

> Si deseas instalar también utilidades de desarrollo (`ruff`) o el paquete en modo editable:
> ```bash
> pip install -e ".[dev]"
> ```

---

## Configuración de `.env`

Copia la plantilla y edita tus credenciales reales:

```bash
cp .env.example .env
chmod 600 .env
```

| Variable | Valor por defecto | Descripción |
| --- | --- | --- |
| `TG_API_ID` | *(obligatoria)* | ID numérico de tu app MTProto en `my.telegram.org`. |
| `TG_API_HASH` | *(obligatoria)* | Hash de tu app MTProto en `my.telegram.org`. |
| `TG_SESSION_NAME` | `sessions/reader_account` | Ruta base del archivo `.session` de Telethon (sin extensión). |
| `TG_BOT_TOKEN` | *(obligatoria)* | Token HTTP del bot privado generado con `@BotFather`. |
| `OWNER_TELEGRAM_ID` | *(obligatoria)* | Único ID numérico autorizado para usar el bot y recibir alertas. |
| `GEMINI_API_KEY` | *(obligatoria)* | Clave API de Google Gemini (`google-genai`). |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Modelo usado para clasificación multimodal y agente IA. |
| `TIMEZONE` | `America/Lima` | Zona horaria IANA para resolver fechas y detectar eventos vencidos. |
| `BATCH_WINDOW_SECONDS` | `8` | Segundos de espera para agrupar álbumes y mensajes seguidos. |
| `DB_PATH` | `data/picks.db` | Ruta del archivo SQLite (se crea automáticamente con WAL). |
| `CHANNELS_CONFIG_PATH` | `config/channels.json` | Lista de canales/grupos monitoreados. |
| `TMP_MEDIA_DIR` | `data/tmp_media` | Carpeta temporal de imágenes descargadas (se limpia tras procesar). |
| `LOG_LEVEL` | `INFO` | Nivel de registro (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |

---

## Asistente interactivo de conexión (`scripts/connect_telegram.py`)

Una vez completados `TG_API_ID` y `TG_API_HASH` en `.env`, vincula tu cuenta de lectura y elige tus canales en aproximadamente un minuto:

```bash
python -m scripts.connect_telegram
```

El asistente:
1. Comprueba que `.env` exista y que `TG_API_ID` / `TG_API_HASH` no sean valores de ejemplo.
2. Inicia sesión en Telethon (teléfono, código y contraseña 2FA oculta si tu cuenta la usa).
3. Lista tus canales, supergrupos y grupos con su `chat_id`.
4. Te permite elegir por índices (`1,3,5`), rangos (`2-4`), `todos` o `ninguno`.
5. Guarda la selección en `config/channels.json` y se desconecta limpiamente.

---

## Verificación (`scripts/healthcheck.py`)

Antes de iniciar el servicio, ejecuta el diagnóstico no destructivo (no envía mensajes ni inicia polling):

```bash
python -m scripts.healthcheck
```

Comprueba seis puntos y muestra `[OK]`, `[WARN]` o `[FAIL]` sin exponer secretos:
1. Variables y validación de `.env` (`Settings`).
2. Presencia y conteo de canales habilitados en `config/channels.json`.
3. Inicialización de SQLite y salud en modo WAL.
4. Existencia y autorización de la sesión Telethon.
5. Validez de `TG_BOT_TOKEN` (`get_me`).
6. Conectividad con la API de Gemini y disponibilidad del modelo configurado.

Devuelve código de salida `0` si no hay ningún `[FAIL]`, o `1` en caso contrario.

---

## Ejecución local

```bash
source .venv/bin/activate
python -m src.main
```

Detén el proceso con `Ctrl+C` (`SIGINT`) o `SIGTERM`; el apagado ordenado detiene el listener, vacía la ventana del batcher, drena brevemente la cola pendiente, detiene el polling del bot y cierra la sesión HTTP y SQLite.

---

## Despliegue 24/7 con `systemd`

La plantilla [deploy/telegram-picks.service](deploy/telegram-picks.service) funciona tanto en Linux **x86_64** como en **ARM64** e incluye directivas de endurecimiento (`NoNewPrivileges`, `PrivateTmp`, `ProtectSystem=strict`, `ProtectHome=true`, `ReadWritePaths`).

1. Crea el usuario dedicado y prepara el directorio `/opt/telegram-picks`:

   ```bash
   sudo useradd --system --home-dir /opt/telegram-picks --shell /usr/sbin/nologin telegram-picks
   sudo mkdir -p /opt/telegram-picks
   sudo chown -R telegram-picks:telegram-picks /opt/telegram-picks
   ```

2. Copia el proyecto, crea `.venv`, instala dependencias, configura `.env`, genera `sessions/reader_account.session` y `config/channels.json` (con `scripts/connect_telegram.py`), y protege los permisos:

   ```bash
   sudo chmod 600 /opt/telegram-picks/.env
   sudo chmod 700 /opt/telegram-picks/sessions
   ```

3. Instala y activa el servicio:

   ```bash
   sudo cp deploy/telegram-picks.service /etc/systemd/system/telegram-picks.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now telegram-picks
   ```

4. Supervisa estado y registros:

   ```bash
   sudo systemctl status telegram-picks
   sudo journalctl -u telegram-picks -f
   ```

> Si instalas el proyecto dentro de `/home/<usuario>/...`, actualiza `User`, `Group`, `WorkingDirectory`, `EnvironmentFile`, `ExecStart` y `ReadWritePaths`, y cambia `ProtectHome=true` a `ProtectHome=read-only` (o elimínalo).

---

## Comandos del bot, botones y Agente IA

Solo `OWNER_TELEGRAM_ID` recibe respuestas del bot.

### Comandos disponibles
- `/start`: muestra el estado del bot y un resumen rápido de comandos.
- `/hoy`: lista los picks activos registrados para el día actual.
- `/coincidencias`: detecta partidos en los que coinciden múltiples canales.
- `/canales`: muestra los canales monitoreados y su estado habilitado/deshabilitado.
- `/spam_stats`: presenta métricas de señal frente a spam/promo por canal.

### Botones inline en cada alerta de pick
- **Estado del ticket**: `💰 Marcar Apostado` para actualizar el estado a `APOSTADO`.
- **Feedback del clasificador**: `✅ Útil` o `🗑️ Spam` para etiquetar el mensaje y recalibrar las siguientes clasificaciones de Gemini (*few-shot*).

### Chat libre con el Agente IA
Puedes escribir preguntas directamente al bot en lenguaje natural (por ejemplo: *"¿Qué picks de fútbol tengo pendientes hoy?"*, *"¿En qué partidos coinciden dos o más canales?"* o *"¿Qué canal manda más spam?"*). El agente consulta los datos a través de funciones seguras de `PicksRepository` mediante *Function Calling*.

---

## Pruebas automatizadas

```bash
pytest -v
```

---

## Notas de seguridad

- **Modo pasivo solo lectura**: Telethon solo escucha eventos entrantes en canales configurados; nunca publica ni responde mensajes con tu cuenta personal.
- **Control de acceso estricto**: el bot y el agente IA ignoran cualquier interacción que no provenga de `OWNER_TELEGRAM_ID`.
- **Sin SQL arbitrario**: el Agente IA únicamente invoca herramientas predefinidas y parametrizadas sobre SQLite; jamás ejecuta SQL generado libremente por el modelo.
- **Secretos y sesiones excluidos de Git**: `.gitignore` excluye `.env`, `.env.*`, `sessions/*`, `data/*`, `config/channels.json`, `*.db*` y `*.session*`. Nunca compartas ni subas esos archivos.
- **Aislamiento en producción**: la unidad `systemd` limita la escritura a `data/`, `sessions/` y `config/` y deshabilita la escalada de privilegios.
