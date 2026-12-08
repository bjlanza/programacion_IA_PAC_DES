# ILERNA Smart-Industry — Programación IA PAC DES

Sistema de telemetría IoT con procesamiento en tiempo real para monitorización de temperatura de máquinas industriales.

## Arquitectura del pipeline

```
[sensor_simulator.py]
        │  MQTT (sensors/telemetry)  QoS 1
        ▼
[Mosquitto]  :11883
        │
        ▼
[mqtt_to_redpanda_bridge.py]              ← Hito 1
  · Valida schema (device_id, temperature, unit, ts)
  · Valida unit ∈ {C, F, K}
  · Enriquece con _mqtt_topic, _ingested_at
  · Publica con enable.idempotence=True, key=device_id
        │  Kafka  sensors_raw
        ▼
[Redpanda]  :19092
        │
        ├──▶ [flink_hash_verifier_job.py]      ← Seguridad
        │      · DataStream API + KeyedProcessFunction
        │      · Verifica SHA256 hash-chain por device_id
        │      · OK  → sensors_verified
        │      · KO  → sensors_invalid (DLQ)
        │      ⚠️  Debe estar RUNNING antes de que arranque el simulador
        │
        └──▶ [flink_normalization_job.py]      ← Hito 2
               · Table API + UDF ScalarFunction to_celsius
               · F→C: (F-32)×5/9  |  K→C: K-273.15
               · StatementSet: válidos → sensors_clean, inválidos → sensors_invalid
                       │  Kafka  sensors_clean
                       │  {device_id, temperature_c, unit_original, ts, _ingested_at}
                       ▼
              [flink_analytics_job.py]         ← Hito 3
               · Table API + Tumble Window 1 min / device_id
               · Watermark 10s (tolera mensajes desordenados)
               · Calcula: avg_temp_c, max_temp_c, count, alert (avg>80°C)
               · Escribe en InfluxDB vía Line Protocol (urllib, no SDK)
                       │
                       ├──▶ [InfluxDB]  :18086  bucket=sensores (retención INFLUX_RETENTION, 7d por defecto)
                       │     measurement: machine_stats
                       │     tags: device_id
                       │     fields: avg_temp_c, max_temp_c, count, alert
                       │         │
                       │         ├──▶ [FastAPI]    :8000        ← Hito 4
                       │         │     GET  /machines/status
                       │         │     GET  /machines/{id}
                       │         │     GET  /alerts            (historial en InfluxDB)
                       │         │     POST /alerts/grafana    (webhook de Grafana)
                       │         │     GET  /alerts/notifications
                       │         │     POST /model/train
                       │         │     GET  /machines/{id}/predict
                       │         │     GET  /stats
                       │         │
                       │         └──▶ [Streamlit]  :8501        ← Hito 4
                       │               Tiempo Real · Historial
                       │               Alertas · Lambda Query
                       │               IA Anomalías (IsolationForest)
                       │               Pipeline Health (servicios, jobs, lag y notificaciones de Grafana)
                       │
                       └──▶ [kafka_to_rustfs.py]   ← Cold path (Python, no Flink)
                              · Consume sensors_clean (confluent_kafka)
                              · Ventana 60s → NDJSON particionado Hive
                              · s3://datalake/clean/year=.../month=.../day=.../hour=.../
                              · Arranca automáticamente con init_pipeline.sh
                              · DuckDB lee con read_json + hive_partitioning=true
                                      │
                                      ▼
                              [S3: RustFS]  :19000/:19001  bucket=datalake
                                      │   alias `compact` (capa batch)
                                      ▼
                              s3://datalake/parquet/year=.../month=.../day=.../  (Parquet)

[Grafana]  alertas (Unified Alerting, provisionadas en config/grafana/provisioning/alerting/)
        │  consultan InfluxDB cada minuto
        └──▶ webhook POST http://workspace:8000/alerts/grafana ──▶ [FastAPI] (últimas 200 en memoria)
                                                                      └──▶ UI: Pipeline Health → "Notificaciones de Grafana"
```

### Arquitectura Lambda y retención

- **Hot path (InfluxDB)**: medias de 1 minuto para consultas y alertas en segundos. El bucket conserva solo los
  **últimos 7 días** (`INFLUX_RETENTION=7d`, configurable): InfluxDB borra solo lo más antiguo.
- **Cold path (RustFS)**: el histórico largo vive en el data lake, primero como NDJSON (`clean/`) y, tras `compact`, como
  Parquet (`parquet/`). La retención corta de InfluxDB es por tanto segura: nada se pierde, solo cambia dónde se consulta
  (la pestaña Lambda Query une ambos caminos).
- `INFLUX_RETENTION` se aplica al crear InfluxDB y también a un bucket ya existente cada vez que ejecutas `pipeline-init` o
  `pipeline-resume`. Para comprobarlo: `dc exec influxdb influx bucket list --org ilerna --token supersecrettoken` debe mostrar `168h0m0s` (7 días) en el bucket `sensores`.
- El NDJSON crece sin límite; `compact --prune-older-than N` lo recorta de forma opcional: tras una compactación correcta
  borra solo los NDJSON de `clean/` con más de N días **cuyo día ya tiene Parquet** (nunca un día sin compactar) y con
  `--dry-run` solo muestra qué borraría. Está desactivado por defecto. En el dashboard, la pestaña **Lambda Query** tiene el
  botón **Compactar a Parquet ahora** (día opcional y simulación), equivalente a `compact [--day] [--dry-run]`; si al elegir
  el formato Parquet aparece "No hay Parquet en RustFS todavía", compacta con `compact` o con ese botón y repite la consulta.

### Pipeline Health (dashboard)

La pestaña **Pipeline Health** muestra 7 tarjetas de servicio (FastAPI, InfluxDB, Flink, RustFS, Prometheus, Grafana y
Redpanda), los jobs de Flink con su estado, los mensajes por topic y el **lag por consumer group**, los recursos de Flink y la
tabla "Notificaciones de Grafana". Los jobs **FAILED** indican un fallo real; **CANCELED** es normal tras `flink-restart` o
`pipeline-reset` (los jobs antiguos quedan cancelados y se lanzan otros nuevos).

### Alertas de Grafana: detección → notificación → visualización

1. **Detección.** Dos vías: el job de Flink marca `alert` cuando `avg_temp_c > 80` en cada ventana de 1 minuto (es lo que
   lee `GET /alerts` desde InfluxDB) y las reglas de **Grafana Unified Alerting**, provisionadas en
   `config/grafana/provisioning/alerting/` (carpeta **ILERNA Smart-Industry**, evaluación cada minuto):
   - **Máquina sobrecalentada**: `avg_temp_c` máximo de los últimos 5 min por máquina por encima de 80 °C durante 1 min (`for: 1m`).
   - **Sin datos de telemetría**: ninguna ventana en `machine_stats` en los últimos 5 min durante 2 min (`for: 2m`).
