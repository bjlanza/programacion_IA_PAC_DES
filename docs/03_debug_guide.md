# Guía de Debug del Pipeline

Comandos y procedimientos para diagnosticar el estado del pipeline en GitHub Codespaces.

---

## Scripts de verificación

```bash
# Verificación rápida del pipeline completo
bash tests/verify_pipeline.sh

# Verificación detallada de bases de datos + Grafana
python tests/test_databases.py

# Test de integración end-to-end (conectividad de servicios)
python tests/test_flow.py
```

---

## 1. Flink Jobs

### Ver jobs activos (resumen)
```bash
flink-jobs
```
Debe mostrar exactamente **3 jobs RUNNING**:
| Job | Descripción |
|-----|-------------|
| `sensor-normalization-dlq` | flink_normalization_job |
| `sensor-analytics-tumble-1min` | flink_analytics_job |
| `sensor-hash-chain-verifier` | flink_hash_verifier_job |

> El cold path (RustFS) lo gestiona **`kafka_to_rustfs.py`** (proceso Python), no Flink.

### Ver todos los jobs (incluye FAILED/CANCELED)
```bash
flink-jobs --all
```

> **FAILED vs CANCELED.** `FAILED` indica un error real (mira `flink-logs`). `CANCELED` es normal tras `flink-restart` o
> `pipeline-reset`: los jobs antiguos quedan cancelados y se lanzan otros nuevos. La pestaña **Pipeline Health** del dashboard
> los cuenta por separado.

### Ver jobs con nombre y estado (filtra terminados)
```bash
curl -s http://jobmanager:8081/jobs/overview | python3 -c "
import sys,json
for j in json.load(sys.stdin)['jobs']:
    print(j['jid'][:8], j['state'], j['name'][:60])
"
```

### Ver excepciones de un job
```bash
curl -s http://jobmanager:8081/jobs/<JOB_ID>/exceptions | python3 -m json.tool
```

### Ver logs de lanzamiento de un job
```bash
docker exec $(_jm) cat /tmp/flink_analytics_job.log
docker exec $(_jm) cat /tmp/flink_normalization_job.log
docker exec $(_jm) cat /tmp/flink_hash_verifier_job.log
```

### Lanzar un job directamente (modo interactivo, muestra errores)
```bash
docker exec $(_jm) flink run -py /opt/flink/jobs/flink_normalization_job.py
```

### Relanzar todos los jobs
```bash
flink-restart     # cancela y relanza restaurando el último checkpoint de cada job
```

### Reanudar tras parar el Codespace (problemas)

`pipeline-resume` relanza los jobs desde su último checkpoint sin borrar datos; el progreso queda en `.state/reanudar.log` y `pipeline-status` resume todo.

```bash
pipeline-status                      # jobs, último checkpoint, procesos, lag
tail -n 40 .state/reanudar.log      # qué hizo la reanudación automática
docker exec $(_jm) ls /opt/flink/checkpoints/hash_verifier   # ¿hay checkpoints?
```

| Síntoma | Causa y solución |
|---|---|
| `pipeline-resume` dice "arrancado de cero (sin checkpoint)" | El Codespace se paró antes del primer checkpoint (30 s) o se borró el volumen `flink-checkpoints`. El hash verifier relee `sensors_raw` desde el principio: habrá duplicados, pero la cadena sigue siendo válida. |
| Un job pasa a `FAILED` justo tras restaurar | El checkpoint no es compatible (se cambió el código/SQL del job) o está corrupto. Mira `docker exec $(_jm) cat /tmp/flink_<job>.log`. Solución: `pipeline-reset` (borra checkpoints y topics y empieza de cero). |
| Todo va al DLQ (`sensors_invalid`) tras reanudar | La cadena del simulador y el estado del verifier se desincronizaron (p. ej. se perdieron mensajes MQTT sin pasar por el bridge). Solución: `pipeline-reset`. |
| Hay duplicados tras reanudar | Esperado: los sinks Kafka son *at-least-once* y se reprocesa lo posterior al último checkpoint. |

