#!/usr/bin/env bash
# ─────────────────────────────────────────────
# pipeline_lib.sh — Funciones compartidas de init/resume/status/reset del pipeline
#
# Qué hace: biblioteca (sin efectos al cargarla) con las funciones comunes: localizar
#           contenedores, listar/lanzar/cancelar jobs Flink por nombre, buscar el último
#           checkpoint de un job, asegurar topics, bucket y retención de InfluxDB SIN borrar nada, y gestionar
#           procesos Python en segundo plano (pid files + registro .state/procesos).
#           El estado persistente vive en .state/ (git-ignored) en la raíz del repo.
# Uso:      source .devcontainer/pipeline_lib.sh   (lo cargan init_pipeline.sh,
#           resume_pipeline.sh y estado_pipeline.sh; no se ejecuta directamente)
# Variables: PL_JM_URL (REST de Flink, por defecto http://jobmanager:8081),
#           PL_DRY_RUN=1 (las funciones que modifican algo solo imprimen lo que harían),
#           PL_TEST_EXEC=local (tests: ejecuta "docker exec" en local, sin Docker),
#           PL_CHK_BASE (directorio de checkpoints en el jobmanager).
# Nota:     al ser "sourced" por la shell del alumno NO activa `set -e`.
# ─────────────────────────────────────────────

PL_ROOT="${PL_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
PL_STATE_DIR="${PL_STATE_DIR:-${PL_ROOT}/.state}"
PL_MARKER="${PL_STATE_DIR}/pipeline_inicializado"
PL_PROC_REGISTRY="${PL_STATE_DIR}/procesos"
PL_PID_DIR="${PL_STATE_DIR}/pids"
PL_RESUME_LOG="${PL_STATE_DIR}/reanudar.log"
PL_CHAIN_FILE="${SIM_CHAIN_STATE:-${PL_STATE_DIR}/sim_chain_state.json}"
PL_JM_URL="${PL_JM_URL:-http://jobmanager:8081}"
PL_CHK_BASE="${PL_CHK_BASE:-/opt/flink/checkpoints}"
PL_TOPICS=(sensors_raw sensors_clean sensors_invalid sensors_verified)

# Jobs Flink: "clave|script|nombre del job en Flink". La clave da el directorio de
# checkpoints (/opt/flink/checkpoints/<clave>) y permite encontrarlo aunque cambie el job id.
PL_JOBS=(
  "normalization|flink_normalization_job.py|sensor-normalization-dlq"
  "hash_verifier|flink_hash_verifier_job.py|sensor-hash-chain-verifier"
  "analytics|flink_analytics_job.py|sensor-analytics-tumble-1min"
  "heartbeat|flink_heartbeat_job.py|sensor-heartbeat-detector"
)

# Procesos Python en background que gestionamos: "nombre|log|comando" (se ejecutan desde PL_ROOT)
PL_DEFAULT_PROCS=(
  "bridge|/tmp/bridge.log|python src/01_ingestion/mqtt_to_redpanda_bridge.py"
  "writer|/tmp/writer.log|python src/03_storage/kafka_to_rustfs.py"
)

PL_GREEN="\033[0;32m"; PL_YELLOW="\033[1;33m"; PL_RED="\033[0;31m"; PL_CYAN="\033[0;36m"; PL_NC="\033[0m"

pl_ok()   { echo -e "    ${PL_GREEN}✅ $*${PL_NC}"; }
pl_warn() { echo -e "    ${PL_YELLOW}⚠️  $*${PL_NC}"; }
pl_err()  { echo -e "    ${PL_RED}❌ $*${PL_NC}"; }
pl_info() { echo -e "    ℹ️  $*"; }

# Muestra un comando en lugar de ejecutarlo si PL_DRY_RUN=1. Uso: pl_dry "descripción" && return 0
pl_dry() {
  if [[ "${PL_DRY_RUN:-0}" == "1" ]]; then
    echo -e "    ${PL_CYAN}[dry-run]${PL_NC} $*"
    return 0
  fi
  return 1
}

# Entorno Python (uv): usa el venv del proyecto aunque el PATH no lo incluya
pl_activate_venv() {
  if [[ -x "${PL_ROOT}/.venv/bin/python" ]]; then
    export VIRTUAL_ENV="${PL_ROOT}/.venv"
    case ":${PATH}:" in *":${PL_ROOT}/.venv/bin:"*) ;; *) export PATH="${PL_ROOT}/.venv/bin:${PATH}" ;; esac
  fi
}

