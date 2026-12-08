# Ficha Técnica — ILERNA Smart-Industry PAC DES

## Servicios, Tecnologías y Puertos

| Capa          | Servicio            | Tecnología              | Puerto Externo | Puerto Interno | Descripción                                                   |
|---------------|---------------------|-------------------------|:--------------:|:--------------:|---------------------------------------------------------------|
| Generación    | `sensor_simulator`  | Python + Paho-MQTT      | N/A            | N/A            | Emula 5 máquinas con perfil propio (periodo y fase distintos, unidad fija: 001 C, 002 F, 003 K, 004 C, 005 F), ruido AR(1), deriva lenta, estados (producción/parada/arranque) y episodios de anomalía (`--anomaly-rate`, `--seed` para repetir). Añade fallos de mensaje simulados y hash-chain SHA256 (estado de la cadena en `.state/sim_chain_state.json`). |
| Ingesta       | `mosquitto`         | MQTT Broker v2          | **11883**      | 1883           | Punto de entrada de telemetría industrial. Topic: `sensors/telemetry`. |
| Ingesta       | `mqtt_bridge`       | Python + Confluent-Kafka| N/A            | N/A            | Valida JSON, filtra esquema y publica en Redpanda. Clave Kafka = `device_id`. |
| Streaming     | `redpanda`          | Kafka API compatible    | **19092**      | 9092           | Motor de streaming de baja latencia. Topics: `sensors_raw`, `sensors_clean`, `sensors_verified`, `sensors_invalid`. |
| Streaming     | `redpanda-console`  | Web UI                  | **18080**      | 8080           | Inspección de tópicos y mensajes JSON en tiempo real.         |
| Proceso       | `jobmanager`        | Apache Flink 1.18.1     | **18081**      | 8081           | Orquestador Flink. REST API + UI. Ejecuta los 3 jobs Python.  |
| Proceso       | `taskmanager`       | Apache Flink 1.18.1     | N/A            | N/A            | Worker Flink. Ejecuta las UDFs Python (2 task slots).         |
| Proceso       | `flink_hash_verifier_job` | PyFlink DataStream API | N/A      | N/A            | **A1**: Verifica SHA256 hash-chain por dispositivo. sensors_raw → sensors_verified / sensors_invalid. |
| Proceso       | `flink_normalization_job` | PyFlink Table API  | N/A            | N/A            | **Hito 2**: Normaliza temperatura a °C (UDF to_celsius). sensors_raw → sensors_clean / sensors_invalid. |
| Proceso       | `flink_analytics_job`     | PyFlink Table API  | N/A            | N/A            | **Hito 3**: Tumble Window 1 min. AVG/MAX + alertas > 80°C → InfluxDB. |
| Proceso       | `kafka_to_rustfs`    | Python + confluent-kafka| N/A            | N/A            | **A2**: Cold path Lambda. sensors_clean → RustFS NDJSON particionado por año/mes/día/hora. Arranca como proceso Python (no Flink). |
| Proceso       | `compact_to_parquet` | Python + DuckDB (alias `compact`) | N/A | N/A         | **Capa batch**: compacta el NDJSON de `datalake/clean/` en Parquet (zstd) particionado por día en `datalake/parquet/`. Idempotente; se lanza a mano (`compact`) o desde el botón de Lambda Query. `--prune-older-than N` borra opcionalmente los NDJSON antiguos ya compactados. |
| Storage       | `influxdb`          | InfluxDB 2.x            | **18086**      | 8086           | Series temporales. Measurement `machine_stats` (Hot Path). Retención 7 d (`INFLUX_RETENTION`). |
| Storage       | `rustfs`            | RustFS 1.0.6 (S3)       | **19000**      | 9000           | API S3. Bucket `datalake/clean/` con archivos NDJSON (Cold Path). |
| Storage       | `rustfs`            | Consola web RustFS      | **19001**      | 9001           | Consola del mismo contenedor. En Codespaces el login puede fallar (SignatureDoesNotMatch tras el proxy). |
| Storage       | `s3-web`            | s3manager v0.13.0       | **19002**      | 19002          | Cliente web S3 de solo lectura. Lo lanza `init_pipeline.sh` con `docker run` compartiendo la red del devcontainer (`--network container:workspace`): no publica puertos en el host. |
| Servicio      | `fastapi`           | Python + Uvicorn        | **8000**      | 8000           | API REST: estado de máquinas, alertas (historial y webhook de Grafana `/alerts/grafana`, `/alerts/notifications`), historial, predict (IsolationForest), model/train, model/predict_batch. |
| Analítica     | `streamlit`         | Python Framework        | **8501**      | 8501           | Dashboard: tiempo real, historial, alertas, Lambda Query, IA Anomalías, Pipeline Health, Hash Chain, Modelos Avanzados, Ayuda. |
| Analítica     | `duckdb`            | OLAP In-process         | N/A            | N/A            | Motor SQL embebido. Lee NDJSON desde RustFS vía extensión `httpfs` con `hive_partitioning=true`. |
| Visualización | `grafana`           | Grafana 12.x            | **13000**      | 3000           | Dashboards provisioned: Telemetría IoT (InfluxDB/Flux) + Redpanda / Kafka (Infinity: Admin API y API de Redpanda Console). Alertas provisioned (Unified Alerting) con webhook a la API. |
| Métricas      | `prometheus`        | Prometheus v3.16        | **19090**      | 9090           | Métricas de la infraestructura (retención 6 h / 512 MB, límite 300 MB de RAM). Recoge cada 15 s: Redpanda (`redpanda:9644/public_metrics`), Flink (reporter Prometheus, `jobmanager:9249` y `taskmanager:9249`), InfluxDB (`/metrics`), Grafana (`/metrics`), FastAPI (`workspace:8000/metrics`, solo con la API arrancada) y los procesos `bridge` (`workspace:9101`) y `writer` (`workspace:9102`), que solo están `UP` mientras esos procesos corren. Dashboard de Grafana "Salud del pipeline" (incluye la fila "Ingesta y cold path"). Configuración: `.devcontainer/prometheus/prometheus.yml`. |
| IDE           | `jupyterlab`        | Jupyter                 | **8888**      | 8888           | Notebooks para exploración de datos y prototipado de IA.      |
| Documentación | `mkdocs` (alias `docs`) | MkDocs Material     | **8001**       | 8001           | Esta documentación en local con recarga automática (`mkdocs serve -a 0.0.0.0:8001`). **No es un contenedor**: es un proceso del workspace que se lanza con el alias `docs`, igual que `api`, `ui` y `nb`. |