2. **Notificación.** El punto de contacto de Grafana es un webhook hacia `http://workspace:8000/alerts/grafana`.
   Grafana envía un aviso `firing` cuando la regla salta y otro `resolved` cuando se recupera.
3. **Visualización.** La API guarda las últimas 200 notificaciones **en memoria** (se pierden al reiniciar la API) y las
   sirve en `GET /alerts/notifications` (`?status=firing|resolved`, `?limit=1-200`). La pestaña **Pipeline Health** del
   dashboard las muestra en la tabla "Notificaciones de Grafana" (más recientes primero).

Las notificaciones solo llegan si la API está arrancada (alias `api`). `GET /alerts` no cambia: sigue devolviendo el historial de ventanas en alerta guardado en InfluxDB. Cada notificación
recibida incrementa la métrica Prometheus `api_grafana_alerts_received_total{status}`.

Autenticación opcional del webhook: si defines `ALERT_WEBHOOK_TOKEN` (desactivado por defecto), `POST /alerts/grafana` exige
`Authorization: Bearer <token>`. Hay que pasar la variable a los contenedores `grafana` y `workspace` y descomentar las dos
líneas `authorization_*` de `config/grafana/provisioning/alerting/contact-points.yml`.

## Servicios Docker

| Servicio         | Puerto externo | Descripción                    | Credenciales                |
|------------------|----------------|--------------------------------|-----------------------------|
| Mosquitto        | 11883          | Broker MQTT                    | anónimo                     |
| Grafana          | 13000          | Dashboards                     | sin login (acceso anónimo)  |
| Prometheus       | 19090          | Métricas de la infraestructura (retención 6 h) | —           |
| FastAPI          | 8000          | API REST sensores + modelo IA  | —                           |
| Redpanda Console | 18080          | UI de tópicos y mensajes       | —                           |
| Flink JobManager | 18081          | Cluster Flink (REST + UI)      | —                           |
| InfluxDB         | 18086          | Base de datos de series temp.  | admin / Ilerna_Programaci0n |
| Streamlit        | 8501          | Dashboard interactivo          | —                           |
| Documentación (MkDocs) | 8001    | Esta documentación en local (alias `docs`) | —              |
| JupyterLab       | 8888          | Notebooks de análisis          | —                           |
| RustFS (S3)      | 19000 / 19001  | S3 API / Consola web (host `rustfs`) | admin / Ilerna_Programaci0n |
| S3 Web (s3manager) | 19002        | Navegador del bucket, solo lectura (lo lanza `init_pipeline.sh`) | — |
| Redpanda         | 19092          | Kafka-compatible broker        | —                           |

> **Nota sobre el almacenamiento S3.** Antes se usaba MinIO, que dejó de publicar imágenes oficiales
> (repositorio archivado en abril de 2026). Ahora el cold path usa **RustFS** (`rustfs/rustfs:1.0.6`),
> compatible con la API S3. Nombres actuales: servicio/hostname Docker `rustfs` (`S3_ENDPOINT=rustfs:9000`),
> variables `S3_ENDPOINT`, `S3_ACCESS_KEY`, `S3_SECRET_KEY` y `S3_BUCKET`, cliente Python **boto3**
> (cualquier librería S3 sirve), script `kafka_to_rustfs.py`, log `/tmp/writer.log` y consumer
> group de Kafka `py-rustfs-writer`. Alias de desarrollo: `writer`, `s3-status`, `writer-log`, `compact` (capa batch: compacta el NDJSON a Parquet en `s3://datalake/parquet/`; `--prune-older-than DIAS` borra después los NDJSON antiguos ya compactados).
> Comprobar que responde: `python -c "import urllib.request;print(urllib.request.urlopen('http://rustfs:9000/health').status)"`.
> La imagen no incluye el cliente `mc`.
>
> **Consola web (:19001).** Exige login (`admin` / `Ilerna_Programaci0n`; no existe modo anónimo). En
> Codespaces el login puede fallar con `SignatureDoesNotMatch` por el proxy de puertos. Alternativas
> (las prepara `init_pipeline.sh`; si alguna falla solo avisa, no bloquea nada):
>
> | Herramienta | Cómo | Para qué |
> |---|---|---|
> | **Cliente web S3** (s3manager) | puerto **19002** en la pestaña Ports · `s3-web start\|stop\|status` | Navegar buckets y descargar archivos. **Solo lectura**. Firma desde el servidor, así que no le afecta el proxy |
> | **AWS CLI** (perfil `rustfs`) | `s3 ls s3://datalake/ --recursive --human-readable` · `s3 cp s3://datalake/<clave> -` | Terminal: listar, ver contenido, descargar |
> | **Script Python** | `python tests/list_datalake.py [--preview]` | Resumen de objetos, tamaños y particiones por hora |
>
> El AWS CLI se instala como binario en `~/.local` (no toca los paquetes Python del proyecto) mediante
> `.devcontainer/setup_s3_cli.sh`, y s3manager se lanza con `docker run` desde `.devcontainer/s3web.sh`
> (no está en el compose: si su imagen fallara, el Codespace seguiría arrancando).

## Estructura del proyecto

