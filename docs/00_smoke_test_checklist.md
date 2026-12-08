# Smoke Test / Checklist — ILERNA Smart-Industry PAC DES

Valida que el entorno Docker y el pipeline de datos están **levantados y funcionales**.
Completa en orden: primero infraestructura, luego pipeline.

> **Puertos externos** (los que usa el host/Codespaces):
> MQTT=11883 · Kafka=19092 · Redpanda Console=18080 · Flink UI=18081
> InfluxDB=18086 · RustFS S3=19000 · RustFS UI=19001 · S3 Web=19002 · Grafana=13000
> Prometheus=19090 · FastAPI=8000 · Streamlit=8501 · Jupyter=8888 · Documentación (MkDocs)=8001

---

## Fase 0 — Requisitos previos

- [ ] Estoy dentro del Codespace (terminal integrada de VS Code).
- [ ] El script `start.sh` ha terminado mostrando `Infraestructura lista` (postStartCommand automático).
- [ ] He ejecutado `source .devcontainer/init_pipeline.sh` y muestra `Pipeline listo`.
- [ ] Existe `.devcontainer/docker-compose.yml`.
- [ ] Existe `.devcontainer/.env` (lo crea solo `init_env.sh` desde `.env.example` al abrir el Codespace).
- [ ] Existe `config/mosquitto.conf` con `listener 1883 0.0.0.0` y `allow_anonymous true`.

---

## Fase 1 — Estado de contenedores Docker

```bash
docker ps --filter "label=com.docker.compose.project" \
  --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
```

Comprobar que están **Up** (healthy donde aplica):

- [ ] `mosquitto` — Up
- [ ] `redpanda` — Up, **healthy**
- [ ] `redpanda-console` — Up
- [ ] `jobmanager` — Up, **healthy**
- [ ] `taskmanager` — Up
- [ ] `influxdb` — Up, **healthy**
- [ ] `rustfs` (RustFS) — Up (sin healthcheck: es normal que no ponga *healthy*)
- [ ] `s3-web` (cliente web S3) — Up (lo lanza `init_pipeline.sh`; opcional)
- [ ] `grafana` — Up
- [ ] `prometheus` — Up (métricas; UI en 19090)

`dps` muestra lo mismo de forma más corta (todos los servicios del compose del Codespace).

Si alguno está `Exited` o `unhealthy`:
```bash
docker logs $(docker ps -qf "label=com.docker.compose.service=<SERVICIO>") --tail=50
```

---

## Fase 2 — Test automático de conectividad

```bash
bash tests/test_connectivity.sh
```

- [ ] Todos los checks Docker Health pasan ✅
- [ ] Todos los checks HTTP pasan ✅
- [ ] Todos los checks TCP pasan ✅
- [ ] Salida final: `Todos los checks pasaron (N/N)`

---

## Fase 3 — Verificación de UIs (navegador)

En Codespaces: pestaña **Ports** → abrir cada puerto en el navegador.

- [ ] **Redpanda Console** (18080) — se carga la lista de tópicos
- [ ] **Flink UI** (18081) — se ve el Overview y al menos 1 TaskManager registrado
- [ ] **InfluxDB** (18086) — pantalla de login, entrar con `admin` / `Ilerna_Programaci0n`
- [ ] **RustFS Console** (19001) — pantalla de login, `admin` / `Ilerna_Programaci0n`. En Codespaces el login
      puede fallar (`SignatureDoesNotMatch` por el proxy de puertos): no es bloqueante.
- [ ] **S3 Web** (19002) — se ve el bucket `datalake` (solo lectura). Si no carga: `s3-web status`
- [ ] **Grafana** (13000) — entra sin login (acceso anónimo; admin: `admin` / `Ilerna_Programaci0n`).
      Dashboards *Telemetría IoT* y *Redpanda / Kafka* con datos. Si algún panel falla:
      `python tests/check_grafana_panels.py`
- [ ] **Grafana → dashboard *Salud del pipeline*** (datasource Prometheus) — paneles con datos de Redpanda, Flink,
      InfluxDB y Grafana (los de la API solo con `api` arrancado y los de la fila *Ingesta y cold path*
      solo con `bridge` y `writer` en marcha)
- [ ] **Grafana → Alerting → Alert rules** — en la carpeta *ILERNA Smart-Industry* están las reglas *Máquina sobrecalentada* y
      *Sin datos de telemetría* (provisionadas desde `config/grafana/provisioning/alerting/`); en *Contact points*, el webhook
      *FastAPI webhook*