### Cancelar un job por ID
```bash
curl -s -X PATCH 'http://jobmanager:8081/jobs/<JOB_ID>?mode=cancel'
```

### Ver logs del JobManager
```bash
docker logs $(_jm) --tail 100
```

### Ver logs del TaskManager (errores de ejecución Python)
```bash
docker logs $(docker ps -qf 'label=com.docker.compose.service=taskmanager') 2>&1 | grep -i "error\|exception\|ALERTA\|machine-" | tail -30
```

> **Nota**: Los contadores "Records Received: 0" en la UI de Flink son un bug de métricas de PyFlink con el runner Beam — no reflejan la realidad. Verifica el flujo real leyendo los topics.

---

## 2. Redpanda (Kafka)

### Contar mensajes por topic
```bash
for TOPIC in sensors_raw sensors_clean sensors_invalid sensors_verified; do
  COUNT=$(docker exec $(_rp) rpk topic describe $TOPIC --print-partitions \
    | awk 'NR>1 && /^[0-9]/{sum+=$NF} END{print sum+0}')
  echo "$TOPIC: $COUNT mensajes"
done
```

### Consumir mensajes de un topic (últimos N)
```bash
docker exec $(_rp) rpk topic consume sensors_clean --num 3
```

### Consumir desde el offset más reciente (datos en tiempo real)
```bash
docker exec $(_rp) rpk topic consume sensors_clean --offset end --num 5
```

### Ver offsets (watermarks) de todos los topics
```bash
docker exec $(_rp) rpk topic describe sensors_raw --print-partitions
docker exec $(_rp) rpk topic describe sensors_clean --print-partitions
```

---

## 3. InfluxDB

### Verificar datos recientes (últimos 30 min)
```bash
curl -s -X POST 'http://influxdb:8086/api/v2/query?org=ilerna' \
  -H 'Authorization: Token supersecrettoken' \
  -H 'Content-Type: application/vnd.flux' \
  --data-raw 'from(bucket:"sensores") |> range(start: -30m) |> filter(fn:(r) => r._measurement == "machine_stats") |> last()' \
  | grep -E "device_id|_value|_time" | head -20
```

### Si no hay datos en 30 min, ampliar a 3 horas
```bash
curl -s -X POST 'http://influxdb:8086/api/v2/query?org=ilerna' \
  -H 'Authorization: Token supersecrettoken' \
  -H 'Content-Type: application/vnd.flux' \
  --data-raw 'from(bucket:"sensores") |> range(start: -3h) |> filter(fn:(r) => r._measurement == "machine_stats") |> group() |> last() |> keep(columns: ["_time"])' \
  | grep _time
```

> Si los datos están en las últimas 3h pero no en los últimos 30 min, los jobs Flink estuvieron caídos y acaban de reiniciarse. Hay que esperar ~1 min a que la ventana Tumble cierre.

### Contar registros por máquina
```bash
curl -s -X POST 'http://influxdb:8086/api/v2/query?org=ilerna' \
  -H 'Authorization: Token supersecrettoken' \
  -H 'Content-Type: application/vnd.flux' \
  --data-raw 'from(bucket:"sensores") |> range(start: -1h) |> filter(fn:(r) => r._measurement == "machine_stats") |> count()' \
  | grep _value | head -10
```

---

### Comprobar la retención del bucket (INFLUX_RETENTION)
```bash
dc exec influxdb influx bucket list --org ilerna --token supersecrettoken
# El bucket "sensores" debe mostrar 168h0m0s (7 días). Se reaplica con pipeline-init / pipeline-resume.
```

## 4. RustFS (Cold Path)

### Ver archivos en el datalake
```bash
python3 -c "
import boto3
from botocore.config import Config
c = boto3.client('s3', endpoint_url='http://rustfs:9000', aws_access_key_id='admin',
                 aws_secret_access_key='Ilerna_Programaci0n', region_name='us-east-1',
                 config=Config(signature_version='s3v4', s3={'addressing_style': 'path'}))
objs = c.list_objects_v2(Bucket='datalake').get('Contents', [])
print(f'Total: {len(objs)} objetos')
for o in objs[:10]:
    print(f"  {o['Key']}  ({o['Size']/1024:.1f} KB)")
"
```

