#!/usr/bin/env bash
# ─────────────────────────────────────────────
# init_pipeline.sh — Inicializa topics Kafka, bucket RustFS, jobs Flink y aliases
#
# Qué hace: (1) recrea los topics Kafka de Redpanda, (2) crea el bucket de RustFS y
#           purga datos con esquema antiguo, (3) lanza los jobs Flink (normalización,
#           analítica, hash-chain) en el jobmanager, (4) arranca rustfs-writer (cold path),
#           instala opcionalmente el AWS CLI (setup_s3_cli.sh) y define los aliases de
#           desarrollo (sim, bridge, api, ui, compact, verify, ...). Escribe en /tmp/*.log.
# Uso:      source .devcontainer/init_pipeline.sh    (con `source`, para que los aliases
#           queden activos en la shell; ejecutar tras confirmar que la infraestructura
#           está healthy, p. ej. tras start.sh)
# Variables: SIM_CHAIN_STATE (fichero de estado de la cadena de hashes a borrar,
#           por defecto /tmp/sim_chain_state.json)
# ─────────────────────────────────────────────
# ── Entorno Python (uv): usa el venv del proyecto aunque el PATH no lo incluya ──
# En el devcontainer remoteEnv ya lo añade al PATH; esto cubre shells sin ese entorno.
_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -x "${_ROOT}/.venv/bin/python" ]]; then
  export VIRTUAL_ENV="${_ROOT}/.venv"
  case ":${PATH}:" in *":${_ROOT}/.venv/bin:"*) ;; *) export PATH="${_ROOT}/.venv/bin:${PATH}" ;; esac
fi


GREEN="\033[0;32m"
YELLOW="\033[1;33m"
RED="\033[0;31m"
CYAN="\033[0;36m"
NC="\033[0m"

echo ""
echo "╔══════════════════════════════════════════════════════╗"
echo "║     ILERNA - Inicializando pipeline de datos...     ║"
echo "╚══════════════════════════════════════════════════════╝"
echo ""

# ── 1. Topics Redpanda ───────────────────────────────────────
echo ">>> [1/4] Recreando topics Kafka (purga mensajes de sesiones anteriores)..."
RP_ID="$(docker ps -qf 'label=com.docker.compose.service=redpanda' 2>/dev/null | head -1 || true)"

if [[ -n "${RP_ID}" ]]; then
  for TOPIC in sensors_raw sensors_clean sensors_invalid sensors_verified; do
    docker exec "${RP_ID}" rpk topic delete "${TOPIC}" > /dev/null 2>&1 || true
    docker exec "${RP_ID}" rpk topic create "${TOPIC}" -p 1 -r 1 > /dev/null 2>&1 \
      && echo -e "    ${GREEN}✅ Topic ${TOPIC} recreado${NC}" \
      || echo -e "    ${YELLOW}⚠️  No se pudo crear topic ${TOPIC}${NC}"
  done
else
  echo -e "    ${YELLOW}⚠️  Redpanda no encontrado${NC}"
fi
# La cadena hash empieza de cero junto con los topics y el estado de Flink.
# Si 'sim' ya estaba corriendo, reinícialo después (Ctrl+C y 'sim').
rm -f "${SIM_CHAIN_STATE:-/tmp/sim_chain_state.json}"

# ── 2. Bucket RustFS ──────────────────────────────────────────
echo ""
echo ">>> [2/4] Creando bucket RustFS y purgando archivos con schema incorrecto..."
python3 -c "
import boto3, json, sys
from botocore.config import Config
from botocore.exceptions import ClientError