```
.
├── .devcontainer/
│   ├── docker-compose.yml          # Todos los servicios Docker
│   ├── Dockerfile                  # Imagen del workspace (Python, dependencias)
│   ├── Dockerfile.jobmanager       # Imagen Flink con JARs Kafka/InfluxDB y PyFlink
│   ├── devcontainer.json           # Configuración GitHub Codespaces
│   ├── .env.example                # Credenciales y configuración (fuente única); se copia a .env
│   ├── init_env.sh                 # initializeCommand: crea/completa .devcontainer/.env desde .env.example
│   ├── prometheus/prometheus.yml   # Configuración de scrape de Prometheus
│   ├── start.sh                    # postStartCommand: levanta Docker y espera healthy (y lanza `pipeline-resume` si procede)
│   ├── init_pipeline.sh            # MANUAL, 1ª vez: topics, bucket RustFS, jobs Flink, herramientas S3, aliases
│   ├── resume_pipeline.sh          # `pipeline-resume`: reanuda jobs (desde checkpoint) y procesos sin borrar datos
│   ├── estado_pipeline.sh          # `pipeline-status`: panel de estado del pipeline
│   ├── pipeline_lib.sh             # Funciones compartidas (jobs, checkpoints, procesos, .state/)
│   ├── setup_s3_cli.sh             # AWS CLI v2 + perfil "rustfs" + función `s3` (no bloqueante)
│   └── s3web.sh                    # Cliente web S3 s3manager en :19002 (docker run, no bloqueante)
│
├── src/
│   ├── 01_ingestion/
│   │   ├── sensor_simulator.py         # Simula 5 máquinas (C/F/K, AR(1), paradas, episodios, --seed, fault_rate, hash-chain)
│   │   └── mqtt_to_redpanda_bridge.py  # Hito 1: MQTT → Redpanda, validación + idempotencia
│   ├── processing/
│   │   ├── hash_chain.py               # Lógica SHA256 hash-chain compartida
│   │   ├── transformations.py          # UDF to_celsius (F/K → °C)
│   │   └── validators.py               # Validación de schema de mensajes
│   ├── 03_storage/
│   │   ├── kafka_to_rustfs.py           # Cold path: sensors_clean → RustFS NDJSON (60s ventana)
│   │   └── compact_to_parquet.py        # Capa batch: NDJSON → Parquet (alias `compact`)
│   ├── api/
│   │   ├── main.py                     # Hito 4: FastAPI REST (/machines, /alerts, /alerts/grafana, /stats)
│   │   └── anomaly_model.py            # IsolationForest por máquina + modelo global de respaldo: train + predict (.state/isolation_forest.pkl)
│   └── 05_ui/                          # Hito 4: Streamlit + DuckDB Lambda Query hot+cold
│       ├── app.py                      # Punto de entrada: página, sidebar y reparto de pestañas
│       ├── settings.py                 # Configuración (variables de entorno)
│       ├── datasources.py              # Acceso a datos: InfluxDB, RustFS/DuckDB, Flink, Kafka
│       └── views/                      # Una pestaña por módulo (cada una expone render())
│           ├── realtime.py  history.py  alerts.py  lambda_query.py  ai_anomalies.py
│           └── pipeline_health.py  hash_security.py  advanced_models.py  ayuda.py
│
├── jobs/
│   ├── flink_normalization_job.py      # Hito 2: Table API + UDF + StatementSet (2 sinks)
│   ├── flink_analytics_job.py          # Hito 3: Tumble Window 1min + alertas → InfluxDB
│   └── flink_hash_verifier_job.py      # Seguridad: DataStream API + hash-chain SHA256
│
├── notebooks/
│   ├── 01_exploracion_datos.ipynb      # Hot path, cold path, Lambda Query, IsolationForest
│   ├── 02_analisis_calidad.ipynb       # DLQ, hash-chain, completitud, distribución unidades
│   └── 03_bases_datos_calculos.ipynb   # Stats avanzadas: Z-score, tendencia, correlación
│
├── config/
│   ├── mosquitto.conf                  # Broker MQTT: puerto 1883, acceso anónimo
│   ├── requirements.txt                # GENERADO desde pyproject.toml/uv.lock (solo compatibilidad)
│   └── grafana/
│       └── provisioning/
│           ├── datasources/
│           │   └── datasources.yml     # InfluxDB (Flux) + Infinity (HTTP genérico)
│           ├── alerting/
│           │   ├── rules.yml           # Reglas: "Máquina sobrecalentada" y "Sin datos de telemetría"
│           │   ├── contact-points.yml  # Webhook → http://workspace:8000/alerts/grafana
│           │   └── policies.yml        # Política de notificación raíz
│           └── dashboards/
│               ├── provider.yml
│               ├── telemetria.json     # Dashboard Telemetría IoT (InfluxDB: temperatura, alertas, throughput)
│               ├── redpanda.json       # Dashboard Redpanda/Kafka (brokers, salud, mensajes por topic)
│               └── salud_pipeline.json # Dashboard "Salud del pipeline" (Prometheus)
│
├── tests/
│   ├── test_connectivity.sh            # Smoke test: ¿responden todos los servicios?
│   ├── test_flow.py                    # Test E2E: publica mensaje y verifica en cada capa
│   ├── test_processing.py              # Tests unitarios (pytest): transformations, validators, hash_chain
│   ├── test_api.py                     # Tests de la API: modelo por máquina, predict_batch, validación, publish
│   ├── test_ingestion.py               # Tests de bridge, writer y métricas (sin Docker)
│   ├── test_simulator_realism.py       # Tests del simulador realista (perfiles, AR(1), estados, --seed)
│   ├── test_compaction.py              # Tests de compact_to_parquet.py
│   ├── test_hash_chain_e2e.py          # Tests de la cadena de hashes de extremo a extremo
│   ├── test_databases.py               # Verifica InfluxDB, RustFS y DuckDB query
│   ├── verify_pipeline.sh              # Diagnóstico completo del pipeline en ejecución
│   ├── check_grafana_endpoints.py      # Endpoints/campos que usan los dashboards de Grafana y si responden
│   ├── check_grafana_panels.py         # Ejecuta cada panel de Grafana por /api/ds/query y muestra su error real
│   └── list_datalake.py                # Lista el bucket S3 (objetos, tamaños, particiones) sin consola web
│
├── .state/                             # (ignorada por git) estado local: sim_chain_state.json, procesos, reanudar.log
│
├── .github/workflows/docs.yml          # Valida la documentación y la publica en GitHub Pages (solo main)
├── mkdocs.yml                          # Configuración de la documentación web (MkDocs Material)
├── pyproject.toml / uv.lock            # Dependencias (uv): grupos dev y docs
│
└── docs/
    ├── index.md                        # Portada de la documentación web
    ├── 00_smoke_test_checklist.md      # Checklist de validación paso a paso
    ├── 01_practica.md                  # Guía de la práctica PAC DES
    ├── 02_ficha_tecnica.md             # Ficha técnica del proyecto
    ├── 03_debug_guide.md               # Guía de depuración
    ├── 04_preguntas_teoria.md          # Preguntas y respuestas de teoría (examen)
    ├── 05_ejercicios_practicos.md      # Ejercicios prácticos
    ├── 06_retos_basicos.md             # Tareas y preguntas básicas
    ├── 07_retos_intermedios.md         # Tareas y preguntas intermedias
    ├── 08_retos_avanzados.md           # Tareas y preguntas avanzadas
    ├── 05_grafana_endpoints.md         # Endpoints Redpanda/Flink/FastAPI para Grafana
    ├── publicacion.md                  # Cómo se publica esta documentación (GitHub Pages, alias docs)
    └── referencia/                     # Referencia del código (generada desde los docstrings)
```

## Inicio rápido

### 1. Abrir en GitHub Codespaces

El entorno arranca automáticamente. `start.sh` levanta todos los contenedores Docker (incluido **Mosquitto**) y espera a que estén healthy. Puede tardar 2-3 minutos.