### RustFS writer (cold path)

El cold path usa `kafka_to_rustfs.py` — arranca automáticamente con `init_pipeline.sh`.
Si no está corriendo:

```bash
pgrep -f kafka_to_rustfs || writer &
cat /tmp/writer.log   # ver log
```

Escribe un archivo JSON cada 60 segundos en:
`s3://datalake/clean/year=YYYY/month=MM/day=DD/hour=HH/<timestamp>.json`

Si RustFS falla, el writer reintenta con backoff exponencial (2 a 60 s) y pausa el consumo cuando el buffer supera `WRITER_MAX_BUFFER` (50000 registros). Sus métricas están en `curl -s http://localhost:9102/metrics | grep iot_writer` (`flush_errors_total`, `buffer_records`, `last_flush_timestamp_seconds`) y las del bridge en `:9101` (`iot_bridge_*`); `METRICS_PORT=0` las desactiva. En Grafana, la fila "Ingesta y cold path" del dashboard "Salud del pipeline" las muestra.

---

## 5. Grafana

### Verificar datasource InfluxDB
```bash
curl -s 'http://admin:Ilerna_Programaci0n@grafana:3000/api/datasources/uid/influxdb/health'
# Debe devolver: {"status":"OK","message":"datasource is working. 3 buckets found"}
```

### Verificar que Grafana puede ejecutar queries
```bash
curl -s -X POST 'http://admin:Ilerna_Programaci0n@grafana:3000/api/ds/query' \
  -H 'Content-Type: application/json' \
  -d '{
    "queries": [{
      "refId": "A",
      "datasource": {"uid": "influxdb"},
      "query": "from(bucket:\"sensores\") |> range(start: -30m) |> filter(fn:(r) => r._measurement == \"machine_stats\") |> last()"
    }],
    "from": "now-30m",
    "to": "now"
  }' | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['results']['A'].get('status'), len(d['results']['A'].get('frames',[])))"
# Debe devolver: 200 <N_frames>
```

### Ver logs de errores de Grafana
```bash
docker logs $(docker ps -qf 'label=com.docker.compose.service=grafana') 2>&1 | grep -i "error\|400\|influx" | tail -20
```

### El dashboard muestra "No data" aunque InfluxDB tenga datos

Causas más comunes:
1. **Datos fuera del rango de tiempo** — El dashboard *Telemetría IoT* usa *Last 30 minutes*. Si el analytics job procesó un backlog antiguo, amplía el rango.
2. **Analytics job recién reiniciado** — Espera 2-3 min: cada punto es una ventana Tumble de 1 min que solo se escribe al cerrar (watermark de 10 s).
3. **Jobs Flink caídos** — Verificar con `flink-jobs` y relanzar con `flink-restart`.

### Reglas de alerta de Grafana
```bash
# Reglas provisionadas: "Máquina sobrecalentada" y "Sin datos de telemetría" (carpeta ILERNA Smart-Industry)
curl -s 'http://admin:Ilerna_Programaci0n@grafana:3000/api/v1/provisioning/alert-rules' | python3 -m json.tool | grep '"title"'
```
En la UI de Grafana (:13000) están en **Alerting → Alert rules**; el punto de contacto (webhook a la API) en
**Alerting → Contact points**. Si activas `ALERT_WEBHOOK_TOKEN` en la API, pásalo también a los contenedores `grafana` y
`workspace` y descomenta las líneas `authorization_*` de `config/grafana/provisioning/alerting/contact-points.yml`; sin eso,
la API responde 401 a Grafana.

### Ver el error real de cada panel

```bash
python tests/check_grafana_panels.py      # ejecuta cada panel por /api/ds/query: error o nº de filas
python tests/check_grafana_endpoints.py   # endpoints y campos que consumen los dashboards
```

### Errores 404 en paneles del dashboard Redpanda/Kafka