pl_state_init() { mkdir -p "${PL_STATE_DIR}" "${PL_PID_DIR}"; _pl_proc_migrate; }

# Migración única del registro de procesos de versiones anteriores: el proceso del cold
# path se llamaba "rustfs-writer" y ahora es "writer" (mismo nombre que su lanzador).
_pl_proc_migrate() {
  if [[ -f "${PL_PROC_REGISTRY}" ]] && grep -q $'^rustfs-writer\t' "${PL_PROC_REGISTRY}"; then
    sed -i -e 's#^rustfs-writer\t/tmp/rustfs_writer.log\t#writer\t/tmp/writer.log\t#' \
           -e 's#^rustfs-writer\t#writer\t#' "${PL_PROC_REGISTRY}"
  fi
  if [[ -f "${PL_PID_DIR}/rustfs-writer.pid" ]]; then
    mv -f "${PL_PID_DIR}/rustfs-writer.pid" "${PL_PID_DIR}/writer.pid"
  fi
}

# ── Contenedores ────────────────────────────────────────────
pl_cid() { docker ps -qf "label=com.docker.compose.service=$1" 2>/dev/null | head -1; }
pl_jm_id() { pl_cid jobmanager; }
pl_rp_id() { pl_cid redpanda; }

# Ejecuta un comando shell dentro del jobmanager (en modo test, en local)
pl_jm_sh() {
  if [[ "${PL_TEST_EXEC:-}" == "local" ]]; then
    bash -c "$1"
  else
    docker exec "$(pl_jm_id)" bash -c "$1"
  fi
}