- [ ] **Prometheus** (19090) — `/targets` con los targets en `UP`. Desde la terminal: `prom-targets`
      (columna `up`/`down`, job y error si lo hay). Los targets `fastapi`, `bridge` (:9101) y `writer` (:9102) estarán `down` mientras no estén en marcha `api`, `bridge` y `writer`
- [ ] **Documentación** (8001) — tras lanzar `docs` se carga esta web con recarga automática
      (es un proceso del workspace, no un contenedor; sin `docs` el puerto no responde)

---

## Fase 4 — MQTT (Mosquitto)

### Instalar clientes CLI (una vez)
```bash
sudo apt-get update && sudo apt-get install -y mosquitto-clients
```

### 4.1 — Publish / Subscribe round-trip básico
Terminal A (suscriptor):
```bash
mosquitto_sub -h mosquitto -p 1883 -t "sensors/telemetry" -v
```

Terminal B (publicador — mensaje válido en Celsius):
```bash
mosquitto_pub -h mosquitto -p 1883 -t "sensors/telemetry" \
  -m '{"device_id":"machine-001","temperature":75.0,"unit":"C","ts":"2026-01-01T00:00:00Z"}'
```

- [ ] En terminal A aparece el JSON publicado ✅

### 4.2 — Mensaje válido en Fahrenheit
```bash
mosquitto_pub -h mosquitto -p 1883 -t "sensors/telemetry" \
  -m '{"device_id":"machine-002","temperature":167.0,"unit":"F","ts":"2026-01-01T00:01:00Z"}'
```

- [ ] Mensaje aparece en suscriptor ✅
- [ ] Bridge lo acepta y publica en `sensors_raw` (ver logs del bridge) ✅

### 4.3 — Mensaje válido en Kelvin
```bash
mosquitto_pub -h mosquitto -p 1883 -t "sensors/telemetry" \
  -m '{"device_id":"machine-003","temperature":348.15,"unit":"K","ts":"2026-01-01T00:02:00Z"}'
```

- [ ] Mensaje aparece en suscriptor ✅
- [ ] Bridge lo acepta y publica en `sensors_raw` ✅

### 4.4 — Mensaje con campo faltante (debe ser rechazado por el bridge)
```bash
mosquitto_pub -h mosquitto -p 1883 -t "sensors/telemetry" \
  -m '{"device_id":"machine-001","temperature":75.0,"ts":"2026-01-01T00:03:00Z"}'
```

- [ ] El bridge muestra `WARNING Mensaje rechazado` (falta campo `unit`) ✅
- [ ] El mensaje NO llega a `sensors_raw` ✅

### 4.5 — JSON malformado (debe ser rechazado por el bridge)
```bash
mosquitto_pub -h mosquitto -p 1883 -t "sensors/telemetry" \
  -m 'esto no es json'
```

- [ ] El bridge muestra `WARNING` o error de parseo ✅
- [ ] El mensaje NO llega a `sensors_raw` ✅

### 4.6 — Unidad inválida (debe ser rechazado por el bridge)
```bash
mosquitto_pub -h mosquitto -p 1883 -t "sensors/telemetry" \
  -m '{"device_id":"machine-001","temperature":75.0,"unit":"X","ts":"2026-01-01T00:04:00Z"}'
```

- [ ] El bridge rechaza el mensaje (unit no está en {C,F,K}) ✅

---

## Fase 5 — Redpanda / Kafka

### Crear tópicos del pipeline
```bash
RP=$(docker ps -qf "label=com.docker.compose.service=redpanda")
docker exec $RP rpk topic create sensors_raw      -p 1 -r 1
docker exec $RP rpk topic create sensors_clean    -p 1 -r 1
docker exec $RP rpk topic create sensors_invalid  -p 1 -r 1
docker exec $RP rpk topic create sensors_verified -p 1 -r 1
```

- [ ] `sensors_raw` creado (o ya existe) ✅
- [ ] `sensors_clean` creado (o ya existe) ✅
- [ ] `sensors_invalid` creado (o ya existe) ✅  ← DLQ normalización
- [ ] `sensors_verified` creado (o ya existe) ✅  ← Hash-Chain verificado

### Verificar tópicos existentes
```bash
docker exec $RP rpk topic list
```