FastAPI y Streamlit **no** arrancan solos: se lanzan con los alias `api` y `ui` (paso 3).

### Entorno Python con uv

Las dependencias Python viven en `pyproject.toml` y sus versiones exactas en `uv.lock`
(`config/requirements.txt` es solo un archivo generado por compatibilidad). El entorno es
`.venv/`, se crea solo al construir el Codespace y **ya está en el `PATH`**: sigues usando
`python`, `streamlit`, `jupyter`, `pytest` y todos los alias igual que siempre, sin `uv run`.

```bash
uv sync              # reinstala/actualiza el entorno según uv.lock
uv add paquete       # añade una dependencia nueva (actualiza pyproject.toml y uv.lock)
```

Si cambias de versión del contenedor, usa *Rebuild Container* para recrear el entorno.

### 2. Inicializar el pipeline (una vez por Codespace)

Una vez que `start.sh` finalice, ejecuta en el terminal:

```bash
source .devcontainer/init_pipeline.sh
```

(a partir de entonces el mismo comando está disponible como `pipeline-init`).

Esto (la **primera vez**; si el pipeline ya estaba inicializado ofrece reanudar, ver más abajo):
- Crea los **topics Kafka** (`sensors_raw`, `sensors_clean`, `sensors_verified`, `sensors_invalid`)
- Crea el **bucket RustFS** `datalake`
- Lanza los **3 jobs Flink** (normalización, analytics, hash verifier)
- Arranca el **writer** (cold path Python)
- Prepara las **herramientas S3** opcionales: AWS CLI con la función `s3` y el cliente web en el puerto 19002
  (si alguna falla, solo avisa)