try:
    c = boto3.client('s3', endpoint_url='http://rustfs:9000', aws_access_key_id='admin',
                     aws_secret_access_key='Ilerna_Programaci0n', region_name='us-east-1',
                     config=Config(signature_version='s3v4', s3={'addressing_style': 'path'}))

    try:
        c.head_bucket(Bucket='datalake')
        print('    \033[33mℹ️  Bucket datalake ya existe\033[0m')
    except ClientError:
        c.create_bucket(Bucket='datalake')
        print('    \033[32m✅ Bucket datalake creado\033[0m')

    # Purgar archivos con schema incorrecto (temperature en lugar de temperature_c).
    # Ocurre cuando el pipeline se ejecutó antes de que la normalización Flink estuviera
    # lista, escribiendo datos de sensors_raw en lugar de sensors_clean.
    objs = []
    for page in c.get_paginator('list_objects_v2').paginate(Bucket='datalake', Prefix='clean/'):
        objs.extend(page.get('Contents', []))
    if objs:
        data = c.get_object(Bucket='datalake', Key=objs[0]['Key'])['Body']
        first_line = data.read(512).decode('utf-8', errors='ignore').splitlines()[0]
        data.close()
        try:
            fields = set(json.loads(first_line).keys())
        except Exception:
            fields = set()

        if 'temperature' in fields and 'temperature_c' not in fields:
            for o in objs:
                c.delete_object(Bucket='datalake', Key=o['Key'])
            print(f'    \033[33m⚠️  Schema incorrecto detectado (temperature sin _c) — {len(objs)} archivos purgados\033[0m')
            print(f'    \033[32m✅ RustFS listo para recibir datos con schema correcto (temperature_c)\033[0m')
        else:
            print(f'    \033[32m✅ {len(objs)} archivos en datalake con schema correcto\033[0m')
    else:
        print('    \033[32m✅ Bucket datalake vacío — listo\033[0m')

except Exception as e:
    print(f'    \033[33m⚠️  RustFS no disponible: {e}\033[0m', file=sys.stderr)
" 2>&1 || true

# (El servidor S3 es RustFS: no incluye el cliente `mc`, por lo que ya no se
#  configura ningún alias. El bucket se crea arriba con la librería Python `boto3`.)

# ── 3. Jobs Flink ────────────────────────────────────────────
echo ""
echo ">>> [3/4] Lanzando jobs Flink..."
JM_ID="$(docker ps -qf 'label=com.docker.compose.service=jobmanager' 2>/dev/null | head -1 || true)"