- [ ] `sensors_raw` en la lista ✅
- [ ] `sensors_clean` en la lista ✅

### Produce → Consume en sensors_raw
```bash
echo '{"device_id":"machine-test","temperature":176.0,"unit":"F","ts":"2026-01-01T00:00:00Z"}' | \
  docker exec -i $RP rpk topic produce sensors_raw

docker exec $RP rpk topic consume sensors_raw -n 1
```

- [ ] El JSON aparece en el consume ✅

---

## Fase 6 — Flink (preparación)

### Verificar TaskManager registrado
```bash
curl -s http://jobmanager:8081/taskmanagers | python3 -m json.tool | grep -i "id\|slots"
```

- [ ] Aparece al menos 1 TaskManager con slots disponibles ✅

### Verificar JARs Kafka
```bash
JM=$(docker ps -qf "label=com.docker.compose.service=jobmanager")
TM=$(docker ps -qf "label=com.docker.compose.service=taskmanager")

# JAR Kafka en jobmanager y taskmanager
docker exec $JM ls /opt/flink/lib/ | grep kafka
docker exec $TM ls /opt/flink/lib/ | grep kafka

# pyflink.zip extraído (necesario para UDFs Python)
docker exec $JM ls /opt/flink/opt/python/pyflink_pkg/pyflink/bin/
```

- [ ] JAR `flink-sql-connector-kafka-3.1.0-1.18.jar` en `/opt/flink/lib/` (jobmanager y taskmanager) ✅
- [ ] Directorio `pyflink_pkg/pyflink/bin/` existe con `pyflink-udf-runner.sh` ✅

---

## Fase 7 — InfluxDB

### Verificar health
```bash
curl -f http://influxdb:8086/ping && echo "OK"
```

- [ ] Responde `204 No Content` ✅

### Verificar bucket
```bash
curl -s -H "Authorization: Token supersecrettoken" \
  "http://influxdb:8086/api/v2/buckets?org=ilerna" | python3 -m json.tool | grep '"name"'
```

- [ ] Aparece el bucket `sensores` ✅

### Verificar la retención del bucket

```bash
dc exec influxdb influx bucket list --org ilerna --token supersecrettoken
```

- [ ] El bucket `sensores` muestra retención `168h0m0s` (7 días, `INFLUX_RETENTION=7d`; se aplica con `pipeline-init` y `pipeline-resume` también a un bucket ya existente) ✅

---

## Fase 8 — RustFS (S3)

### Verificar health
```bash
curl -f http://rustfs:9000/health && echo "OK"
```

- [ ] Responde `200 OK` ✅

### Crear bucket datalake (si no existe)
```bash
python3 -c "
import boto3
from botocore.config import Config
c = boto3.client('s3', endpoint_url='http://rustfs:9000', aws_access_key_id='admin',
                 aws_secret_access_key='Ilerna_Programaci0n', region_name='us-east-1',
                 config=Config(signature_version='s3v4', s3={'addressing_style': 'path'}))
try:
    c.head_bucket(Bucket='datalake')
    print('Bucket datalake ya existe')
except Exception:
    c.create_bucket(Bucket='datalake')
    print('Bucket datalake creado')
"
```

- [ ] Bucket `datalake` existe ✅

---

## Fase 9 — Test end-to-end del pipeline Python

```bash
python tests/test_flow.py
```

- [ ] MQTT publish/subscribe ✅
- [ ] Redpanda topic creado ✅
- [ ] Redpanda produce ✅
- [ ] Redpanda consume ✅
- [ ] InfluxDB write ✅
- [ ] InfluxDB query ✅
- [ ] RustFS bucket ✅
- [ ] RustFS put object ✅
- [ ] RustFS list objects ✅
- [ ] Grafana health ✅
- [ ] Salida: `Todos los tests pasaron (N/N)` ✅

---

## Fase 10 — Pipeline completo de la práctica

Arranca el pipeline en este orden:

```bash
JM=$(docker ps -qf "label=com.docker.compose.service=jobmanager")

# 1. Simulador con hash-chaining (Terminal 1) — alias: sim
python src/01_ingestion/sensor_simulator.py --machines 5 --fault-rate 0.1

# 2. Bridge MQTT → Redpanda — Hito 1 (Terminal 2) — alias: bridge
python src/01_ingestion/mqtt_to_redpanda_bridge.py

# 3. Flink Hash Verifier — Aportación A1 (lanzar primero, keyed state)
docker exec $JM flink run -py /opt/flink/jobs/flink_hash_verifier_job.py &

# 4. Flink Normalización — Hito 2 (esperar ~15s al job)
docker exec $JM flink run -py /opt/flink/jobs/flink_normalization_job.py &

# 5. Flink Analítica + Alertas — Hito 3
docker exec $JM flink run -py /opt/flink/jobs/flink_analytics_job.py &

# Nota: init_pipeline.sh ya lanzó los 3 jobs (con checkpoints cada 30 s) y writer;
# los pasos 3-5 solo son necesarios si falta algún job. Para relanzarlos sin perder estado: flink-restart / pipeline-resume.
# (kafka_to_rustfs.py ya arrancó automáticamente con init_pipeline.sh)
# Si necesitas relanzarlo: python src/03_storage/kafka_to_rustfs.py &  (alias: writer)

# 6. FastAPI — Hito 4 (Terminal 3) — alias: api
uvicorn src.api.main:app --host 0.0.0.0 --port 8000 --reload

# 7. Dashboard — Hito 4 (Terminal 4) — alias: ui
streamlit run src/05_ui/app.py --server.port 8501
```

### Verificaciones del pipeline activo

- [ ] El bridge muestra mensajes: `↦ machine-XXX | XX.XX C/F/K → sensors_raw`
- [ ] El bridge descarta mensajes corruptos con `WARNING Mensaje rechazado`
- [ ] `pipeline-status` muestra contenedores, 3 jobs RUNNING con su último checkpoint reciente (< 1 min), procesos `bridge` y `writer` vivos y, al final, `Todo en marcha` en «Qué hacer ahora»
- [ ] En Flink UI (18081) → **Jobs** aparecen **3 jobs** en estado RUNNING:
  - [ ] `sensor-hash-chain-verifier` (Aportación A1)
  - [ ] `sensor-normalization` (Hito 2)
  - [ ] `sensor-analytics-tumble-1min` (Hito 3)
- [ ] `kafka_to_rustfs.py` corriendo: `pgrep -f kafka_to_rustfs` devuelve un PID
- [ ] En Redpanda Console (18080) → tópico `sensors_clean` recibe mensajes
- [ ] En Redpanda Console (18080) → tópico `sensors_invalid` (DLQ) recibe mensajes corruptos
- [ ] En Redpanda Console (18080) → tópico `sensors_verified` recibe mensajes con hash íntegro
- [ ] En InfluxDB (18086) → measurement `machine_stats` tiene datos
- [ ] FastAPI `/health` → `{"status":"ok","influxdb":"ok"}`
- [ ] FastAPI `/machines/status` → lista de máquinas con temperatura y flag de alerta
- [ ] Dashboard Streamlit (8501) → gauges de temperatura visibles
- [ ] Dashboard pestaña "Alertas" → detecta máquinas sobre 80°C
- [ ] Dashboard pestaña "Pipeline Health" → 7 tarjetas de servicio en verde (con `api` arrancada), jobs Flink RUNNING y, por topic, mensajes y lag por consumer group (los jobs CANCELED de relanzamientos anteriores son normales; FAILED no)
- [ ] `sim-demo` (misma secuencia con `--seed 42`, ronda cada 0,5 s) genera datos y, tras unos minutos, `machine-004` supera 80 °C de forma recurrente (las demás, solo durante un episodio de anomalía)
- [ ] Alertas de Grafana: con `api` arrancada y `sim-demo` en marcha, la regla *Máquina sobrecalentada* pasa por *Pending* a *Firing* y `curl -s http://localhost:8000/alerts/notifications` devuelve una notificación `firing` (después, `resolved`); la misma notificación aparece en la tabla "Notificaciones de Grafana" de Pipeline Health

---

## Fase 11 — Verificación de Aportaciones Avanzadas

### A1 — Hash-Chain (Seguridad)

```bash
RP=$(docker ps -qf "label=com.docker.compose.service=redpanda")
```

#### Verificar mensajes íntegros en sensors_verified
```bash
docker exec $RP rpk topic consume sensors_verified -n 3 | python3 -m json.tool
```

- [ ] Contiene campos `hash` y `prev_hash` en cada mensaje ✅
- [ ] El `device_id` coincide con el esperado ✅