# ── Espera de servicios ─────────────────────────────────────
# pl_wait_for "nombre" TIMEOUT comando...   → 0 si el comando tiene éxito antes del timeout
pl_wait_for() {
  local name="$1" timeout="$2" elapsed=0; shift 2
  echo -n "    Esperando ${name} "
  until "$@" >/dev/null 2>&1; do
    if (( elapsed >= timeout )); then
      echo -e " ${PL_RED}TIMEOUT (${timeout}s)${PL_NC}"
      return 1
    fi
    echo -n "."; sleep 3; elapsed=$((elapsed + 3))
  done
  echo -e " ${PL_GREEN}OK${PL_NC}"
}
_pl_redpanda_ok()    { local id; id="$(pl_rp_id)"; [[ -n "${id}" ]] && docker exec "${id}" rpk cluster health 2>/dev/null | grep -qi 'Healthy:.*true'; }
_pl_jobmanager_ok()  { curl -sf --max-time 5 "${PL_JM_URL}/overview" >/dev/null; }
_pl_taskmanager_ok() { curl -sf --max-time 5 "${PL_JM_URL}/taskmanagers" | python3 -c "import sys,json; sys.exit(0 if json.load(sys.stdin).get('taskmanagers') else 1)"; }
_pl_influxdb_ok()    { curl -sf --max-time 5 http://influxdb:8086/ping >/dev/null || [[ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://influxdb:8086/ping)" == "204" ]]; }

# Espera a redpanda, jobmanager, taskmanager e influxdb. Devuelve 1 si alguno no llega.
pl_wait_infra() {
  local timeout="${1:-180}" rc=0
  pl_wait_for "redpanda"    "${timeout}" _pl_redpanda_ok    || rc=1
  pl_wait_for "jobmanager"  "${timeout}" _pl_jobmanager_ok  || rc=1
  pl_wait_for "taskmanager" "${timeout}" _pl_taskmanager_ok || rc=1
  pl_wait_for "influxdb"    "${timeout}" _pl_influxdb_ok    || rc=1
  if (( rc != 0 )); then
    pl_err "Algún servicio no arrancó. Revisa: dps   y   docker logs <contenedor>"
  fi
  return "${rc}"
}

# ── Topics y bucket (solo crean si faltan; nunca borran) ─────
pl_ensure_topics() {
  local id t; id="$(pl_rp_id)"
  [[ -n "${id}" ]] || { pl_warn "Redpanda no encontrado"; return 1; }
  for t in "${PL_TOPICS[@]}"; do
    if docker exec "${id}" rpk topic describe "${t}" >/dev/null 2>&1; then
      pl_info "Topic ${t} ya existe (se conserva)"
    else
      pl_dry "crear topic ${t}" && continue
      docker exec "${id}" rpk topic create "${t}" -p 1 -r 1 >/dev/null 2>&1 \
        && pl_ok "Topic ${t} creado" || pl_warn "No se pudo crear topic ${t}"
    fi
  done
}

# DESTRUCTIVO: borra y recrea los topics (solo init_pipeline / pipeline-reset)
pl_recreate_topics() {
  local id t; id="$(pl_rp_id)"
  [[ -n "${id}" ]] || { pl_warn "Redpanda no encontrado"; return 1; }
  for t in "${PL_TOPICS[@]}"; do
    docker exec "${id}" rpk topic delete "${t}" >/dev/null 2>&1 || true
    docker exec "${id}" rpk topic create "${t}" -p 1 -r 1 >/dev/null 2>&1 \
      && pl_ok "Topic ${t} recreado" || pl_warn "No se pudo crear topic ${t}"
  done
}

# Aplica INFLUX_RETENTION (por defecto 7d) al bucket de InfluxDB: DOCKER_INFLUXDB_INIT_RETENTION
# solo vale en la primera inicialización del volumen, así que se actualiza también un bucket
# existente con `influx bucket update` dentro del contenedor. Idempotente; si falla, solo avisa.
pl_ensure_influx_retention() {
  local bucket="${INFLUX_BUCKET:-sensores}" ret="${INFLUX_RETENTION:-7d}" id bid
  pl_dry "aplicar retención ${ret} al bucket InfluxDB ${bucket}" && return 0
  id="$(docker ps -q --filter "label=com.docker.compose.service=influxdb" | head -n1)"
  [[ -n "${id}" ]] || { pl_warn "Contenedor influxdb no encontrado: retención ${ret} sin aplicar"; return 0; }
  bid="$(docker exec "${id}" influx bucket list --name "${bucket}" --hide-headers          --org "${INFLUX_ORG:-ilerna}" --token "${INFLUX_TOKEN:-supersecrettoken}" 2>/dev/null | awk 'NR==1{print $1}')"
  if [[ -z "${bid}" ]]; then
    pl_warn "Bucket InfluxDB ${bucket} no encontrado: retención ${ret} sin aplicar"
    return 0
  fi
  docker exec "${id}" influx bucket update --id "${bid}" --retention "${ret}"       --token "${INFLUX_TOKEN:-supersecrettoken}" >/dev/null 2>&1     && pl_ok "Retención de InfluxDB (${bucket}) = ${ret}"     || pl_warn "No se pudo aplicar la retención ${ret} al bucket ${bucket} (se conserva la actual)"
  return 0
}

# Crea el bucket datalake si falta. Con PURGE_BAD_SCHEMA=1 (solo init) borra además los
# ficheros clean/ con el esquema antiguo (temperature sin _c).
pl_ensure_bucket() {
  pl_dry "comprobar/crear bucket datalake" && return 0
  PURGE_BAD_SCHEMA="${1:-0}" python3 - <<'PY' 2>&1 || true
import boto3, json, os, sys
from botocore.config import Config
from botocore.exceptions import ClientError

try:
    c = boto3.client('s3', endpoint_url='http://rustfs:9000', aws_access_key_id=os.getenv('S3_ACCESS_KEY', 'admin'),
                     aws_secret_access_key=os.getenv('S3_SECRET_KEY', 'Ilerna_Programaci0n'), region_name='us-east-1',
                     config=Config(signature_version='s3v4', s3={'addressing_style': 'path'}))
    try:
        c.head_bucket(Bucket='datalake')
        print('    \033[33mℹ️  Bucket datalake ya existe\033[0m')
    except ClientError:
        c.create_bucket(Bucket='datalake')
        print('    \033[32m✅ Bucket datalake creado\033[0m')

    if os.getenv('PURGE_BAD_SCHEMA') == '1':
        # Archivos con schema incorrecto (temperature en lugar de temperature_c): ocurre si el
        # writer consumió sensors_raw antes de que la normalización Flink estuviera lista.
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
                print(f'    \033[33m⚠️  Schema incorrecto detectado — {len(objs)} archivos purgados\033[0m')
            else:
                print(f'    \033[32m✅ {len(objs)} archivos en datalake con schema correcto\033[0m')
        else:
            print('    \033[32m✅ Bucket datalake vacío — listo\033[0m')
except Exception as e:
    print(f'    \033[33m⚠️  RustFS no disponible: {e}\033[0m', file=sys.stderr)
PY
}

# Mensajes (high watermark) de un topic; 0 si no existe o Redpanda no responde
pl_topic_count() {
  local id; id="$(pl_rp_id)"
  [[ -n "${id}" ]] || { echo 0; return 0; }
  docker exec "${id}" rpk topic describe "$1" --print-partitions 2>/dev/null \
    | awk 'NR>1 && /^[0-9]/{sum+=$NF} END{print sum+0}'
}

# ── Flink: jobs ─────────────────────────────────────────────
# Imprime "jid<TAB>estado<TAB>nombre<TAB>start_ms" de todos los jobs que conoce el jobmanager
pl_jobs_tsv() {
  curl -sf --max-time 10 "${PL_JM_URL}/jobs/overview" 2>/dev/null | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
for j in d.get('jobs', []):
    print('\t'.join([j['jid'], j['state'], j['name'], str(j.get('start-time', 0))]))
" 2>/dev/null
}

# pl_job_active_id "nombre" → jid del job activo (RUNNING/CREATED/INITIALIZING/RESTARTING) con ese nombre
pl_job_active_id() {
  pl_jobs_tsv | awk -F'\t' -v n="$1" '$3==n && ($2=="RUNNING"||$2=="CREATED"||$2=="INITIALIZING"||$2=="RESTARTING"){print $1; exit}'
}

# Último checkpoint de un job (por clave): imprime el directorio chk-N más reciente, o nada.
# Busca /opt/flink/checkpoints/<clave>/<jobid>/chk-N/_metadata (solo los COMPLETOS tienen _metadata).
pl_latest_checkpoint() {
  local key="$1"
  pl_jm_sh "find '${PL_CHK_BASE}/${key}' -path '*/chk-*/_metadata' -printf '%T@ %h\n' 2>/dev/null | sort -n | tail -1 | cut -d' ' -f2-" 2>/dev/null | tr -d '\r'
}

# Lanza un job con -D state.checkpoints.dir por job y, opcionalmente, restaurando de un checkpoint.
# pl_submit_job <script.py> <clave> [ruta_checkpoint]
pl_submit_job() {
  local script="$1" key="$2" chk="${3:-}" extra=""
  [[ -n "${chk}" ]] && extra="-s ${chk} "
  local cmd="nohup flink run ${extra}-Dstate.checkpoints.dir=file://${PL_CHK_BASE}/${key} -py /opt/flink/jobs/${script} > /tmp/${script%.py}.log 2>&1 &"
  pl_dry "docker exec jobmanager bash -c \"${cmd}\"" && return 0
  pl_jm_sh "${cmd}"
}

# Cancela un job por id
pl_cancel_job() {
  pl_dry "cancelar job $1" && return 0
  curl -s -X PATCH "${PL_JM_URL}/jobs/$1?mode=cancel" >/dev/null 2>&1
}

# Cancela todos los jobs activos
pl_cancel_all_jobs() {
  local jid state name start n=0
  while IFS=$'\t' read -r jid state name start; do
    [[ -z "${jid}" ]] && continue
    case "${state}" in RUNNING|CREATED|INITIALIZING|RESTARTING|SCHEDULED)
      pl_cancel_job "${jid}"; n=$((n + 1)) ;;
    esac
  done < <(pl_jobs_tsv)
  (( n > 0 )) && sleep 3
  return 0
}