if [[ -n "${JM_ID}" ]]; then
  # Obtener estado actual de jobs
  JOBS_JSON=$(docker exec "${JM_ID}" bash -c \
    "curl -s http://localhost:8081/jobs/overview 2>/dev/null || echo '{\"jobs\":[]}'")

  RUNNING_JOBS=$(echo "${JOBS_JSON}" | python3 -c \
    "import sys,json; d=json.load(sys.stdin); print(len([j for j in d.get('jobs',[]) if j['state']=='RUNNING']))" \
    2>/dev/null || echo 0)

  FAILED_IDS=$(echo "${JOBS_JSON}" | python3 -c \
    "import sys,json; d=json.load(sys.stdin); print(' '.join(j['jid'] for j in d.get('jobs',[]) if j['state']=='FAILED'))" \
    2>/dev/null || echo "")

  if [[ "${RUNNING_JOBS}" -eq 3 ]]; then
    echo -e "    ${GREEN}✅ Los 3 jobs ya están RUNNING — nada que hacer${NC}"
  else
    # Cancelar jobs fallidos
    if [[ -n "${FAILED_IDS}" ]]; then
      echo -e "    ${YELLOW}⚠️  Cancelando jobs fallidos...${NC}"
      for ID in ${FAILED_IDS}; do
        docker exec "${JM_ID}" bash -c \
          "curl -s -X PATCH 'http://localhost:8081/jobs/${ID}?mode=cancel' > /dev/null 2>&1" || true
      done
      sleep 2
    fi

    # Si quedan jobs corriendo (parcialmente activo), cancelar todo para evitar duplicados
    if [[ "${RUNNING_JOBS}" -gt 0 && "${RUNNING_JOBS}" -lt 3 ]]; then
      echo -e "    ${YELLOW}⚠️  Pipeline incompleto (${RUNNING_JOBS}/3 running) — reiniciando todos${NC}"
      ALL_IDS=$(echo "${JOBS_JSON}" | python3 -c \
        "import sys,json; d=json.load(sys.stdin); print(' '.join(j['jid'] for j in d.get('jobs',[]) if j['state']=='RUNNING'))" \
        2>/dev/null || echo "")
      for ID in ${ALL_IDS}; do
        docker exec "${JM_ID}" bash -c \
          "curl -s -X PATCH 'http://localhost:8081/jobs/${ID}?mode=cancel' > /dev/null 2>&1" || true
      done
      sleep 3
    fi

    # Lanzar los 3 jobs
    JOBS=(flink_normalization_job.py flink_hash_verifier_job.py flink_analytics_job.py)
    TOTAL=${#JOBS[@]}
    IDX=0
    for JOB in "${JOBS[@]}"; do
      IDX=$((IDX + 1))
      echo -n "    [${IDX}/${TOTAL}] Enviando ${JOB}..."
      docker exec "${JM_ID}" bash -c \
        "nohup flink run -py /opt/flink/jobs/${JOB} \
         > /tmp/flink_${JOB%.py}.log 2>&1 &" \
        && echo -e " ${GREEN}✅${NC}" \
        || echo -e " ${YELLOW}⚠️  (ver /tmp/flink_${JOB%.py}.log)${NC}"
      sleep 4
    done

    # Esperar a que los 3 jobs estén RUNNING antes de continuar
    echo -n "    Esperando RUNNING"
    MAX_WAIT=90
    WAITED=0
    while true; do
      RUNNING_COUNT=$(curl -s http://jobmanager:8081/jobs/overview 2>/dev/null \
        | python3 -c "
import sys,json
d=json.load(sys.stdin)
print(len([j for j in d.get('jobs',[]) if j['state']=='RUNNING']))
" 2>/dev/null || echo 0)
      if [[ "${RUNNING_COUNT}" -ge 3 ]]; then
        echo -e " ${GREEN}✅ Los 3 jobs están RUNNING${NC}"
        break
      fi
      if [[ ${WAITED} -ge ${MAX_WAIT} ]]; then
        echo -e " ${YELLOW}⚠️  Timeout — verifica con: flink-jobs${NC}"
        break
      fi
      echo -n "."
      sleep 3
      WAITED=$((WAITED + 3))
    done
  fi
else
  echo -e "    ${YELLOW}⚠️  jobmanager no encontrado${NC}"
fi

# ── 4. RustFS writer (cold path) ──────────────────────────────
echo ""
echo ">>> [4/4] Arrancando rustfs-writer (cold path)..."
if pgrep -f "kafka_to_rustfs.py" > /dev/null 2>&1; then
  echo -e "    ${GREEN}✅ rustfs-writer ya está corriendo${NC}"
else
  nohup python /workspaces/programacion_IA_PAC_DES/src/03_storage/kafka_to_rustfs.py \
    > /tmp/rustfs_writer.log 2>&1 &
  WRITER_PID=$!
  sleep 3
  if kill -0 "${WRITER_PID}" 2>/dev/null; then
    echo -e "    ${GREEN}✅ rustfs-writer corriendo (PID ${WRITER_PID}) — log: /tmp/rustfs_writer.log${NC}"
  else
    echo -e "    ${RED}❌ rustfs-writer se cayó al arrancar — revisa: tail /tmp/rustfs_writer.log${NC}"
  fi
fi

# ── Herramientas S3 opcionales (nunca bloquean el pipeline) ──
# AWS CLI con perfil "rustfs" + función `s3`, y cliente web s3manager en :19002.
echo ""
echo ">>> Herramientas S3 (opcionales: si fallan, solo avisan)..."
_INIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bash "${_INIT_DIR}/setup_s3_cli.sh" || true
bash "${_INIT_DIR}/s3web.sh" start || true

# ── Aliases de desarrollo ────────────────────────────────────
BASHRC="/home/vscode/.bashrc"
MARKER="# === ILERNA PAC DES helpers ==="

# Eliminar bloque anterior si existe (para actualizar aliases al re-ejecutar)
if grep -q "${MARKER}" "${BASHRC}" 2>/dev/null; then
  sed -i "/^# === ILERNA PAC DES helpers ===/,/^# === fin ILERNA PAC DES helpers ===/d" "${BASHRC}"
fi
cat >> "${BASHRC}" << 'BASHRC_EOF'

# === ILERNA PAC DES helpers ===
jm()  { docker ps -qf "label=com.docker.compose.service=jobmanager"; }
rp()  { docker ps -qf "label=com.docker.compose.service=redpanda";   }

# Proyecto compose del Codespace (Codespaces le pone nombre propio y el compose está en
# .devcontainer/, por eso "docker compose ps" a secas no encuentra nada).
compose-project() { docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$(docker ps -qf 'label=com.docker.compose.service=workspace' | head -1)" 2>/dev/null; }
dc()  { docker compose -p "$(compose-project)" "$@"; }
dps() { docker ps -a --filter "label=com.docker.compose.project=$(compose-project)" --format 'table {{.Label "com.docker.compose.service"}}\t{{.Status}}\t{{.Ports}}'; }

flink-run()  { docker exec "$(jm)" flink run "$@"; }
flink-list() { curl -s http://jobmanager:8081/jobs | python3 -m json.tool; }
flink-jobs() { curl -s http://jobmanager:8081/jobs/overview | python3 -c "import sys,json; [print(j['jid'][:8], j['state'], j['name'][:60]) for j in json.load(sys.stdin)['jobs'] if j['state'] not in ('CANCELED','FAILED','FINISHED')]"; }
flink-status() {
  echo "=== Jobs activos ==="
  curl -s http://jobmanager:8081/jobs/overview | python3 -c "
import sys, json
jobs = json.load(sys.stdin)['jobs']
for j in jobs:
    print(f\"  {j['jid'][:8]}  {j['state']:<10}  {j['name'][:55]}\")
print(f'  Total: {len(jobs)} jobs')
"
  echo ""
  echo "=== TaskManagers ==="
  curl -s http://jobmanager:8081/taskmanagers | python3 -c "
import sys, json
tms = json.load(sys.stdin)['taskmanagers']
for t in tms:
    print(f\"  {t['id']}  slots={t['slotsNumber']}  free={t['freeSlots']}\")
print(f'  Total TMs: {len(tms)}')
"
}
flink-logs() {
  for JOB in flink_normalization_job flink_hash_verifier_job flink_analytics_job; do
    echo "=== ${JOB} ==="
    docker exec "$(jm)" bash -c "tail -20 /tmp/${JOB}.log 2>/dev/null || echo '  (sin log)'"
    echo ""
  done
}
tm-health() {
  TM_ID="$(docker ps -qf 'label=com.docker.compose.service=taskmanager' | head -1)"
  if [[ -n "${TM_ID}" ]]; then
    docker inspect "${TM_ID}" --format='  Restarts={{.State.RestartCount}}  OOM={{.State.OOMKilled}}  Status={{.State.Status}}'
    docker stats --no-stream --format '  CPU={{.CPUPerc}}  RAM={{.MemUsage}}' "${TM_ID}"
  else
    echo "  taskmanager no encontrado"
  fi
}
flink-restart() {
  local JM_ID
  JM_ID="$(jm)"
  echo ">>> Cancelando jobs existentes..."
  local ACTIVE_IDS
  ACTIVE_IDS=$(docker exec "${JM_ID}" bash -c "curl -s http://localhost:8081/jobs/overview" 2>/dev/null \
    | python3 -c "
import sys,json
d=json.load(sys.stdin)
print(' '.join(j['jid'] for j in d.get('jobs',[]) if j['state'] not in ('CANCELED','FINISHED')))
" 2>/dev/null || echo "")
  if [[ -n "${ACTIVE_IDS}" ]]; then
    for ID in ${ACTIVE_IDS}; do
      docker exec "${JM_ID}" bash -c "curl -s -X PATCH 'http://localhost:8081/jobs/${ID}?mode=cancel' > /dev/null"
      echo "  Cancelado: ${ID:0:8}"
    done
    sleep 5
  else
    echo "  No hay jobs activos"
  fi
  echo ">>> Relanzando jobs Flink..."
  for JOB in flink_normalization_job flink_hash_verifier_job flink_analytics_job; do
    echo "  Lanzando ${JOB}..."
    docker exec "${JM_ID}" bash -c "nohup flink run -py /opt/flink/jobs/${JOB}.py > /tmp/${JOB}.log 2>&1 &"
    sleep 4
  done
  echo ">>> Estado:"
  flink-jobs
}

alias sim='python src/01_ingestion/sensor_simulator.py --machines 5 --fault-rate 0.1'
alias bridge='python src/01_ingestion/mqtt_to_redpanda_bridge.py'
alias rustfs-writer='python src/03_storage/kafka_to_rustfs.py'
alias rustfs-status='pgrep -fa kafka_to_rustfs && tail -20 /tmp/rustfs_writer.log || echo "rustfs-writer NO está corriendo. Lanza: rustfs-writer &"'
alias rustfs-log='tail -f /tmp/rustfs_writer.log'
alias compact='python src/03_storage/compact_to_parquet.py'
alias s3web='bash /workspaces/programacion_IA_PAC_DES/.devcontainer/s3web.sh'
alias api='uvicorn src.api.main:app --host 0.0.0.0 --port 8000 --reload'
alias ui='streamlit run src/05_ui/app.py --server.port 8501'
# docs: enlaza la web con el repositorio de este Codespace (GITHUB_REPOSITORY), sea cual sea
docs() { (
  if [ -n "${GITHUB_REPOSITORY:-}" ]; then
    export REPO_NAME="${GITHUB_REPOSITORY}" REPO_URL="${GITHUB_SERVER_URL:-https://github.com}/${GITHUB_REPOSITORY}" EDIT_URI="edit/main/docs/"
  fi
  NO_MKDOCS_2_WARNING=1 DISABLE_MKDOCS_2_WARNING=true mkdocs serve -a 0.0.0.0:8001 "$@"
); }
alias nb='jupyter lab --ip=0.0.0.0 --port=8888 --no-browser --ServerApp.token="" --ServerApp.password="" --NotebookApp.token="" --NotebookApp.password=""'
resources() {
  echo "=== Host (Codespaces) ==="
  echo "CPU:  $(nproc) cores  |  Load: $(cut -d' ' -f1-3 /proc/loadavg)"
  echo "RAM:  $(free -h | awk '/^Mem/{print $3 " used / " $2 " total"}')"
  echo "Disk: $(df -h /workspaces | awk 'NR==2{print $3 " used / " $2 " total  (" $5 ")"}')"
  echo ""
  echo "=== Contenedores Docker ==="
  docker stats --no-stream --format "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}" 2>/dev/null | \
    sed 's/programacion_ia_pac_des_devcontainer-//g' | sed 's/-1//g'
}
alias mqtt-install='sudo apt-get update -qq && sudo apt-get install -y mosquitto-clients'
alias mqtt-sub='mosquitto_sub -h mosquitto -p 1883 -t "sensors/telemetry" -v'
prom-targets() {
  # Resumen de los targets de Prometheus: estado (up/down), job y error si lo hay
  curl -sf http://prometheus:9090/api/v1/targets | python -c "
import sys, json
for t in json.load(sys.stdin)['data']['activeTargets']:
    print(f\"{t['health']:<5} {t['labels']['job']:<18} {t['scrapeUrl']}  {t['lastError']}\")
" || echo "Prometheus no responde en prometheus:9090 (dc ps prometheus)"
}
alias verify='bash /workspaces/programacion_IA_PAC_DES/tests/verify_pipeline.sh'
alias verify-db='python /workspaces/programacion_IA_PAC_DES/tests/test_databases.py'
alias aliases='echo "
  sim            → Simulador de sensores (5 máquinas, fault-rate 0.1)
  bridge         → Puente MQTT → Redpanda
  rustfs-writer  → Cold path: kafka_to_rustfs.py (lanzar en background: rustfs-writer &)
  rustfs-status  → Verifica si rustfs-writer está corriendo + últimas líneas de log
  rustfs-log     → Sigue el log de rustfs-writer en tiempo real
  compact        → Capa batch: compacta NDJSON → Parquet (compact [--day YYYY-MM-DD] [--dry-run]; ver con: s3 ls s3://datalake/parquet/ --recursive)
  s3             → AWS CLI contra RustFS (ej.: s3 ls s3://datalake/ --recursive)
  s3web          → Cliente web S3 en :19002 (s3web start|stop|status)
  dps            → Estado de los contenedores del compose (equivale a docker compose ps)
  dc             → docker compose del proyecto (ej.: dc ps, dc logs grafana, dc restart grafana)
  api            → FastAPI en :8000
  ui             → Streamlit dashboard en :8501
  docs           → Documentación web (MkDocs) en :8001
  nb             → JupyterLab en :8888
  flink-run      → flink run dentro del jobmanager
  flink-list     → Lista jobs Flink (JSON raw)
  flink-jobs     → Lista jobs activos con nombre y estado
  flink-status   → Resumen de jobs + TaskManagers y slots
  flink-logs     → Últimas 20 líneas de cada log de job
  flink-restart  → Relanza los 3 jobs Flink
  tm-health      → Restarts, OOM y recursos del TaskManager
  resources      → CPU, RAM, disco y stats de contenedores
  prom-targets   → Estado de los targets de Prometheus (UI en :19090/targets)
  verify         → Verificación completa del pipeline
  mqtt-sub       → Suscribe a sensors/telemetry
  aliases        → Muestra esta ayuda
"'
# === fin ILERNA PAC DES helpers ===
BASHRC_EOF
echo -e "    ${GREEN}✅ Aliases de desarrollo añadidos a ~/.bashrc${NC}"

# Cargar aliases en el shell actual (funciona si el script se ejecuta con 'source')
# shellcheck disable=SC1090
source "${BASHRC}" 2>/dev/null || true

# ── Banner final ─────────────────────────────────────────────
echo ""
echo "╔══════════════════════════════════════════════════════╗"
echo -e "║  ${GREEN}✅ Pipeline listo${NC}                                   ║"
echo "╠══════════════════════════════════════════════════════╣"
echo -e "║  ${RED}🔴${NC} Redpanda Console  → http://localhost:18080       ║"
echo -e "║  ${YELLOW}🟠${NC} Flink UI          → http://localhost:18081       ║"
echo -e "║  ${YELLOW}🟡${NC} InfluxDB UI       → http://localhost:18086       ║"
echo -e "║  ${GREEN}🟢${NC} RustFS Console    → http://localhost:19001       ║"
echo -e "║  ${GREEN}🟢${NC} S3 Web (lectura)  → http://localhost:19002       ║"
echo -e "║  ${CYAN}🔵${NC} Grafana           → http://localhost:13000       ║"
echo -e "║  ${CYAN}🔵${NC} Prometheus        → http://localhost:19090       ║"
echo    "║  ⚪ FastAPI           → http://localhost:8000       ║"
echo    "║  ⚪ Streamlit         → http://localhost:8501       ║"
echo    "║  ⚪ Documentación     → http://localhost:8001       ║"
echo    "║  ⚪ Jupyter           → http://localhost:8888       ║"
echo "╚══════════════════════════════════════════════════════╝"
echo ""
echo "    Aliases disponibles: sim | bridge | rustfs-writer | rustfs-status | rustfs-log | compact | s3 | s3web | dps | dc | api | ui | docs | nb | flink-run | flink-list | flink-jobs | flink-restart | mqtt-sub | prom-targets | verify | aliases"
echo ""