#### Verificar mensajes con cadena rota en sensors_invalid (DLQ)
```bash
docker exec $RP rpk topic consume sensors_invalid -n 5 | python3 -c "
import sys, json
for line in sys.stdin:
    try:
        msg = json.loads(line)
        print(f'device={msg.get(\"device_id\")} reason={msg.get(\"reason\")}')
    except: pass
"
```

- [ ] Aparecen mensajes con `reason: hash_chain_broken` ✅
- [ ] Aparecen mensajes con `reason` de validación del bridge (`missing_field`, etc.) ✅

#### Simular mensaje con hash manipulado
```bash
# Publicar un mensaje con hash incorrecto para forzar detección
mosquitto_pub -h mosquitto -p 1883 -t "sensors/telemetry" \
  -m '{"device_id":"machine-001","temperature":72.0,"unit":"C","ts":"2026-01-01T12:00:00Z","hash":"aaaaaa","prev_hash":"bbbbbb"}'
```

```bash
# Verificar que llega a sensors_invalid con reason hash_chain_broken
sleep 3
docker exec $RP rpk topic consume sensors_invalid -n 1 | python3 -m json.tool | grep reason
```

- [ ] El mensaje con hash manipulado aparece en `sensors_invalid` ✅
- [ ] El campo `reason` contiene `hash_chain_broken` ✅

#### Contar mensajes por tópico
```bash
for TOPIC in sensors_raw sensors_clean sensors_invalid sensors_verified; do
  COUNT=$(docker exec $RP rpk topic describe $TOPIC -p | grep -oP 'high-watermark:\s*\K\d+' | awk '{s+=$1} END {print s}')
  echo "$TOPIC: $COUNT mensajes"
done
```

- [ ] `sensors_raw` > 0 ✅
- [ ] `sensors_clean` > 0 ✅
- [ ] `sensors_invalid` > 0 (fallos + hash roto) ✅
- [ ] `sensors_verified` > 0 ✅

### A2 — Lambda Architecture (Cold Path NDJSON)

```bash
# Esperar ~60 s para que kafka_to_rustfs.py emita el primer archivo NDJSON
# Verificar objetos en RustFS:
python3 -c "
import boto3
from botocore.config import Config
c = boto3.client('s3', endpoint_url='http://rustfs:9000', aws_access_key_id='admin',
                 aws_secret_access_key='Ilerna_Programaci0n', region_name='us-east-1',
                 config=Config(signature_version='s3v4', s3={'addressing_style': 'path'}))
objs = c.list_objects_v2(Bucket='datalake', Prefix='clean/').get('Contents', [])
print(f'Archivos NDJSON en RustFS: {len(objs)}')
for o in objs[:5]:
    print(' ', o['Key'], f"({o['Size']/1024:.1f} KB)")
"
```

- [ ] Bucket `datalake` contiene objetos bajo `clean/year=.../month=.../day=.../hour=.../` ✅
- [ ] Los archivos tienen extensión `.json` y contienen NDJSON válido ✅
- [ ] En Streamlit pestaña "Lambda Query" → se puede ejecutar la consulta DuckDB ✅

### A2b — Capa batch (compactación a Parquet)

```bash
compact --dry-run                    # muestra qué haría, sin escribir
compact                              # NDJSON → Parquet (todos los días; --day YYYY-MM-DD para uno)
s3 ls s3://datalake/parquet/ --recursive --human-readable
```

- [ ] `compact --dry-run` lista los días a compactar y termina sin errores ✅
- [ ] `compact` escribe `datalake/parquet/year=.../month=.../day=.../data_0.parquet` ✅
- [ ] Repetir `compact` no duplica filas (es idempotente: reescribe la partición del día y elimina duplicados con `SELECT DISTINCT`; imprime una línea `Dedup`) ✅
- [ ] `compact --prune-older-than 30 --dry-run` solo muestra los NDJSON que borraría (con más de 30 días y con su día ya en Parquet) y no borra nada ✅
- [ ] En Streamlit pestaña "Lambda Query" → el botón **Compactar a Parquet ahora** (con «Solo simular» marcado y sin marcar) termina con el mensaje de éxito y, con formato Parquet, la query federada devuelve datos del cold path ✅
- [ ] `compact` escribe primero en `_staging/parquet/<run>/` (fuera de `parquet/`), verifica el recuento de filas y solo entonces reemplaza las particiones antiguas; si falla, el Parquet anterior queda intacto y el código de salida es 1 ✅

### A3 — IsolationForest (Detección de Anomalías ML)