- Añade **aliases de desarrollo** al shell (tabla completa en [Aliases disponibles](#aliases-disponibles); `aliases` los lista en la terminal)

> Lánzalo con `source` (no con `bash`) para que los aliases funcionen ya en esa terminal.
> Si lo lanzaste con `bash`, ejecuta `source ~/.bashrc` o abre una terminal nueva. Si vienes de una versión
> anterior del repositorio con otros nombres de comando, vuelve a ejecutarlo y abre una terminal nueva (o `exec bash`):
> el bloque de `~/.bashrc` se reemplaza entero.

### 3. Arrancar el pipeline completo

> **Importante:** la primera ejecución de `init_pipeline.sh` **purga y recrea los topics** (se pierden
> los mensajes y se reinicia la hash-chain). Si el pipeline ya estaba inicializado, el script te
> pregunta: Enter reanuda sin borrar nada y solo `reset` (más confirmar con `SI`) empieza de cero.
> El camino destructivo explícito es `pipeline-reset`. Para volver a trabajar tras parar el
> Codespace usa `pipeline-resume` (ver más abajo).
>
> `init_pipeline.sh` ya arranca el `writer` automáticamente y espera
> a que los 3 jobs Flink estén `RUNNING`. **No arranques `sim` hasta que el script confirme
> que los jobs están listos** — si el simulador arranca antes que el hash verifier,
> todos los mensajes irán al DLQ y `sensors_verified` quedará vacío.

```bash
# Terminal 1 — Bridge MQTT → Redpanda (debe arrancar ANTES que el simulador)
bridge
# equivale a: python src/01_ingestion/mqtt_to_redpanda_bridge.py

# Terminal 2 — Simulador de sensores con hash-chaining
# ⚠️  Solo arrancar después de que init_pipeline.sh haya confirmado los 3 jobs RUNNING
sim
# equivale a: python src/01_ingestion/sensor_simulator.py --machines 5 --fault-rate 0.1
# opciones útiles: --seed N (repetible), --anomaly-rate R (episodios de anomalía para la pestaña IA)
# Modelo realista: periodo/fase propios por máquina, unidad fija por máquina (001 C, 002 F, 003 K,
# 004 C, 005 F), ruido AR(1), deriva lenta, estados (producción/parada/arranque) y episodios de anomalía.
# La cadena de hashes persiste en .state/sim_chain_state.json (env SIM_CHAIN_STATE).

# Terminal 3 — FastAPI REST + modelo IA
api
# equivale a: uvicorn src.api.main:app --host 0.0.0.0 --port 8000 --reload

# Terminal 4 — Dashboard Streamlit
ui
# equivale a: streamlit run src/05_ui/app.py --server.port 8501

# Terminal 5 (opcional) — Ver mensajes MQTT en tiempo real
mqtt-sub
# equivale a: mosquitto_sub -h mosquitto -p 1883 -t "sensors/telemetry" -v
```

> **writer** ya corre en background (arrancado por `init_pipeline.sh`).
> Verifica con `s3-status`. Si se cayó, relánzalo con `writer &`.
> Escribe archivos JSON a RustFS cada 60s — espera ~1 min para ver el primer archivo.

En ~30 segundos empezarán a llegar datos a Redpanda y desde ahí Flink los procesará hacia InfluxDB y RustFS.

### Parar y reanudar el Codespace

Al parar el Codespace los contenedores se reinician solos y los **volúmenes persisten**
(Redpanda, InfluxDB, RustFS, Grafana y los **checkpoints de Flink**), pero los procesos Python
lanzados con `nohup` mueren. Flink guarda un checkpoint cada 30 s (estado del hash verifier +
offsets de Kafka) en el volumen `flink-checkpoints`, y la cadena de hashes del simulador vive en
`.state/sim_chain_state.json` (carpeta `.state/`, ignorada por git).

| Comando | Qué hace |
|---|---|
| `pipeline-resume` | Espera a la infraestructura, relanza los jobs Flink **desde su último checkpoint** y los procesos en background (`bridge`, `writer`). No borra nada. Opciones: `--sin-procesos`, `--dry-run`. |
| `pipeline-status` | Panel de una pantalla: contenedores, jobs y último checkpoint, procesos, mensajes por topic, lag y qué hacer ahora. |
| `pipeline-reset` | **Destructivo**: borra topics, checkpoints y cadena y vuelve a inicializar. Pide escribir `SI` (`--yes` lo salta). |

Si el pipeline ya estaba inicializado, `postStartCommand` ejecuta `pipeline-resume` solo al arrancar el
Codespace (log en `.state/reanudar.log`); comprueba con `pipeline-status` y después lanza `sim`.

### Aliases disponibles

`init_pipeline.sh` los escribe en `~/.bashrc` (el bloque se reemplaza entero cada vez); `aliases` los muestra en la terminal.

**Lanzadores**

| Alias | Qué hace |
|---|---|
| `sim` | Simulador de sensores (`--machines 5 --fault-rate 0.1`; admite `--seed`, `--anomaly-rate`, `--reset-chain`) |
| `sim-demo` | Demo reproducible: `sim` con `--interval 0.5 --seed 42 --anomaly-rate 0.08` |
| `bridge` | Puente MQTT → Redpanda (no se duplica si ya corre en background) |
| `writer` | Cold path `kafka_to_rustfs.py` (en background: `writer &`; no se duplica) |
| `api` | FastAPI en :8000 |
| `ui` | Dashboard Streamlit en :8501 |
| `nb` | JupyterLab en :8888 |
| `docs` | Documentación web (MkDocs) en :8001 |
| `compact` | Capa batch: NDJSON → Parquet en `s3://datalake/parquet/` (`--day YYYY-MM-DD`, `--dry-run`, `--prune-older-than DIAS`) |

**Pipeline**

| Alias | Qué hace |
|---|---|
| `pipeline-init` | Inicializa el pipeline la primera vez (`source .devcontainer/init_pipeline.sh`) |
| `pipeline-resume` | Relanza jobs (desde checkpoint) y procesos sin borrar datos. Opciones: `--sin-procesos`, `--dry-run` |
| `pipeline-status` | Panel de estado de todo el pipeline |
| `pipeline-reset` | **Destructivo**: topics + checkpoints + cadena; pide `SI` (`--yes` lo salta) |
| `pipeline-verify` | `tests/verify_pipeline.sh`: verificación completa del pipeline |
| `pipeline-verify-db` | `tests/test_databases.py`: verificación de bases de datos y Grafana |
| `pipeline-stop` | Detiene procesos en background registrados en `.state/procesos` (`pipeline-stop bridge`, `pipeline-stop writer` o `pipeline-stop all`) |

**Flink**

| Alias | Qué hace |
|---|---|
| `flink-jobs` | Jobs activos con nombre y estado (`flink-jobs --all` incluye los CANCELED/FAILED/FINISHED) |
| `flink-status` | Resumen de jobs y TaskManagers (slots libres) |
| `flink-logs` | Últimas 20 líneas del log de cada job de `PL_JOBS` (dentro del jobmanager) |
| `flink-restart` | Cancela y relanza los 3 jobs **restaurando su último checkpoint** |
| `flink-run` | `flink run` dentro del jobmanager |
| `flink-tm-health` | Reinicios, OOM y consumo del TaskManager |

**S3 / RustFS**

| Alias | Qué hace |
|---|---|
| `s3` | AWS CLI contra RustFS (`s3 ls s3://datalake/ --recursive`); lo define `setup_s3_cli.sh` |
| `s3api` | AWS CLI `s3api` contra RustFS (`s3api list-buckets`); lo define `setup_s3_cli.sh` |
| `s3-web` | Cliente web S3 en :19002 (`s3-web start\|stop\|status`) |
| `s3-status` | Comprueba si corre el writer y sus últimas líneas de log |
| `writer-log` | Sigue el log del writer en tiempo real |

**MQTT**

| Alias | Qué hace |
|---|---|
| `mqtt-install` | Instala `mosquitto-clients` con `apt-get` (para usar `mqtt-sub`) |
| `mqtt-sub` | Suscribe a `sensors/telemetry` (necesita `mosquitto_sub`; si falta, `mqtt-install`) |

**Métricas y recursos**

| Alias | Qué hace |
|---|---|
| `prom-targets` | Estado (up/down) de los targets de Prometheus |
| `stack-resources` | CPU, RAM, disco y consumo de cada contenedor |

**Docker**

| Alias | Qué hace |
|---|---|
| `dc` | `docker compose` del proyecto del Codespace |
| `dps` | Estado de los contenedores del compose |

**Ayuda**

| Alias | Qué hace |
|---|---|
| `aliases` | Muestra la ayuda de aliases |

> **Duplicados:** los sinks Kafka de Flink son *at-least-once*. Al restaurar, los mensajes posteriores
> al último checkpoint se reprocesan y pueden aparecer repetidos en `sensors_clean`/`sensors_verified`.
> Es el comportamiento esperado (el exactly-once exigiría sinks transaccionales).

### 4. Verificar estado del pipeline

Ejecuta los scripts en este orden:

```bash
# 1. Infraestructura: ¿responden todos los servicios? (justo tras init_pipeline.sh)
dps                                # estado de los contenedores (docker compose ps)
bash tests/test_connectivity.sh
s3-web status                       # cliente web S3 en :19002 → "HTTP 200"

# 2. Conexiones E2E: ¿funciona cada servicio por separado?
python tests/test_flow.py

# 3. Datos reales: ¿fluyen datos por el pipeline? (tras ~2 min con bridge + sim corriendo)
bash tests/verify_pipeline.sh      # alias: pipeline-verify
#    Ejecútalo dos veces con 1 min de diferencia: sensors_verified debe seguir creciendo
#    (si se queda fijo mientras sensors_raw crece, la cadena hash está rota → ver Resolución de problemas)

# 4. Diagnóstico detallado de BBDDs y Grafana (si hay dudas)
python tests/test_databases.py     # alias: pipeline-verify-db

# 5. Grafana: ¿responde cada panel? ¿están los endpoints que usan?
python tests/check_grafana_panels.py
python tests/check_grafana_endpoints.py

# 6. Cold path: ¿qué hay en el bucket?
python tests/list_datalake.py --preview      # o: s3 ls s3://datalake/ --recursive
```

Linting con ruff (sustituye a pyflakes):

```bash
uv run ruff check src jobs tests
```

Tests con pytest (las marcas separan los que no necesitan servicios de los que sí):

```bash
uv run pytest -m "not integration"   # tests unitarios, sin servicios (offline)
uv run pytest -m integration         # tests contra el stack, solo dentro del Codespace
uv run pytest                        # todos
```

Los ficheros de integración (`tests/test_flow.py`, `tests/test_databases.py`) también se ejecutan como scripts (`python tests/test_flow.py`).

### 5. Entrenar el modelo de anomalías (primera vez)

Una vez que haya datos fluyendo (~1 min), entrena el modelo IsolationForest:

```bash
curl -s -X POST http://localhost:8000/model/train | python3 -m json.tool
```

O desde el dashboard Streamlit → pestaña **🤖 IA Anomalías** → botón **Entrenar modelo**.

### 6. Acceder a las UIs

Desde la pestaña **Ports** de Codespaces:

| Interfaz          | Puerto | Descripción                    |
|-------------------|--------|--------------------------------|
| Streamlit         | 8501  | Dashboard principal            |
| Documentación     | 8001  | Web MkDocs (alias `docs`)      |
| FastAPI docs      | 8000  | API interactiva (`/docs`)      |
| Grafana           | 13000  | Dashboards (sin login)         |
| Prometheus        | 19090  | Métricas (`/targets` y dashboard "Salud del pipeline" en Grafana; alias `prom-targets`) |
| Flink UI          | 18081  | Jobs y métricas Flink          |
| Redpanda Console  | 18080  | Topics Kafka y mensajes        |
| JupyterLab        | 8888  | Notebooks de análisis          |
| InfluxDB          | 18086  | Series temporales (hot path)   |
| Consola S3 (RustFS) | 19001 | Consola RustFS (el login puede fallar en Codespaces) |
| S3 Web (s3manager)  | 19002 | Navegar el bucket `datalake` (solo lectura) |

Enlaces directos (en el Codespace, sustituye `http://localhost:<puerto>` por la URL reenviada
`https://<CODESPACE_NAME>-<puerto>.app.github.dev`; los puertos son *Private*, así que solo funcionan para el
propietario con la sesión de GitHub iniciada. También los tienes en la pestaña **Ports** de VS Code y en la
pestaña **Ayuda** del dashboard):

| Web | Enlace | Se arranca con |
|-----|--------|----------------|
| Streamlit | <http://localhost:8501> | `ui` |
| FastAPI (Swagger) | <http://localhost:8000/docs> | `api` |
| JupyterLab | <http://localhost:8888> | `nb` |
| Documentación MkDocs | <http://localhost:8001> | `docs` |
| Grafana | <http://localhost:13000> | — |
| Flink Web UI | <http://localhost:18081> | — |
| Redpanda Console | <http://localhost:18080> | — |
| InfluxDB UI | <http://localhost:18086> | — |
| Consola RustFS | <http://localhost:19001> | — |
| Cliente web S3 | <http://localhost:19002> | `s3-web` |
| Prometheus | <http://localhost:19090/targets> | — |

Credenciales de administrador: variables `GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD`,
`INFLUX_ADMIN_PASSWORD` y `S3_ACCESS_KEY` / `S3_SECRET_KEY` en `.devcontainer/.env`.

#### Documentación oficial de las tecnologías

| Tecnología | Documentación |
|------------|---------------|
| Eclipse Mosquitto / MQTT | <https://mosquitto.org/documentation/> |
| Redpanda | <https://docs.redpanda.com/> |
| Apache Kafka | <https://kafka.apache.org/documentation/> |
| Apache Flink 1.18 | <https://nightlies.apache.org/flink/flink-docs-release-1.18/> |
| PyFlink 1.18 | <https://nightlies.apache.org/flink/flink-docs-release-1.18/docs/dev/python/overview/> |
| InfluxDB 2.x | <https://docs.influxdata.com/influxdb/v2/> |
| Grafana | <https://grafana.com/docs/grafana/latest/> |
| Prometheus | <https://prometheus.io/docs/> |
| DuckDB | <https://duckdb.org/docs/> |
| RustFS | <https://docs.rustfs.com/> |
| boto3 (S3) | <https://boto3.amazonaws.com/v1/documentation/api/latest/reference/services/s3.html> |
| Streamlit | <https://docs.streamlit.io/> |
| FastAPI | <https://fastapi.tiangolo.com/> |
| JupyterLab | <https://jupyterlab.readthedocs.io/> |
| MkDocs Material | <https://squidfunk.github.io/mkdocs-material/> |
| uv | <https://docs.astral.sh/uv/> |
| Docker Compose | <https://docs.docker.com/compose/> |

### 7. JupyterLab (análisis ad-hoc)

```bash
nb
# Abrir: notebooks/01_exploracion_datos.ipynb
```

El notebook cubre: hot path (InfluxDB), cold path (RustFS NDJSON vía DuckDB), Lambda Query (UNION ALL), entrenamiento IsolationForest y verificación de hash-chain.

## Documentación web

La documentación (`docs/`, *docstrings* del código, notebooks y cabeceras de los scripts) se
genera con MkDocs Material. Un workflow de GitHub Actions (`.github/workflows/docs.yml`) la valida
en cada *push* y, en `main`, la publica en la página de GitHub Pages de este repositorio
(`https://<usuario-u-organización>.github.io/<repositorio>/`) si el repositorio tiene la variable
`PUBLICAR_DOCS=true`. La configuración de cada repositorio está en [docs/publicacion.md](docs/publicacion.md).

En el Codespace puedes verla en local, con recarga automática, con el alias `docs`
(puerto **8001**, equivale a `mkdocs serve -a 0.0.0.0:8001`). Detalles en
[docs/publicacion.md](docs/publicacion.md).

## Resolución de problemas

### `docker compose ps` no muestra nada o da error

El compose está en `.devcontainer/` y Codespaces lo arranca con **su propio nombre de proyecto**,
así que `docker compose ps` desde la raíz no lo encuentra. Usa los helpers (tras `init_pipeline.sh`):

```bash
dps                    # estado de los contenedores (equivale a docker compose ps)
dc logs -f grafana     # docker compose del proyecto de Codespaces
dc restart grafana
```

No uses `docker compose -f .devcontainer/docker-compose.yml up -d`: crea un **segundo** proyecto
que choca con los puertos del primero. Para recrear todo: *Codespaces: Rebuild Container*.

### Flink jobs caídos

Si `flink-jobs` muestra menos de 3 jobs `RUNNING`:

```bash
# Ver qué job falló y su excepción
flink-jobs
JID=$(curl -s http://jobmanager:8081/jobs/overview | python3 -c "
import sys,json; jobs=json.load(sys.stdin)['jobs']
failed=[j for j in jobs if j['state']=='FAILED']
print(failed[0]['jid'] if failed else '')")
curl -s "http://jobmanager:8081/jobs/${JID}/exceptions" | python3 -c "
import sys,json; print(json.load(sys.stdin).get('root-exception','')[:500])"

# Relanzar todos los jobs
flink-restart
```

### Sin datos en Grafana

1. Verifica que `sim` y `bridge` están corriendo: `ps aux | grep -E "simulator|bridge"`
2. Verifica topics con mensajes en Redpanda Console (puerto 18080)
3. Verifica que los 3 jobs Flink están `RUNNING`: `flink-jobs`
4. El dashboard *Telemetría IoT* usa rango de 30 min y cada punto es una ventana de 1 min: tras reiniciar
   los jobs espera 2-3 minutos.
5. Para ver el error real de cada panel sin pasar el ratón por encima:
   `python tests/check_grafana_panels.py` (y `python tests/check_grafana_endpoints.py` para los endpoints).
6. Si cambias `config/grafana/provisioning/datasources/datasources.yml` (p. ej. `allowedHosts` de
   Infinity), **reinicia Grafana**: los datasources solo se leen al arrancar (los dashboards se recargan
   solos cada 30 s):
   `docker restart $(docker ps -qf label=com.docker.compose.service=grafana)`

### El Codespace arranca en "modo recuperación"

Abre el log de creación del Codespace y busca el **primer** `Error pull` (los `Interrupted` y
`No such image` de las demás imágenes son consecuencia: Compose cancela el resto cuando uno falla).
Fue lo que pasó con la antigua imagen `minio/minio:latest` (retirada) y por eso se cambió a RustFS con versión fija.
Tras corregir el `docker-compose.yml`: `git pull` y *Codespaces: Rebuild Container*.

### La consola de RustFS (:19001) no deja iniciar sesión

Si el log de `rustfs` muestra `SignatureDoesNotMatch` con la contraseña correcta, el problema es la firma
de la petición tras el proxy de puertos de Codespaces, no la contraseña. No es bloqueante; usa:

- el cliente web **s3manager** en el puerto **19002** (`s3-web status` / `s3-web start`), o
- la terminal: `s3 ls s3://datalake/ --recursive` o `python tests/list_datalake.py --preview`.

### Sin datos en RustFS (cold path)

```bash
# Verificar si está corriendo y arrancarlo si no
pgrep -f kafka_to_rustfs && echo "writer OK" || { echo "Arrancando..."; writer & }

# Seguir el log
tail -f /tmp/writer.log
```

Los archivos JSON aparecen en `datalake/clean/year=.../month=.../day=.../hour=.../` cada 60 segundos.

**Verificar objetos en RustFS y que DuckDB los lee correctamente:**

```bash
python3 -c "
import boto3
from botocore.config import Config
c = boto3.client('s3', endpoint_url='http://rustfs:9000', aws_access_key_id='admin',
                 aws_secret_access_key='Ilerna_Programaci0n', region_name='us-east-1',
                 config=Config(signature_version='s3v4', s3={'addressing_style': 'path'}))
objs = c.list_objects_v2(Bucket='datalake').get('Contents', [])
print(f'{len(objs)} objetos en datalake')
for o in objs[-3:]:
    print(f"  {o['Key']}  ({o['Size']} bytes)")
"

python3 -c "
import duckdb
conn = duckdb.connect()
conn.execute('LOAD httpfs;')
conn.execute(\"\"\"
    SET s3_endpoint='rustfs:9000'; SET s3_access_key_id='admin';
    SET s3_secret_access_key='Ilerna_Programaci0n'; SET s3_use_ssl=false; SET s3_url_style='path';
\"\"\")
df = conn.execute(\"SELECT * FROM read_json('s3://datalake/clean/**/*.json', auto_detect=true) LIMIT 2\").df()
print('Campos:', df.columns.tolist())
print(df[['device_id','temperature_c','ts']])
"
```

El schema correcto de `sensors_clean` tiene `temperature_c`. Si los archivos existentes muestran `temperature` (schema antiguo), borrarlos y dejar que `kafka_to_rustfs` regenere:

```bash
python3 -c "
import boto3
from botocore.config import Config
c = boto3.client('s3', endpoint_url='http://rustfs:9000', aws_access_key_id='admin',
                 aws_secret_access_key='Ilerna_Programaci0n', region_name='us-east-1',
                 config=Config(signature_version='s3v4', s3={'addressing_style': 'path'}))
objs = c.list_objects_v2(Bucket='datalake').get('Contents', [])
for o in objs:
    c.delete_object(Bucket='datalake', Key=o['Key'])
print(f'{len(objs)} archivos eliminados — espera 60s para los nuevos')
"
```

**Verificar que no hay dos instancias compitiendo:**

```bash
pgrep -fa kafka_to_rustfs
# Si hay dos PIDs, matar el duplicado: kill <PID_duplicado>
```

### `sensors_verified` tiene 0 mensajes (todo va al DLQ)

**Causa:** el simulador arrancó antes que el hash verifier, o los topics/estado de Flink se purgaron sin
reiniciar la cadena del simulador (`.state/sim_chain_state.json`). Tras parar/reanudar el Codespace esto ya
no debería pasar si usas `pipeline-resume` (restaura los jobs desde su checkpoint y decide qué hacer con la cadena).
Si `sensors_verified` se queda **congelado** mientras `sensors_raw` crece, el simulador es anterior
a la corrección del fallo `broken_chain` (`git pull` y reinicia `sim`).

**Solución:** parar el simulador, reiniciar de cero con `pipeline-reset` y arrancar en orden.
`pipeline-reset` borra los topics, los checkpoints de Flink y la cadena de hashes
(`.state/sim_chain_state.json`), y relanza los 3 jobs; no hace falta purgar a mano ni usar
`flink-restart` (que restauraría checkpoints de topics ya purgados).

```bash
# 1. Para el simulador
pkill -f simulator.py

# 2. Reinicia de cero (pide escribir SI; --yes lo salta)
pipeline-reset

# 3. Espera a que los 3 jobs estén RUNNING
flink-jobs

# 4. Arranca bridge y luego sim
bridge &
sleep 3
sim &
```

Tras esto `sensors_verified` empezará a recibir mensajes en ~30 segundos.

```bash
# Comprobar cuántos mensajes hay en cada topic
python3 -c "
from confluent_kafka.admin import AdminClient
from confluent_kafka import Consumer, TopicPartition
a = AdminClient({'bootstrap.servers': 'redpanda:29092'})
c = Consumer({'bootstrap.servers': 'redpanda:29092', 'group.id': 'debug'})
for topic in ['sensors_raw','sensors_clean','sensors_verified','sensors_invalid']:
    meta = a.list_topics(topic).topics[topic]
    parts = [TopicPartition(topic, p) for p in meta.partitions]
    lo_hi = c.get_watermark_offsets(parts[0], timeout=3)
    print(f'  {topic:<25}: {lo_hi[1] - lo_hi[0]:>6} mensajes')
c.close()
"
```

```bash
# Ver schema real de un mensaje de sensors_clean (debe tener temperature_c)
python3 -c "
from confluent_kafka import Consumer, TopicPartition
import json
c = Consumer({'bootstrap.servers':'redpanda:29092','group.id':'debug-schema','auto.offset.reset':'latest','enable.auto.commit':False})
c.assign([TopicPartition('sensors_clean', 0)])
for _ in range(5):
    msg = c.poll(2.0)
    if msg and not msg.error():
        print('sensors_clean campos:', list(json.loads(msg.value()).keys()))
        break
c.close()
"
```

## Topics Kafka

| Topic               | Productor                 | Consumidor(es)                           | Contenido                                           |
|---------------------|---------------------------|------------------------------------------|-----------------------------------------------------|
| `sensors/telemetry` | sensor_simulator          | mqtt_to_redpanda_bridge                  | MQTT raw (C/F/K, fallos posibles)                   |
| `sensors_raw`       | mqtt_to_redpanda_bridge   | flink_normalization, flink_hash_verifier | `{device_id, temperature, unit, ts, hash, prev_hash}` |
| `sensors_clean`     | flink_normalization_job   | flink_analytics_job, kafka_to_rustfs      | `{device_id, temperature_c, unit_original, ts}`     |
| `sensors_verified`  | flink_hash_verifier_job   | —                                        | Mensajes con hash-chain íntegra                     |
| `sensors_invalid`   | flink_hash_verifier_job   | —                                        | DLQ: mensajes con hash roto o JSON inválido         |

## Jobs Flink

| Job                        | Entrada          | Salida                           | Descripción                          |
|----------------------------|------------------|----------------------------------|--------------------------------------|
| flink_normalization_job    | sensors_raw      | sensors_clean                    | Normaliza unidades a °C              |
| flink_analytics_job        | sensors_clean    | InfluxDB (machine_stats)         | Ventana 1 min, alertas > 80°C        |
| flink_hash_verifier_job    | sensors_raw      | sensors_verified / sensors_invalid | Verifica integridad SHA256         |

**Cold path (proceso Python, no Flink):**

| Script                  | Entrada       | Salida                      | Descripción                                 |
|-------------------------|---------------|-----------------------------|---------------------------------------------|
| kafka_to_rustfs.py       | sensors_clean | RustFS datalake/clean/       | NDJSON particionado Hive, ventana 60s       |
| compact_to_parquet.py    | datalake/clean/ (NDJSON) | RustFS datalake/parquet/ | Capa batch (alias `compact`): Parquet por día, idempotente, con deduplicación; escribe en `_staging/` y reemplaza al verificar |

## Variables de entorno principales

Los scripts Python usan **hostnames internos Docker** por defecto (red `ilerna_ia_big_data`).
Sobrescribir con variables de entorno si se ejecutan fuera del devcontainer.

### Credenciales y fichero `.devcontainer/.env`

Todas las credenciales y la configuración del stack viven en **un único fichero**,
[`.devcontainer/.env.example`](.devcontainer/.env.example) (versionado; son credenciales de
demostración de un entorno local de prácticas). `docker-compose.yml` y `devcontainer.json` no
contienen ninguna contraseña ni token: usan `${VARIABLE}` y `env_file`.

- Al abrir el Codespace, `initializeCommand` ejecuta `.devcontainer/init_env.sh`, que copia `.env.example`
  a `.devcontainer/.env` si no existe (git lo ignora) y, si ya existe, solo le **añade** las variables
  nuevas que falten sin tocar tus valores. No hay que hacer nada a mano (a mano: `sh .devcontainer/init_env.sh`).
- Para usar otras credenciales: edita `.devcontainer/.env` y ejecuta **Dev Containers: Rebuild Container**.
  InfluxDB y Grafana guardan usuario, contraseña y token en su volumen la primera vez que arrancan; para
  que el cambio se aplique borra los volúmenes (`dc down -v`) o cámbialo desde su interfaz.
- Fuera de Docker (en tu máquina) ejecuta `sh .devcontainer/init_env.sh` o copia el fichero: `cp .devcontainer/.env.example .devcontainer/.env`.
- Los valores por defecto que siguen apareciendo en el código Python y en los ejemplos de la documentación
  coinciden con los del `.env.example`, y solo sirven de respaldo si la variable no está definida.

### Métricas con Prometheus

El servicio `prometheus` (puerto 19090) recoge cada 15 s las métricas de Redpanda (`:9644/public_metrics`),
Flink (reporter en `:9249` de JobManager y TaskManager), InfluxDB, Grafana, la API FastAPI (`/metrics`, solo
con la API arrancada) y de los procesos `bridge` (`:9101`, métricas `iot_bridge_*`) y `writer` (`:9102`, métricas
`iot_writer_*`), cuyos targets solo están `UP` mientras esos procesos corren. Se guardan 6 h (máx. 512 MB). Grafana
trae el datasource `Prometheus` y el dashboard **Salud del pipeline**, con la fila "Ingesta y cold path". Estado de los targets: `prom-targets` o http://localhost:19090/targets.
RustFS, Mosquitto y las métricas por contenedor (cAdvisor) no están incluidos; ver `docs/02_ficha_tecnica.md`.
Tras actualizar el repositorio hay que ejecutar **Rebuild Container** (la imagen de Flink cambia y se añade un servicio).

| Variable          | Default (interno Docker)    | Descripción                      |
|-------------------|-----------------------------|----------------------------------|
| `MQTT_HOST`       | `mosquitto`                 | Host del broker MQTT             |
| `MQTT_PORT`       | `1883`                      | Puerto MQTT (interno)            |
| `KAFKA_BROKER`    | `redpanda:29092`            | Bootstrap servers Kafka          |
| `INFLUX_URL`      | `http://influxdb:8086`      | URL InfluxDB                     |
| `INFLUX_TOKEN`    | `supersecrettoken`          | Token de autenticación InfluxDB  |
| `S3_ENDPOINT`  | `rustfs:9000`                | Endpoint RustFS S3                |
| `ALERT_THRESHOLD` | `80.0`                      | Temperatura de alerta (°C)       |
| `ALERT_WEBHOOK_TOKEN` | *(sin definir)*         | Token Bearer opcional para `POST /alerts/grafana` (desactivado por defecto) |
| `INFLUX_RETENTION` | `7d`                       | Retención del bucket de InfluxDB (`7d`, `72h`, `0` = infinita); se aplica en el init y en `pipeline-init`/`pipeline-resume` |
| `PROMETHEUS_URL`  | `http://prometheus:9090`    | URL de Prometheus (tarjeta de Pipeline Health) |
| `GRAFANA_URL`     | `http://grafana:3000`       | URL de Grafana (tarjeta de Pipeline Health) |
| `REDPANDA_ADMIN_URL` | `http://redpanda:9644`   | Admin API de Redpanda (tarjeta de Pipeline Health) |
| `S3_BUCKET`    | `datalake`                  | Bucket RustFS para histórico      |
| `ANOMALY_MODEL_PATH` | `<repo>/.state/isolation_forest.pkl` | Fichero donde la API persiste el modelo IsolationForest |
| `PRODUCE_RETRIES` | `5`                      | Reintentos del bridge si el buffer del productor Kafka está lleno |
| `WRITER_MAX_BUFFER` | `50000`                | Registros máximos en memoria del writer; al superarlos pausa el consumo |
| `METRICS_PORT`    | `9101` (bridge), `9102` (writer) | Puerto de métricas Prometheus (`/metrics`); `0` las desactiva |