El plugin Infinity hace peticiones REST desde el contenedor de Grafana. Un 404 significa que la URL no existe en esta versión de Redpanda. Comprobado en Redpanda v25.3: la Admin API (`:9644`) no da el número de mensajes por topic y Pandaproxy (`:8082`) devuelve 404 en `/topics/<t>/partitions/0/offsets`. Por eso los paneles de mensajes usan la API REST de **Redpanda Console**: `http://redpanda-console:8080/api/topics/<t>/partitions` → `waterMarkHigh`.

### Un panel Infinity da error tras cambiar la URL a otro host

El host debe estar en `allowedHosts` del datasource Infinity (`config/grafana/provisioning/datasources/datasources.yml`). Los datasources **solo se leen al arrancar Grafana**:

```bash
docker restart $(docker ps -qf label=com.docker.compose.service=grafana)
```

---

## 6. FastAPI

### Health check completo
```bash
curl -s http://localhost:8000/health | python3 -m json.tool
```

### Estado de máquinas
```bash
curl -s http://localhost:8000/machines/status | python3 -m json.tool
```

### Alertas activas
```bash
curl -s http://localhost:8000/alerts | python3 -m json.tool
```

### Notificaciones de Grafana recibidas por la API
```bash
curl -s 'http://localhost:8000/alerts/notifications?limit=5' | python3 -m json.tool
curl -s 'http://localhost:8000/alerts/notifications?status=firing' | python3 -m json.tool
```

La API guarda las últimas 200 notificaciones **en memoria** (se pierden al reiniciar la API) y solo recibe avisos con la API
arrancada (`api`). `/alerts` es otra cosa: el historial de ventanas en alerta guardado en InfluxDB. Si no llega nada, revisa que
las reglas estén cargadas en Grafana y que el contacto apunte a `http://workspace:8000/alerts/grafana`
(ver sección 5, "Reglas de alerta de Grafana"). Cada aviso recibido incrementa `api_grafana_alerts_received_total`
en `/metrics`.

> Si `/machines/status` devuelve `{"detail":"'_time'"}`, es un KeyError en el mapeo de campos de InfluxDB. Verificar que el analytics job esté escribiendo correctamente.

---

## 6b. Prometheus (métricas)

### Ver el estado de todos los targets
```bash
prom-targets
# up    redpanda   http://redpanda:9644/public_metrics
# up    flink-jobmanager  http://jobmanager:9249/metrics ...
```
Equivale a abrir http://localhost:19090/targets. Los jobs `fastapi`, `bridge` (`workspace:9101`) y `writer` (`workspace:9102`) aparecen `down` mientras no estén arrancados la API (alias `api`), el puente (`bridge`) y el escritor (`writer`): es normal.

### Un target está `down`
```bash
# ¿responde el endpoint desde el workspace?
curl -s http://jobmanager:9249/metrics | head -3     # Flink (si falla: ¿se reconstruyó la imagen? Rebuild Container)
curl -s http://redpanda:9644/public_metrics | head -3
curl -s http://prometheus:9090/-/ready               # Prometheus listo
docker logs $(docker ps -qf 'label=com.docker.compose.service=prometheus') 2>&1 | tail -20
```

### Consultar una métrica desde la terminal
```bash
curl -s 'http://prometheus:9090/api/v1/query?query=up' | python3 -m json.tool | head -30
```
Si el dashboard "Salud del pipeline" de Grafana muestra "No data" en un panel, pega su consulta en
http://localhost:19090/graph: así se ve si falta la métrica o si solo falta tráfico (p. ej. Flink sin jobs en ejecución).
El lag de consumo usa `redpanda_kafka_consumer_group_committed_offset`, que solo existe cuando algún grupo ha confirmado offsets.

---

## 7. Flujo completo de diagnóstico

Seguir este orden cuando el pipeline no funciona:

```
1. ¿Están corriendo los 3 Flink jobs?
   → flink-jobs
   → Si no: flink-restart

2. ¿Llegan datos a Redpanda?
   → docker exec $(_rp) rpk topic consume sensors_raw --num 3
   → Si no: sim & ; bridge &

3. ¿Flink normaliza? ¿sensors_clean tiene datos?
   → docker exec $(_rp) rpk topic describe sensors_clean --print-partitions
   → Si no: ver logs del TaskManager

4. ¿InfluxDB tiene datos recientes?
   → curl ... range(start: -30m) ... machine_stats
   → Si no: esperar 1 min (ventana Tumble) o ver logs TaskManager

5. ¿Grafana muestra datos?
   → Verificar health del datasource
   → Ejecutar query directa via /api/ds/query
   → python tests/check_grafana_panels.py (error real de cada panel)
   → Si query OK pero dashboard "No data": cambiar rango de tiempo

6. ¿RustFS tiene archivos?
   → python tests/list_datalake.py   (o: s3 ls s3://datalake/ --recursive)
   → Si no después de 2 min: s3-status ; writer &
```

---

## 8. Comandos útiles de un vistazo

| Alias/Comando | Descripción |
|---|---|
| `sim` | Simulador de sensores (5 máquinas; admite `--seed`, `--anomaly-rate`, `--reset-chain`) |
| `sim-demo` | Demo reproducible: `sim` con `--interval 0.5 --seed 42 --anomaly-rate 0.08` |
| `bridge` | Puente MQTT → Redpanda |
| `writer` | Writer Python directo sensors_clean → RustFS (cold path) |
| `api` | Lanza FastAPI en :8000 |
| `ui` | Lanza Streamlit en :8501 |
| `nb` | JupyterLab en :8888 |
| `docs` | Documentación web (MkDocs) en :8001 |
| `compact` | Capa batch: NDJSON -> Parquet en `s3://datalake/parquet/` (`--day`, `--dry-run`, `--prune-older-than DIAS`) |
| `pipeline-init` | Inicializa el pipeline la primera vez (`source .devcontainer/init_pipeline.sh`) |
| `pipeline-resume` | Reanuda sin borrar datos (jobs desde su último checkpoint y procesos) |
| `pipeline-status` | Panel de estado de todo el pipeline |
| `pipeline-reset` | Reinicio de cero (destructivo, pide `SI`) |
| `pipeline-verify` | Verificación rápida del pipeline |
| `pipeline-verify-db` | Verificación detallada de bases de datos y Grafana |
| `pipeline-stop` | Detiene procesos en background (`pipeline-stop bridge`, `pipeline-stop writer` o `pipeline-stop all`) |
| `flink-jobs` | Lista jobs activos con nombre y estado (`flink-jobs --all`: todos, incluye FAILED/CANCELED) |
| `flink-status` | Jobs + TaskManagers (slots libres) |
| `flink-logs` | Últimas 20 líneas del log de cada job (en el jobmanager) |
| `flink-restart` | Cancela y relanza los 3 jobs Flink restaurando su último checkpoint |
| `flink-run` | `flink run` dentro del jobmanager |
| `flink-tm-health` | Reinicios, OOM y consumo del TaskManager |
| `s3` / `s3api` | AWS CLI contra RustFS (`s3 ls s3://datalake/ --recursive`, `s3api list-buckets`) |
| `s3-web` | Cliente web S3 en :19002 (`s3-web start\|stop\|status`) |
| `s3-status` | Estado del writer del cold path (¿corre? últimas líneas de log) |
| `writer-log` | Sigue el log del writer en tiempo real |
| `mqtt-install` | Instala `mosquitto-clients` |
| `mqtt-sub` | Escucha `sensors/telemetry` |
| `prom-targets` | Estado (up/down) de los targets de Prometheus (UI en :19090/targets) |
| `stack-resources` | CPU, RAM, disco y stats de contenedores |
| `dc` | `docker compose` del proyecto de Codespaces (`dc logs grafana`) |
| `dps` | Estado de contenedores del compose |
| `aliases` | Lista de aliases en la terminal |

Otros comandos útiles: `python tests/list_datalake.py` (contenido del bucket sin consola web) y `python tests/check_grafana_panels.py` (error real de cada panel de Grafana).