# Espera a que todos los nombres de job indicados estén RUNNING. Devuelve 1 si hay timeout.
pl_wait_jobs_running() {
  local timeout="${1:-120}"; shift
  local elapsed=0 name all
  echo -n "    Esperando jobs RUNNING "
  while true; do
    all=1
    for name in "$@"; do
      pl_jobs_tsv | awk -F'\t' -v n="${name}" '$3==n && $2=="RUNNING"{f=1} END{exit !f}' || all=0
    done
    (( all == 1 )) && { echo -e " ${PL_GREEN}OK${PL_NC}"; return 0; }
    if (( elapsed >= timeout )); then echo -e " ${PL_YELLOW}timeout (${timeout}s)${PL_NC}"; return 1; fi
    echo -n "."; sleep 3; elapsed=$((elapsed + 3))
  done
}

# ── Estado del pipeline (marcador, cadena del simulador) ─────
pl_is_initialized() { [[ -f "${PL_MARKER}" ]]; }
pl_mark_initialized() { pl_state_init; date -u +%Y-%m-%dT%H:%M:%SZ > "${PL_MARKER}"; }
pl_reset_chain() { rm -f "${PL_CHAIN_FILE}"; }

# DESTRUCTIVO: cancela jobs, borra los checkpoints de todos los jobs, la cadena y el marcador,
# y detiene los procesos registrados. Los topics los recrea init_pipeline.sh después.
pl_wipe_state() {
  local entry key
  pl_cancel_all_jobs
  for entry in "${PL_JOBS[@]}"; do
    key="${entry%%|*}"
    pl_jm_sh "rm -rf '${PL_CHK_BASE}/${key}'" >/dev/null 2>&1 || true
  done
  pl_proc_stop_all
  pl_reset_chain
  rm -f "${PL_MARKER}"
}