### Webs del proyecto

Enlaces locales (en el Codespace se usa la URL reenviada del puerto; son *Private*, solo para el propietario con
sesión de GitHub; también en la pestaña **Ports** de VS Code y en la pestaña **Ayuda** del dashboard).

| Web | Enlace | Alias |
|-----|--------|-------|
| Streamlit | <http://localhost:8501> | `ui` |
| FastAPI (Swagger) | <http://localhost:8000/docs> | `api` |
| JupyterLab | <http://localhost:8888> | `nb` |
| MkDocs | <http://localhost:8001> | `docs` |
| Grafana | <http://localhost:13000> | — |
| Flink Web UI | <http://localhost:18081> | — |
| Redpanda Console | <http://localhost:18080> | — |
| InfluxDB UI | <http://localhost:18086> | — |
| Consola RustFS | <http://localhost:19001> | — |
| Cliente web S3 | <http://localhost:19002> | `s3-web` |
| Prometheus | <http://localhost:19090/targets> | — |

Documentación oficial: [Eclipse Mosquitto / MQTT](https://mosquitto.org/documentation/), [Redpanda](https://docs.redpanda.com/), [Apache Kafka](https://kafka.apache.org/documentation/), [Apache Flink 1.18](https://nightlies.apache.org/flink/flink-docs-release-1.18/), [PyFlink 1.18](https://nightlies.apache.org/flink/flink-docs-release-1.18/docs/dev/python/overview/), [InfluxDB 2.x](https://docs.influxdata.com/influxdb/v2/), [Grafana](https://grafana.com/docs/grafana/latest/), [Prometheus](https://prometheus.io/docs/), [DuckDB](https://duckdb.org/docs/), [RustFS](https://docs.rustfs.com/), [boto3 (S3)](https://boto3.amazonaws.com/v1/documentation/api/latest/reference/services/s3.html), [Streamlit](https://docs.streamlit.io/), [FastAPI](https://fastapi.tiangolo.com/), [JupyterLab](https://jupyterlab.readthedocs.io/), [MkDocs Material](https://squidfunk.github.io/mkdocs-material/), [uv](https://docs.astral.sh/uv/), [Docker Compose](https://docs.docker.com/compose/).

---

## Topics Kafka (Redpanda)

| Topic              | Productor                   | Consumidor(es)                                | Descripción                                         |
|--------------------|-----------------------------|-----------------------------------------------|-----------------------------------------------------|
| `sensors/telemetry`| `sensor_simulator`          | `mqtt_bridge`                                 | Telemetría MQTT cruda (C/F/K, fallos posibles). Incluye `hash` y `prev_hash` SHA256. |
| `sensors_raw`      | `mqtt_bridge`               | `flink_hash_verifier_job`, `flink_normalization_job` | JSON validado + metadatos de ingesta. Con campos hash-chain. |
| `sensors_clean`    | `flink_normalization_job`   | `flink_analytics_job`, `kafka_to_rustfs`       | Temperatura normalizada a °C, sin corruptos. Hot+Cold path. |
| `sensors_invalid`  | `flink_normalization_job`, `flink_hash_verifier_job` | *(monitorización / alertas de calidad)* | **DLQ**: mensajes rechazados con campo `reason`. |
| `sensors_verified` | `flink_hash_verifier_job`   | *(consumidores downstream que requieren integridad)* | **A1**: Mensajes con hash-chain SHA256 verificado. |

---

## Stack Tecnológico

| Categoría        | Tecnología / Librería         | Versión     | Uso en el proyecto                                    |
|------------------|-------------------------------|-------------|-------------------------------------------------------|
| Lenguaje         | Python                        | 3.11+       | Todos los scripts y jobs                              |
| Protocolo IoT    | MQTT v5                       | —           | Ingesta de telemetría de sensores                     |
| Protocolo Stream | Kafka Protocol                | —           | Transporte de mensajes entre etapas                   |
| Stream Engine    | Apache Flink (PyFlink)        | 1.18.1      | Normalización (UDF), ventanas, alertas. 3 jobs Python.|
| Broker Kafka     | Redpanda                      | v25.3.x     | Sustituto de Kafka, compatible con API                |
| Time Series DB   | InfluxDB                      | 2.x         | Almacenamiento de métricas en tiempo real (hot path)  |
| Object Storage   | RustFS                         | latest      | Histórico en NDJSON via S3 API (cold path) y Parquet (capa batch) |
| OLAP Engine      | DuckDB                        | latest      | Análisis batch sobre NDJSON desde RustFS con `httpfs`  |
| Web Framework    | FastAPI + Uvicorn             | latest      | API REST de servicio de datos                         |
| Dashboard        | Streamlit                     | latest      | Interfaz de usuario interactiva (9 pestañas)          |
| Visualización    | Plotly                        | latest      | Gráficas interactivas en Streamlit y notebooks        |
| Dashboards Ops   | Grafana                       | 12.x        | Monitorización de infraestructura (provisioned)       |
| Notebooks        | JupyterLab                    | latest      | Exploración y prototipado                             |
| Cliente MQTT     | paho-mqtt                     | ≥ 2.0       | `CallbackAPIVersion.VERSION2` en bridge y simulador   |
| Cliente Kafka    | confluent-kafka               | latest      | Productor/consumidor Python con idempotencia          |
| Cliente InfluxDB | influxdb-client               | latest      | Consultas Flux desde FastAPI y Streamlit              |
| Cliente S3        | boto3 (SDK de AWS, sirve con RustFS) | latest      | Operaciones S3 desde `kafka_to_rustfs.py`              |
| Data Analysis    | pandas                        | latest      | Manipulación de DataFrames en Streamlit y notebooks   |
| ML               | scikit-learn (IsolationForest)| latest      | **A3**: Detección de anomalías no supervisada en FastAPI. `contamination=0.1`, pickle persistence. |
| Infraestructura  | Docker + Docker Compose       | —           | Orquestación de todos los servicios                   |
| Dev Environment  | GitHub Codespaces / DevContainers | —       | Entorno de desarrollo reproducible en la nube         |

---

## Credenciales de acceso

| Servicio  | Usuario | Contraseña      | Token                  |
|-----------|---------|-----------------|------------------------|
| InfluxDB  | admin   | Ilerna_Programaci0n | `supersecrettoken`     |
| RustFS     | admin   | Ilerna_Programaci0n | —                      |
| Grafana   | admin   | Ilerna_Programaci0n | —                      |
| MQTT      | —       | —               | anónimo (sin auth)     |

Son credenciales de demostración de un stack local de prácticas. La fuente única es
`.devcontainer/.env.example`. Al abrir el Codespace, `initializeCommand` ejecuta `.devcontainer/init_env.sh`, que copia ese fichero a `.devcontainer/.env` (ignorado por git) y, si ya existe, solo le añade las variables nuevas que falten sin tocar tus valores;
`docker-compose.yml` y `devcontainer.json` no contienen ningún secreto (ver README, "Credenciales y fichero `.devcontainer/.env`").

### Qué no recoge Prometheus (y por qué)

| Origen | Estado | Motivo |
|--------|--------|--------|
| RustFS 1.0.6 | No incluido | No expone un endpoint `/metrics`: exporta sus métricas por OpenTelemetry (OTLP, `RUSTFS_OBS_ENDPOINT`), lo que exigiría un colector OTel o activar el receptor OTLP de Prometheus (no probado). |
| Mosquitto | No incluido | Sin endpoint Prometheus; publica estadísticas en los topics `$SYS/#` (`mosquitto_sub -h mosquitto -t '$SYS/#' -v`). Un exporter sería un contenedor más. |
| CPU/RAM por contenedor | No incluido | Requeriría cAdvisor, que necesita montar `/sys`, `/var/lib/docker` y cgroups del host (frágil con docker-outside-of-docker en Codespaces). Alternativa: el alias `stack-resources` (`docker stats`). |
| Puente MQTT→Kafka, `kafka_to_rustfs.py`, verificador hash | No incluido | Scripts sin servidor HTTP; añadirlo tocaría el camino de datos. Solo la API FastAPI expone `/metrics`. |

---

## Descripción Extensa de Tecnologías

---

### Python 3.11

Lenguaje principal del proyecto. Se usa en todos los componentes: simulador, bridge, jobs Flink, API, dashboard y scripts de almacenamiento. Python 3.11 aporta mejoras de rendimiento notables respecto a 3.10 (hasta un 60% más rápido en benchmarks de CPython) y mensajes de error más descriptivos. En este proyecto se usa su tipado estático opcional (`dict`, `list`, `tuple`, `Optional`) para mayor legibilidad sin añadir dependencias externas. La compatibilidad con PyFlink 1.18 requiere exactamente Python 3.x (no 3.12+) dentro del contenedor Flink.

---

### MQTT — Message Queuing Telemetry Transport

Protocolo de mensajería pub/sub diseñado para dispositivos de bajo consumo (IoT). Opera sobre TCP con tres niveles de calidad de servicio:

- **QoS 0** — at-most-once (sin confirmación, máxima velocidad).
- **QoS 1** — at-least-once (confirmación del broker, posibles duplicados). Usado en este proyecto.
- **QoS 2** — exactly-once (handshake de 4 pasos, mayor latencia).

Se eligió **QoS 1** porque garantiza que ningún mensaje de sensor se pierde en tránsito, y los posibles duplicados se eliminan en el lado Kafka con `enable.idempotence=True`. El topic MQTT utilizado es `sensors/telemetry`. Cada mensaje tiene un payload JSON con los campos `device_id`, `temperature`, `unit`, `ts`, `hash`, `prev_hash`.

**Paho-MQTT ≥ 2.0**: cliente Python oficial de la fundación Eclipse. La versión 2.0 introduce `CallbackAPIVersion.VERSION2`, que unifica las firmas de los callbacks (`on_connect`, `on_message`) y elimina comportamientos ambiguos de versiones anteriores. El bridge y el simulador usan esta API explícitamente.

---

### Mosquitto

Broker MQTT open-source de Eclipse, referencia de implementación del protocolo. Configurado sin autenticación (`allow_anonymous true`) y con listener en el puerto 1883 (interno) / 11883 (externo). Mosquitto actúa como intermediario entre los sensores simulados y el bridge Python: el simulador publica en `sensors/telemetry` y el bridge está suscrito a ese topic. Configurado con `persistence false` para maximizar throughput en entorno de desarrollo (los mensajes no sobreviven a un reinicio del broker, lo cual es aceptable porque Redpanda es el sistema de persistencia).

---

### Apache Kafka (protocolo) — Redpanda v25.3.x

**Apache Kafka** es el estándar industrial para la ingesta y distribución de eventos en pipelines de datos en tiempo real. Su modelo es un log distribuido y tolerante a fallos: los mensajes se almacenan en topics con particiones, y los consumidores avanzan por un puntero (offset) sin borrar los mensajes inmediatamente.

**Redpanda** es un broker 100% compatible con la API de Kafka, reescrito en C++ (sin JVM ni ZooKeeper). Ventajas en el contexto de este proyecto:
- **Un solo binario**: sin ZooKeeper ni KRaft aparte, simplifica el despliegue Docker.
- **Menor consumo de RAM**: ~200 MB frente a 512 MB+ de Kafka en mínimos.
- **Misma API**: las librerías `confluent-kafka` y `rpk` funcionan sin cambios.
- **Admin API v1**: endpoint REST en `:9644` para brokers y salud del cluster (usado por el dashboard Grafana vía Infinity). No expone el número de mensajes por topic: eso se obtiene de la API REST de Redpanda Console (`/api/topics/{topic}/partitions` → `waterMarkHigh`).

Configuración relevante en este proyecto:
- Broker interno: `redpanda:29092` (para jobs Flink dentro del contenedor)
- Broker externo: `localhost:19092` (para procesos Python en el workspace)
- Un único nodo (`--smp 1`), un único broker (desarrollo)
- Factor de replicación 1, particiones 1 por topic

---

### Apache Flink 1.18.1 (PyFlink)

Motor de procesamiento de streams distribuido. Flink procesa eventos uno a uno (o por micro-lotes) con garantías de exactamente-una-vez y estado persistente (checkpoints). En este proyecto se usan tres jobs Python, lanzados con *checkpoints* cada 30 s (`state.checkpoints.dir` en el volumen `flink-checkpoints`, 2 retenidos) para poder reanudarlos tras parar el Codespace:

**PyFlink Table API** (`flink_normalization_job.py`, `flink_analytics_job.py`):
La Table API expone una capa SQL sobre streams, permitiendo escribir transformaciones declarativas. Las UDFs (User-Defined Functions) extienden este SQL con lógica Python personalizada. `to_celsius` es un `ScalarFunction` registrado temporalmente (`create_temporary_function`) que convierte F y K a C.

`StatementSet` permite ejecutar múltiples `INSERT INTO` dentro del mismo job (mismo grafo de ejecución), evitando crear dos jobs separados que consumirían el topic por duplicado.

**PyFlink DataStream API** (`flink_hash_verifier_job.py`):
La DataStream API da acceso de bajo nivel al modelo de operadores. `KeyedProcessFunction` permite procesar elementos con estado keyed: el estado (`ValueState`) se particiona automáticamente por la clave (`device_id`), garantizando que cada cadena de hashes se verifica de forma aislada. Sin este estado keyed, el verifier no sabría cuál fue el hash anterior de cada máquina.

**Tumble Windows** (ventanas de tiempo fijo no solapadas):
En `flink_analytics_job.py`, todos los eventos entre `T` y `T+60s` se agregan y emiten al cerrar la ventana. El watermark de 10 segundos tolera mensajes tardíos: Flink espera hasta 10s de retraso antes de declarar cerrada una ventana.

**Infraestructura Flink en Docker**:
- `jobmanager`: orquestador (REST API en `:8081`, UI web). Distribuye slots de ejecución.
- `taskmanager`: worker con 2 task slots. Ejecuta los operadores de los jobs.
- El `Dockerfile.jobmanager` personalizado pre-instala Python 3, el JAR `flink-sql-connector-kafka`, y extrae `pyflink.zip` en el classpath para que las UDFs Python sean accesibles desde el TaskManager.

**Nota de limitación**: El conector FileSystem de Flink para S3 requería JARs de Hadoop (`hadoop-aws`, `aws-java-sdk`) que producían conflictos de classpath con Flink 1.18 + Java 17. El cold path se reemplazó por un proceso Python independiente (`kafka_to_rustfs.py`), obteniendo el mismo resultado funcional sin dependencias de Hadoop.

---

### InfluxDB 2.x

Base de datos de series temporales (TSDB) optimizada para escrituras de alta frecuencia con timestamps. Diferencias clave respecto a una BD relacional:

- **Modelo columnar comprimido**: almacena campos numéricos con compresión delta + Gorilla (float), reduciendo el espacio hasta 10×.
- **Tags vs Fields**: los `tags` son strings indexados (usados en filtros frecuentes, como `device_id`); los `fields` son valores numéricos no indexados. En `machine_stats`: `device_id` es tag, `avg_temp_c`, `max_temp_c`, `count`, `alert` son fields.
- **Line Protocol**: formato de escritura en texto plano eficiente: `measurement,tag=val field=val timestamp_ns`.
- **Lenguaje Flux**: DSL funcional propio de InfluxDB 2.x para consultas. Más expresivo que InfluxQL: permite `pivot()`, `join()`, funciones de ventana y agregaciones complejas. En este proyecto Flink escribe vía HTTP Line Protocol usando `urllib.request` (sin dependencias externas en el contenedor Flink).

Organización: bucket `sensores`, org `ilerna`, token `supersecrettoken`. Retención: **7 días** por defecto (variable `INFLUX_RETENTION`, `7d`; `0` = infinita). Se aplica al crear InfluxDB (`DOCKER_INFLUXDB_INIT_RETENTION`) y, en un bucket ya existente, con `pipeline-init` y `pipeline-resume` (`influx bucket update`). Es la parte *hot* de la arquitectura Lambda: el histórico largo vive en RustFS, así que la retención corta no pierde información.

---

### RustFS

Servidor de object storage compatible con la API S3 de Amazon. Almacena los archivos del cold path (NDJSON particionados). Ventajas en este contexto:

- **API S3 estándar**: cualquier librería que soporte S3 (boto3, DuckDB httpfs, AWS CLI) se conecta sin cambios.
- **Despliegue ligero**: binario único en Docker, sin dependencias externas.
- **Particionado Hive**: los archivos se organizan en rutas como `clean/year=2026/month=03/day=11/hour=14/1741693200.json`. Este esquema permite a DuckDB (y herramientas como Spark o Athena) hacer *partition pruning* — leer solo los directorios que coincidan con el filtro de la query, evitando escanear todo el dataset.

El bucket `datalake` se crea automáticamente por `init_pipeline.sh`. Los archivos NDJSON aparecen cada 60 segundos a medida que `kafka_to_rustfs.py` cierra su ventana de acumulación.

---

### DuckDB

Motor SQL analítico embebido (in-process). No requiere servidor: se instancia como librería Python en el mismo proceso de Streamlit o en los notebooks. Rol clave en la Arquitectura Lambda:

- **Extensión `httpfs`**: permite acceder a archivos en S3/RustFS directamente via HTTP sin descargarlos a disco. Configurado con el endpoint interno `rustfs:9000`.
- **`read_json()`**: lectura directa de NDJSON con esquema explícito (`columns = {device_id: 'VARCHAR', ...}`) para evitar inferencia errónea cuando los archivos históricos tienen estructuras ligeramente distintas.
- **`hive_partitioning=true`**: DuckDB detecta automáticamente las columnas de partición (`year`, `month`, `day`, `hour`) a partir de los nombres de directorio y las expone como columnas filtrables.
- **Query federada**: `conn.register("hot", df_influx)` registra un DataFrame pandas como tabla virtual. El `UNION ALL` combina datos de InfluxDB y RustFS en memoria sin copiar datos a ningún sistema externo.

---

### FastAPI + Uvicorn

**FastAPI** es un framework web Python asíncrono basado en ASGI. Características relevantes:

- **Pydantic v2**: validación automática de tipos en los modelos de entrada/salida. Los schemas JSON de los endpoints se generan automáticamente.
- **OpenAPI / Swagger**: documentación interactiva disponible en `/docs` y `/redoc` sin configuración adicional.
- **Async/await**: los handlers son funciones `async def`, permitiendo manejar múltiples requests concurrentes en el mismo proceso sin bloquear el event loop durante las queries a InfluxDB.
- **Lifespan**: un único cliente de InfluxDB compartido se abre y se cierra en el `lifespan` de FastAPI. El modelo IsolationForest se carga desde pickle (`.state/isolation_forest.pkl`, variable `ANOMALY_MODEL_PATH`) al importar el módulo y se mantiene en memoria para predicciones de baja latencia. Versión de la API: 2.1.0.

**Uvicorn** es el servidor ASGI de referencia. Configurado con `--reload` en desarrollo (hot-reload al editar `main.py`) y `--host 0.0.0.0` para aceptar conexiones desde otros contenedores y desde el host en Codespaces.

Endpoints implementados: `GET /health`, `GET /machines/status`, `GET /machines/{id}`, `GET /machines/{id}/predict`, `GET /alerts`, `POST /alerts/grafana`, `GET /alerts/notifications`, `GET /stats`, `POST /model/train`, `GET /model/status`, `POST /model/predict_batch` (hasta 1000 lecturas), `POST /machines/publish` (espera el PUBACK; el mensaje no lleva firma hash-chain y acaba en la DLQ `sensors_invalid`). `device_id` se valida con `^[A-Za-z0-9_-]{1,64}$` (422 si no cumple).

---

### Streamlit

Framework Python para crear aplicaciones web de datos sin HTML/CSS/JS. Cada vez que el usuario interactúa, el script Python se re-ejecuta de arriba a abajo (modelo reactivo). El estado entre ejecuciones se gestiona con `st.session_state`.

El dashboard tiene **9 pestañas**:
1. **Tiempo Real** — gauges con `st.metric`, refresco automático cada 5 s.
2. **Historial** — serie temporal de `avg_temp_c` por `device_id` con Plotly `go.Scatter`.
3. **Alertas** — scatter plot de eventos `alert=1` con `plotly.express.scatter`.
4. **Lambda Query** — DuckDB UNION ALL entre InfluxDB y RustFS, con botón de ejecución manual y botón «Compactar a Parquet ahora».
5. **IA Anomalías** — entrenamiento de IsolationForest vía `POST /model/train`, predictor interactivo con `st.slider`.
6. **Pipeline Health** — 7 tarjetas de servicio (FastAPI, InfluxDB, Flink, RustFS, Prometheus, Grafana, Redpanda), jobs Flink (API Flink REST; FAILED frente a CANCELED, normal tras `flink-restart` o `pipeline-reset`), mensajes y lag por consumer group de cada topic, y la tabla de notificaciones de Grafana (`GET /alerts/notifications`).
7. **Hash Chain** — mensajes verificados/inválidos del DLQ con estadísticas de integridad.
8. **Modelos Avanzados** — Prophet (predicción temporal), RandomForest, CUSUM, K-Means.
9. **Ayuda** — arquitectura del sistema, endpoints, comandos de arranque, tabla de puertos.

**Estructura del código** (`src/05_ui/`): `app.py` es el punto de entrada (página, barra lateral y pestañas),
`settings.py` la configuración, `datasources.py` el acceso a datos (InfluxDB, RustFS/DuckDB, Flink, Kafka) y
`views/` contiene un módulo por pestaña con una función `render()`.

**Auto-refresco**: se hace con `st.fragment(run_every=...)` solo en las pestañas en vivo (Tiempo Real,
Historial, Alertas, Pipeline Health, Hash Chain) y en el estado de servicios. Lambda Query, IA Anomalías y
Modelos Avanzados se ejecutan bajo demanda, así que sus resultados no se pierden al refrescar. Las consultas
a InfluxDB tienen caché de 5 s (`st.cache_data`).

---

### Plotly

Librería de visualización interactiva para Python. Genera gráficas en HTML/JavaScript (Plotly.js) renderizadas en el navegador. En este proyecto se usa `plotly.graph_objects` (API de bajo nivel, máximo control) y `plotly.express` (API de alto nivel, creación rápida). Ventaja sobre Matplotlib: las gráficas son interactivas (zoom, hover, selección de series) sin código adicional, lo que es especialmente útil en Streamlit.

---

### Grafana 12.x

Plataforma de observabilidad open-source. En este proyecto se usan dos dashboards provisioned (cargados automáticamente desde `config/grafana/provisioning/`):

**Telemetría IoT** (`telemetria.json`, uid `ilerna-telemetria`):
- 11 paneles sobre InfluxDB (`machine_stats`) con el datasource `influxdb` en modo Flux.
- Variable `$device` (multiselección) obtenida con `schema.tagValues(bucket: "sensores", tag: "device_id")`;
  los paneles filtran con `contains(value: r.device_id, set: ${device:json})`.
- Las series usan el rango del dashboard (`v.timeRangeStart` / `v.timeRangeStop`) y `v.windowPeriod`; los
  KPIs de "estado actual" usan una ventana fija de 10 min.
- Paneles: KPIs (máquinas con datos, en alerta, temperatura media y máxima, *último dato hace*), temperatura
  media por máquina con zona de umbral a 80 °C, temperatura actual (bar gauge), estado de alerta por máquina
  (state timeline), ventanas en alerta cada 5 min, lecturas procesadas por minuto y tabla de estado.
- Cada punto lleva el **inicio** de la ventana de 1 min, así que "último dato hace" ronda 60–130 s en
  funcionamiento normal.

**Redpanda / Kafka** (`redpanda.json`, uid `ilerna-redpanda`):
- Paneles vía **Infinity plugin** (`yesoreyeram-infinity-datasource`) con `parser: backend`: Grafana hace las
  peticiones desde su contenedor, dentro de la red Docker.
- Brokers activos, estado del cluster y detalle de brokers → Admin API de Redpanda (`redpanda:9644`).
- Mensajes acumulados por topic (`sensors_raw`, `sensors_clean`, `sensors_verified`, `sensors_invalid`) →
  API REST de Redpanda Console (`redpanda-console:8080/api/topics/{topic}/partitions`, campo `waterMarkHigh`).
- Tabla de definición de topics: datos fijos (inline).
- Cada host consultado debe estar en `allowedHosts` del datasource Infinity (`datasources.yml`).

**Alertas** (`config/grafana/provisioning/alerting/`, Unified Alerting): carpeta *ILERNA Smart-Industry*, evaluación cada minuto sobre InfluxDB.
- *Máquina sobrecalentada*: `avg_temp_c` > 80 °C en los últimos 5 min durante 1 min (`for: 1m`).
- *Sin datos de telemetría*: ninguna ventana en `machine_stats` en los últimos 5 min durante 2 min (`for: 2m`).
- Punto de contacto: webhook a `http://workspace:8000/alerts/grafana`. La API guarda las últimas 200 notificaciones en memoria
  (`GET /alerts/notifications`, `?status`, `?limit`; se pierden al reiniciar la API) y cuenta cada una en la métrica
  `api_grafana_alerts_received_total`. Con `ALERT_WEBHOOK_TOKEN` (opcional, desactivado por defecto) el webhook exige
  `Authorization: Bearer`; hay que pasar la variable a `grafana` y `workspace` y descomentar dos líneas de `contact-points.yml`.
- Bucle completo: detección (Flink / Grafana) → notificación (webhook) → visualización (Pipeline Health del dashboard).

**Diagnóstico**: `python tests/check_grafana_panels.py` ejecuta la consulta de cada panel por `/api/ds/query` y
muestra el error real; `python tests/check_grafana_endpoints.py` comprueba los endpoints y campos que usan.

**Provider**: `updateIntervalSeconds: 30` — Grafana recarga los archivos JSON de disco cada 30 segundos. No requiere reinicio para cambios en los dashboards, pero **sí para cambios en datasources** (`datasources.yml` solo se lee al arrancar).

---

### JupyterLab

Entorno de notebooks interactivos. Permite mezclar código Python, visualizaciones Plotly y texto Markdown en un único documento. En este proyecto se usan para exploración ad-hoc y para demostrar el pipeline completo sin necesitar desplegar la UI de Streamlit. El notebook `01_exploracion_datos.ipynb` cubre: hot path (InfluxDB), cold path (RustFS NDJSON + DuckDB), Lambda Query, IsolationForest y verificación de hash-chain. El notebook `02_analisis_calidad.ipynb` cubre análisis de calidad de datos: distribución de unidades, integridad de hash-chain, completitud del cold path y comparación local vs DLQ de Flink.

---

### confluent-kafka (Python)

Cliente oficial de Confluent para la API de Kafka, implementado en C (librdkafka) con bindings Python. Es el cliente de referencia por rendimiento y por soportar todas las funcionalidades de la API Kafka:

- **Productor** (`mqtt_to_redpanda_bridge.py`): `enable.idempotence=True` garantiza entrega exactly-once desde el bridge. La clave Kafka es `device_id`, lo que concentra los mensajes de cada máquina en la misma partición y preserva el orden de llegada por dispositivo.
- **Consumidor** (`kafka_to_rustfs.py`): `group.id` único, `auto.offset.reset=earliest` para no perder mensajes históricos, commit manual de offsets solo tras escritura exitosa en RustFS (semántica at-least-once con idempotencia en RustFS).

---

### influxdb-client (Python)

SDK oficial de InfluxDB 2.x para Python. En `src/api/main.py` y `src/05_ui/datasources.py` se usa para ejecutar queries Flux y recibir los resultados como `pandas.DataFrame` (via `query_data_frame()`). Cada request a la API crea un `InfluxDBClient` efímero que se cierra en el bloque `finally`, evitando conexiones colgadas.

**Nota**: El job Flink de analytics **no usa** esta librería — escribe directamente con `urllib.request` de la stdlib Python para evitar dependencias externas en el entorno Flink (classpath controlado, sin pip). El endpoint es `POST /api/v2/write` con body en formato Line Protocol.

---

### boto3 (cliente S3 para Python)

SDK de AWS para Python. Habla la API S3 estándar, por lo que funciona igual contra RustFS (el servidor actual) usando `endpoint_url` y rutas path-style. En `kafka_to_rustfs.py` se usa para subir archivos NDJSON con `put_object()`. En los notebooks se usa para listar objetos con `list_objects_v2()` y verificar la existencia del bucket con `head_bucket()`. La librería maneja internamente la autenticación por firma HMAC-SHA256 (AWS Signature V4).

---

### pandas

Librería de análisis de datos estructurados en Python. DataFrames bidimensionales con tipos heterogéneos. En este proyecto:
- `influxdb-client` devuelve resultados de Flux como `pd.DataFrame`.
- DuckDB puede registrar DataFrames pandas como tablas virtuales (`conn.register()`).
- Streamlit renderiza tablas directamente desde DataFrames.
- Los notebooks usan pandas para manipulación, agrupación y estadísticas sobre los datos del pipeline.

---

### scikit-learn — IsolationForest

Librería de Machine Learning para Python, referencia en algoritmos clásicos (supervisados y no supervisados). **IsolationForest** es el algoritmo usado para la detección de anomalías:

**Funcionamiento**: construye un ensemble de árboles de decisión aleatorios. En cada árbol, selecciona aleatoriamente un feature y un valor de split. Los puntos anómalos (estadísticamente raros) requieren pocas particiones para ser aislados completamente — su "longitud de camino" en el árbol es corta. Los puntos normales necesitan más splits. El `anomaly_score` normalizado es más negativo cuanto más anómalo es el punto.

**Parámetros usados**:
- `n_estimators=100`: 100 árboles en el ensemble.
- `contamination=0.1`: se asume que el 10% de los datos de entrenamiento son anómalos. Esto calibra el umbral de decisión.
- `random_state=42`: reproducibilidad del modelo.

**Flujo en este proyecto**:
1. `POST /model/train?range_minutes=60` — lee histórico de InfluxDB, entrena un modelo por máquina (con al menos 30 muestras, `MIN_DEVICE_SAMPLES`) y un modelo global de respaldo, y serializa a `.state/isolation_forest.pkl` (`ANOMALY_MODEL_PATH`).
2. `GET /machines/{id}/predict?temperature_c=X` — elige el modelo de la máquina (o el global si no existe; lo indica `model_used`), calcula `score_samples([[X]])`, normaliza a `failure_prob ∈ [0,1]`, devuelve `is_anomaly` + `interpretation`.

**Diferencia con la detección Edge de Flink**: Flink detecta `avg_temp_c > 80°C` (regla fija, determinista, milisegundos). IsolationForest detecta comportamiento estadísticamente raro para cada máquina, sin umbral fijo, aprendiendo del histórico real.

---

### Docker + Docker Compose

Docker encapsula cada servicio en un contenedor con sus dependencias, garantizando reproducibilidad independientemente del sistema operativo del host. Docker Compose orquesta los múltiples contenedores del stack, definiendo redes, volúmenes, healthchecks y orden de arranque.

Red interna `ilerna_ia_big_data`: todos los servicios se comunican por nombre de hostname (`mosquitto`, `redpanda`, `influxdb`, `rustfs`, `jobmanager`, `workspace`). Los puertos externos en rango `10000+` evitan conflictos con servicios del host en Codespaces.

Volúmenes nombrados para persistencia: `redpanda-data`, `influxdb-data`, `rustfs-data`, `grafana-data`, `prometheus-data` y `flink-checkpoints` (checkpoints de Flink, montado en `/opt/flink/checkpoints` del jobmanager y el taskmanager). Los datos sobreviven a reinicios de contenedores pero se pierden con `docker volume prune`.

Healthchecks: cada servicio crítico tiene un `healthcheck` configurado. Docker Compose usa `depends_on: condition: service_healthy` para arrancar servicios en el orden correcto (por ejemplo, Flink espera a que Redpanda esté healthy antes de lanzar jobs).

---

### GitHub Codespaces / DevContainers

GitHub Codespaces proporciona una máquina virtual en la nube (2 cores / 8 GB RAM en plan gratuito) con VS Code en el navegador. El entorno se define completamente en `.devcontainer/devcontainer.json`:

- `"initializeCommand": "sh .devcontainer/init_env.sh"` — crea o completa `.devcontainer/.env` antes de arrancar los contenedores.
- `"postStartCommand"` — ejecuta `.devcontainer/start.sh` (levanta todos los contenedores Docker) y, si el pipeline ya estaba inicializado (`.state/pipeline_inicializado`), lanza `resume_pipeline.sh` en segundo plano (log en `.state/reanudar.log`).
- `"forwardPorts"`: declara explícitamente qué puertos exponer, con visibilidad pública o privada.
- `"features"`: instala herramientas adicionales (Docker-in-Docker) sin modificar la imagen base.

La especificación DevContainers es un estándar abierto (también soportado por VS Code local con Docker Desktop), lo que hace el entorno reproducible en cualquier máquina, no solo en Codespaces.

**Limitación de recursos**: con 2 cores y 8 GB RAM compartidos entre todos los servicios (jobmanager 560 MB, taskmanager 400 MB, redpanda 300 MB, influxdb 400 MB, workspace 2 GB+, grafana, rustfs...), la memoria es el recurso crítico. Los 3 jobs PyFlink lanzan procesos Python UDF adicionales al ejecutarse. Si el sistema queda sin memoria, el OOM killer puede terminar el TaskManager. La solución es ejecutar `flink-restart` (alias definido por `init_pipeline.sh`) para relanzar los jobs tras el reinicio automático del TaskManager.

---

### SHA256 Hash-Chaining

No es una librería externa: usa `hashlib` de la stdlib Python. La cadena de hashes funciona de forma similar a la estructura de bloques en blockchain:

```
hash_0 = "0" × 64  (génesis)
hash_1 = SHA256(json(msg_1, sort_keys=True) + hash_0)
hash_2 = SHA256(json(msg_2, sort_keys=True) + hash_1)
hash_n = SHA256(json(msg_n, sort_keys=True) + hash_{n-1})
```

Si cualquier mensaje intermedio se modifica, su hash recalculado difiere del que declaró, y todos los mensajes posteriores fallan la verificación de `prev_hash`. El campo `prev_hash` en cada mensaje es el `hash` del mensaje anterior de la **misma máquina** (cadena independiente por `device_id`). El verifier Flink mantiene el último hash válido en `ValueState` keyed por `device_id`.

---

## Notas de configuración para Codespaces

**Red interna Docker**: Los servicios se comunican entre sí por nombre de servicio:
- `mosquitto:1883`, `redpanda:29092`, `influxdb:8086`, `rustfs:9000`, `jobmanager:8081`

**Acceso externo desde el host/Codespaces**: Puertos mapeados al rango `10000+` para evitar conflictos:
- Los scripts Python ejecutados en el `workspace` deben usar `localhost:<PUERTO_EXTERNO>`
- Los jobs Flink ejecutados en el contenedor `jobmanager` deben usar los nombres internos

**Autodetección de puertos en Codespaces**: Configurado `"autoForwardPorts": false` en `devcontainer.json`. Solo se exponen los puertos declarados explícitamente en `forwardPorts`.

**Persistencia de datos**: Volúmenes Docker nombrados para Redpanda, InfluxDB, RustFS, Grafana, Prometheus y los checkpoints de Flink (`flink-checkpoints`). Los datos sobreviven reinicios de contenedores pero se pierden si se ejecuta `docker volume prune`.

**Flink y Python**: El contenedor `flink:1.18.1-java17` necesita Python 3 y el JAR Kafka SQL Connector para ejecutar jobs PyFlink. `Dockerfile.jobmanager` pre-instala ambos, además de extraer `pyflink.zip` para que los UDFs Python puedan ejecutarse desde el TaskManager.

**Cold path (Python)**: `kafka_to_rustfs.py` se ejecuta como proceso Python independiente (no Flink). Arranca automáticamente con `init_pipeline.sh`. Escribe un archivo NDJSON cada 60 segundos en `s3://datalake/clean/year=.../month=.../day=.../hour=.../`. La **capa batch** (`compact`, `compact_to_parquet.py`) reescribe esos NDJSON como Parquet por día en `s3://datalake/parquet/year=.../month=.../day=.../`.

**Robustez y métricas del cold path y la ingesta**: el bridge reintenta el `produce` ante `BufferError` (`PRODUCE_RETRIES`, 5 por defecto) y rechaza lecturas con NaN o infinito. El writer confirma los offsets tras el flush final al apagarse, aplica backoff exponencial (2 a 60 s) cuando RustFS falla y pausa el consumo si el buffer supera `WRITER_MAX_BUFFER` (50000 registros). El verificador de hash envía el JSON inválido a la DLQ en lugar de caer y el job de analytics reintenta 3 veces la escritura en InfluxDB. El bridge expone métricas Prometheus en `:9101` (`iot_bridge_messages_received_total`, `iot_bridge_messages_forwarded_total`, `iot_bridge_messages_invalid_total{reason}`, `iot_bridge_errors_total`, `iot_bridge_produce_retries_total`) y el writer en `:9102` (`iot_writer_records_consumed_total`, `iot_writer_files_written_total`, `iot_writer_bytes_written_total`, `iot_writer_flush_errors_total`, `iot_writer_buffer_records`, `iot_writer_last_flush_timestamp_seconds`); `METRICS_PORT=0` las desactiva.

**Inicialización, parada y reanudación**: `source .devcontainer/init_pipeline.sh` es la inicialización de la *primera vez* (recrea topics, crea el bucket, lanza los 3 jobs Flink con checkpoints cada 30 s y `writer`, y marca `.state/pipeline_inicializado`). Si el pipeline ya estaba inicializado no purga nada por sorpresa: ofrece reanudar. Al parar y reanudar el Codespace los contenedores y los volúmenes (incluido `flink-checkpoints`) persisten, pero los procesos Python mueren; `pipeline-resume` (`resume_pipeline.sh`, lo lanza solo `postStartCommand`) relanza cada job desde su último checkpoint (offsets Kafka + estado del hash verifier) y los procesos registrados en `.state/procesos` (`bridge`, `writer`) sin borrar datos. `pipeline-status` (`estado_pipeline.sh`) muestra el panel de estado y `pipeline-reset` es el único camino destructivo (topics, checkpoints y cadena; pide escribir `SI`). `.state/` (ignorada por git) guarda además la cadena de hashes del simulador (`sim_chain_state.json`, variable `SIM_CHAIN_STATE`). Los sinks Kafka de Flink son *at-least-once*: tras restaurar pueden verse mensajes duplicados.

**Grafana dashboards**: Provisioned automáticamente desde `config/grafana/provisioning/`. Las queries Flux usan rangos literales (`-3h`) en lugar de variables de Grafana (`v.timeRangeStart`) que no se inyectan en dashboards provisioned.

---

## Aportaciones Avanzadas (resumen técnico)

| ID | Nombre                     | Archivos clave                                               | Descripción técnica                                                                                  |
|----|----------------------------|--------------------------------------------------------------|------------------------------------------------------------------------------------------------------|
| A1 | Hash-Chain SHA256          | `sensor_simulator.py`, `flink_hash_verifier_job.py`, `src/processing/hash_chain.py` | El simulador encadena mensajes con SHA256 (prev_hash→hash). Flink verifica la cadena con `ValueState` keyed por device_id. Mensajes íntegros → `sensors_verified`, tampered → `sensors_invalid`. |
| A2 | Lambda Architecture JSON   | `src/03_storage/kafka_to_rustfs.py`, `src/05_ui/views/lambda_query.py` | Cold path: proceso Python consume `sensors_clean` y escribe NDJSON con particionado Hive en RustFS. DuckDB en Streamlit consulta ambos paths con `UNION ALL`. Ventana de escritura: 60 segundos. La capa batch `compact_to_parquet.py` (alias `compact`, o botón en Lambda Query) convierte el NDJSON en Parquet por día; `--prune-older-than N` poda opcionalmente el NDJSON ya compactado. InfluxDB (hot) retiene solo 7 días (`INFLUX_RETENTION`); el histórico largo vive en RustFS. |
| A3 | IsolationForest ML         | `src/api/main.py` (FastAPI), `src/05_ui/views/ai_anomalies.py` | Singleton `AnomalyDetector` con `IsolationForest(contamination=0.1)`. Entrena con histórico de InfluxDB. Devuelve `is_anomaly`, `failure_prob ∈ [0,1]`, `interpretation`. Un modelo por máquina (≥30 muestras) con modelo global de respaldo; pickle persistence en `.state/isolation_forest.pkl`; `POST /model/predict_batch` para lotes. |