> **El entrenamiento es manual y bajo demanda.**
> El modelo NO se entrena automáticamente al arrancar FastAPI.
> Esto es intencional: el usuario elige la ventana temporal y el parámetro
> de contaminación según el volumen de datos disponible.
> El modelo entrenado se persiste en `.state/isolation_forest.pkl` (variable `ANOMALY_MODEL_PATH`) y se
> carga al importar la API, así que sobrevive a reinicios de FastAPI y a parar/reanudar el Codespace.
> Se entrena un modelo por máquina (si tiene al menos 30 muestras) más un modelo global de respaldo.

**Prerequisito:** el job `flink_analytics_job.py` debe llevar al menos 5 minutos
corriendo para que haya datos en InfluxDB (`machine_stats`).

```bash
# 1. Verificar que hay datos antes de entrenar
curl -s http://localhost:8000/model/status | python3 -m json.tool

# 2. Entrenar el modelo con los últimos 60 minutos de datos
#    contamination=0.1 → asume que ~10% de las lecturas son anómalas
curl -s -X POST "http://localhost:8000/model/train?range_minutes=60&contamination=0.1" \
  | python3 -m json.tool

# Si hay pocos datos (pipeline recién iniciado), usar ventana más corta:
curl -s -X POST "http://localhost:8000/model/train?range_minutes=10&contamination=0.1" \
  | python3 -m json.tool

# 3. Verificar estado del modelo tras el entrenamiento
curl -s http://localhost:8000/model/status | python3 -m json.tool

# 4a. Predecir temperatura NORMAL (70°C)
curl -s "http://localhost:8000/machines/machine-001/predict?temperature_c=70.0" \
  | python3 -m json.tool

# 4b. Predecir temperatura ANÓMALA (95°C)
curl -s "http://localhost:8000/machines/machine-001/predict?temperature_c=95.0" \
  | python3 -m json.tool
```

- [ ] `/model/status` antes de entrenar muestra `"trained": false` ✅
- [ ] `/model/train` responde `{"status": "trained", "samples": N, "stats": {...}}` ✅
- [ ] `/model/status` tras entrenar muestra `"trained": true` con `mean`, `std`, `p5`, `p95`, `device_models` (muestras por máquina) y `"fallback": "global"` ✅
- [ ] `/machines/{id}/predict?temperature_c=70` devuelve `"is_anomaly": false` ✅
- [ ] `/machines/{id}/predict?temperature_c=95` devuelve `"is_anomaly": true` con `interpretation` y `model_used` (la máquina o `global`) ✅
- [ ] `POST /model/predict_batch` con `{"readings":[{"device_id":"machine-001","temperature_c":70}]}` devuelve `results` (con `is_anomaly` y `score`) y `model` ✅
- [ ] Un `device_id` con caracteres no válidos (por ejemplo `a b`) responde 422 ✅
- [ ] En Streamlit pestaña "IA Anomalías" → se puede entrenar y predecir desde la UI ✅

---

## Criterio de aceptación final

Marca solo si **todo lo anterior** está completado:

**Infraestructura base:**
- [ ] Todos los contenedores del compose están Up/healthy (`dps`), incluido `prometheus`
- [ ] Los 3 jobs Flink están RUNNING (`flink-jobs`)
- [ ] `kafka_to_rustfs.py` está corriendo (`pgrep -f kafka_to_rustfs`)

**Pipeline central (Hitos 1-4):**
- [ ] El bridge valida y descarta mensajes corruptos correctamente
- [ ] Los datos fluyen: MQTT → Kafka → Flink → InfluxDB
- [ ] Las alertas se generan cuando `avg_temp_c > 80°C`
- [ ] La API devuelve estado de máquinas en tiempo real
- [ ] El dashboard muestra gauges y series temporales

**Aportaciones avanzadas:**
- [ ] A1 — Hash-Chain: `sensors_verified` recibe mensajes íntegros, `sensors_invalid` detecta cadena rota
- [ ] A2 — Lambda Cold Path: RustFS `datalake/clean/` contiene NDJSON particionado (Hive), DuckDB puede consultarlo con `read_json()`
- [ ] A2b — Capa batch: `compact` genera Parquet en `datalake/parquet/` (también desde el botón de Lambda Query)
- [ ] Retención: el bucket `sensores` de InfluxDB tiene `168h0m0s` (`INFLUX_RETENTION=7d`)
- [ ] Alertas de Grafana: reglas cargadas y notificaciones recibidas en `GET /alerts/notifications` y en Pipeline Health
- [ ] A3 — IsolationForest: modelo entrenado, predicción devuelve `failure_prob` y `interpretation`