# ── Procesos Python en segundo plano ────────────────────────
# Registro .state/procesos: líneas "nombre<TAB>log<TAB>comando"; pids en .state/pids/<nombre>.pid

pl_proc_register() {   # nombre log comando
  pl_state_init
  pl_proc_unregister "$1"
  printf '%s\t%s\t%s\n' "$1" "$2" "$3" >> "${PL_PROC_REGISTRY}"
}
pl_proc_unregister() {
  [[ -f "${PL_PROC_REGISTRY}" ]] || return 0
  local tmp="${PL_PROC_REGISTRY}.tmp"
  awk -F'\t' -v n="$1" '$1!=n' "${PL_PROC_REGISTRY}" > "${tmp}" && mv "${tmp}" "${PL_PROC_REGISTRY}"
}
# Campo (log|cmd) de un proceso registrado
pl_proc_field() {   # nombre campo(2=log,3=cmd)
  [[ -f "${PL_PROC_REGISTRY}" ]] || return 0
  awk -F'\t' -v n="$1" -v f="$2" '$1==n{print $f; exit}' "${PL_PROC_REGISTRY}"
}
pl_proc_names() { _pl_proc_migrate; [[ -f "${PL_PROC_REGISTRY}" ]] && cut -f1 "${PL_PROC_REGISTRY}" || true; }

# Patrón para detectar el proceso aunque lo haya lanzado el alumno en primer plano
_pl_proc_pattern() { local cmd="$1"; echo "${cmd##* }"; }

pl_proc_alive() {   # nombre [comando]
  local name="$1" cmd="${2:-}" pid
  [[ -z "${cmd}" ]] && cmd="$(pl_proc_field "${name}" 3)"
  if [[ -f "${PL_PID_DIR}/${name}.pid" ]]; then
    pid="$(cat "${PL_PID_DIR}/${name}.pid" 2>/dev/null)"
    [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null && return 0
  fi
  [[ -n "${cmd}" ]] && pgrep -f "$(_pl_proc_pattern "${cmd}")" >/dev/null 2>&1
}

# Arranca (si no corre ya) y registra un proceso. pl_proc_start nombre log comando
pl_proc_start() {
  local name="$1" log="$2" cmd="$3" pid
  pl_state_init
  if pl_proc_alive "${name}" "${cmd}"; then
    pl_proc_register "${name}" "${log}" "${cmd}"
    pl_info "${name} ya está corriendo"
    return 0
  fi
  pl_dry "arrancar ${name}: ${cmd}  (log ${log})" && return 0
  pl_activate_venv
  ( cd "${PL_ROOT}" && nohup bash -c "${cmd}" > "${log}" 2>&1 & echo $! > "${PL_PID_DIR}/${name}.pid" )
  pid="$(cat "${PL_PID_DIR}/${name}.pid")"
  pl_proc_register "${name}" "${log}" "${cmd}"
  sleep 3
  if kill -0 "${pid}" 2>/dev/null; then
    pl_ok "${name} corriendo (PID ${pid}) — log: ${log}"
  else
    pl_err "${name} se cayó al arrancar — revisa: tail ${log}"
    return 1
  fi
}

# Arranca un proceso por defecto (bridge, writer)
pl_proc_start_default() {
  local entry name log cmd
  for entry in "${PL_DEFAULT_PROCS[@]}"; do
    IFS='|' read -r name log cmd <<< "${entry}"
    [[ "${name}" == "$1" ]] && { pl_proc_start "${name}" "${log}" "${cmd}"; return; }
  done
  pl_err "Proceso desconocido: $1"; return 1
}

pl_proc_stop() {
  local name="$1" pid
  if [[ -f "${PL_PID_DIR}/${name}.pid" ]]; then
    pid="$(cat "${PL_PID_DIR}/${name}.pid" 2>/dev/null)"
    [[ -n "${pid}" ]] && kill "${pid}" 2>/dev/null || true
    rm -f "${PL_PID_DIR}/${name}.pid"
  fi
  pl_proc_unregister "${name}"
}
pl_proc_stop_all() { local n; for n in $(pl_proc_names); do pl_proc_stop "${n}"; done; }