---

## Fase 12 — Notebook de exploración de datos

### Abrir Jupyter Lab

```bash
# Alias rápido (disponible tras source .devcontainer/init_pipeline.sh)
nb

# O manualmente:
jupyter lab --ip=0.0.0.0 --port=8888 --no-browser
```

- [ ] Jupyter Lab accesible en puerto 8888 ✅

### Ejecutar el notebook `notebooks/01_exploracion_datos.ipynb`

```bash
# Ejecutar todas las celdas desde línea de comandos
jupyter nbconvert --to notebook --execute notebooks/01_exploracion_datos.ipynb \
  --output notebooks/01_exploracion_datos_executed.ipynb
```

- [ ] Sección 2 — InfluxDB: `df_hot` tiene registros, gráfica de temperatura visible ✅
- [ ] Sección 3 — RustFS: DuckDB conecta a `rustfs:9000` y lee NDJSON sin error ✅
- [ ] Sección 4 — Lambda Query: `df_unified` contiene filas de al menos una fuente ✅
- [ ] Sección 5 — IsolationForest: `/model/train` responde `trained: true` ✅
- [ ] Sección 5 — Predicción 70°C: `is_anomaly: false` ✅
- [ ] Sección 5 — Predicción 95°C: `is_anomaly: true` ✅
- [ ] Sección 6 — Hash Chain: health check FastAPI responde `status: ok` ✅

---

## Fase 13 — Parar y reanudar (Flink con checkpoints)

Con el pipeline en marcha y `sim` generando datos:

```bash
pipeline-status                 # panel: contenedores, jobs + último checkpoint, procesos, topics, qué hacer
pipeline-resume --dry-run       # muestra qué relanzaría, sin tocar nada
pipeline-resume                 # relanza lo que falte desde su último checkpoint (no borra datos)
```

- [ ] `pipeline-status` muestra un checkpoint por job con antigüedad < 1 min (Flink guarda uno cada 30 s en el volumen `flink-checkpoints`)
- [ ] Tras `flink-restart` los 3 jobs vuelven a RUNNING y `sensors_verified` sigue creciendo (la cadena de hashes no se rompe)
- [ ] Tras parar y reanudar el Codespace, `postStartCommand` reanuda solo (log en `.state/reanudar.log`) y `pipeline-status` lo confirma
- [ ] `pipeline-stop bridge` detiene el bridge y `pipeline-resume` lo vuelve a lanzar sin duplicarlo
- [ ] `.state/sim_chain_state.json` existe (cadena de hashes del simulador; `.state/` la ignora git)
- [ ] (Solo si quieres empezar de cero) `pipeline-reset` pide escribir `SI`, borra topics, checkpoints y cadena y relanza los 3 jobs

---

## Apéndice — Comandos de recuperación

```bash
# Reiniciar los contenedores del Codespace (dc = docker compose del proyecto de Codespaces)
dc restart            # todos   ·   dc restart grafana   → solo uno
dps                   # estado (equivale a docker compose ps)
# Si hay que recrearlos: Ctrl+Shift+P → "Codespaces: Rebuild Container".
# NO usar "docker compose -f .devcontainer/docker-compose.yml up -d": crea un SEGUNDO
# proyecto (nombre distinto al de Codespaces) y choca con los puertos.

# Panel de estado, reanudar sin borrar datos, o reiniciar de cero (DESTRUCTIVO, pide SI)
pipeline-status
pipeline-resume
pipeline-reset

# Estado de los targets de Prometheus y recursos de los contenedores
prom-targets
stack-resources

# Ver logs de un servicio
docker logs $(docker ps -qf "label=com.docker.compose.service=jobmanager") --tail=100 -f

# Listar todos los tópicos Kafka
docker exec $(docker ps -qf "label=com.docker.compose.service=redpanda") rpk topic list

# Ver jobs Flink activos
curl -s http://jobmanager:8081/jobs | python3 -m json.tool

# Cancelar un job Flink
curl -X PATCH http://jobmanager:8081/jobs/<JOB_ID>?mode=cancel

# Reiniciar solo el simulador con más fallos
python src/01_ingestion/sensor_simulator.py --machines 5 --fault-rate 0.3 --interval 1
```
