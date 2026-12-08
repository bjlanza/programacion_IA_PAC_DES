#!/usr/bin/env bash
# ─────────────────────────────────────────────
# init_pipeline.sh — Inicializa el pipeline la PRIMERA vez (topics, bucket, jobs Flink, aliases)
#
# Qué hace: (1) recrea los topics Kafka de Redpanda, (2) crea el bucket de RustFS y
#           purga datos con esquema antiguo, (3) cancela los jobs Flink anteriores, borra
#           sus checkpoints y lanza los 3 jobs nuevos (normalización, hash-chain,
#           analítica) con su directorio de checkpoints, (4) arranca rustfs-writer
#           (cold path), (5) escribe .state/pipeline_inicializado, instala opcionalmente el
#           AWS CLI (setup_s3_cli.sh) y define los aliases (sim, ui, reanudar, estado, ...).
#           Si el pipeline YA estaba inicializado NO purga nada por sorpresa: pregunta si se
#           quiere reanudar (opción por defecto, no borra datos) o reiniciar de cero.
# Uso:      source .devcontainer/init_pipeline.sh            (primera vez; con `source`
#           para que los aliases queden activos en la shell)
#           reset-pipeline [--yes]   (alias de `source ... init_pipeline.sh --reset`: borra
#           topics, checkpoints y cadena, pide escribir SI salvo con --yes)
# Variables: SIM_CHAIN_STATE (cadena de hashes del simulador; por defecto
#           .state/sim_chain_state.json en la raíz del repo)
# ─────────────────────────────────────────────
# ── Entorno Python (uv) y funciones compartidas ──
_INIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=pipeline_lib.sh
source "${_INIT_DIR}/pipeline_lib.sh"
pl_activate_venv

GREEN="${PL_GREEN}"; YELLOW="${PL_YELLOW}"; RED="${PL_RED}"; CYAN="${PL_CYAN}"; NC="${PL_NC}"

# ── Argumentos y decisión: iniciar / reanudar / reiniciar ────
_INIT_RESET=0; _INIT_YES=0; _INIT_MODE="init"
for _a in "$@"; do
  case "${_a}" in
    --reset) _INIT_RESET=1 ;;
    --yes|-y) _INIT_YES=1 ;;
  esac
done

if [[ "${_INIT_RESET}" == "1" ]]; then
  _INIT_MODE="init"
  if [[ "${_INIT_YES}" != "1" ]]; then
    echo -e "${YELLOW}⚠️  reset-pipeline BORRA los topics Kafka, los checkpoints de Flink y la cadena de hashes.${NC}"
    echo "    (InfluxDB y el datalake de RustFS no se tocan.)"
    read -r -p "    ¿Seguro? escribe SI para continuar: " _ANS
    if [[ "${_ANS}" != "SI" ]]; then
      echo "    Cancelado. No se ha borrado nada."
      return 0 2>/dev/null || exit 0
    fi
  fi
elif pl_is_initialized; then
  # Decisión de diseño: volver a ejecutar init en un pipeline ya inicializado era la forma
  # más fácil de perder datos sin querer. Por defecto se reanuda (no destructivo).
  echo -e "${YELLOW}ℹ️  El pipeline ya estaba inicializado (.state/pipeline_inicializado).${NC}"
  _INIT_MODE="resume"
  if [[ -t 0 ]]; then
    echo "    Enter = reanudar sin borrar nada (recomendado) · escribe 'reset' para empezar de cero"
    read -r -p "    > " _ANS
    if [[ "${_ANS}" == "reset" ]]; then
      read -r -p "    ¿Seguro? escribe SI para borrar topics, checkpoints y cadena: " _ANS
      if [[ "${_ANS}" == "SI" ]]; then _INIT_MODE="init"; else echo "    Cancelado. No se ha borrado nada."; return 0 2>/dev/null || exit 0; fi
    fi
  fi
fi

echo ""
echo "╔══════════════════════════════════════════════════════╗"
echo "║     ILERNA - Inicializando pipeline de datos...     ║"
echo "╚══════════════════════════════════════════════════════╝"
echo ""

_ip_full_init() {
  # ── 1. Topics Redpanda ─────────────────────────────────────
  echo ">>> [1/4] Recreando topics Kafka (purga mensajes de sesiones anteriores)..."
  # Antes de purgar: cancela jobs y borra sus checkpoints (sus offsets ya no valdrían)
  pl_wipe_state
  pl_recreate_topics
  # La cadena hash empieza de cero junto con los topics y el estado de Flink.
  # Si 'sim' ya estaba corriendo, reinícialo después (Ctrl+C y 'sim').
  pl_reset_chain

  # ── 2. Bucket RustFS ───────────────────────────────────────
  echo ""
  echo ">>> [2/4] Creando bucket RustFS y purgando archivos con schema incorrecto..."
  pl_ensure_bucket 1
  # (El servidor S3 es RustFS: no incluye el cliente `mc`; el bucket se crea con boto3.)

  # ── 3. Jobs Flink ──────────────────────────────────────────
  echo ""
  echo ">>> [3/4] Lanzando jobs Flink (con checkpoints cada 30 s en ${PL_CHK_BASE}/<job>)..."
  local entry key script name idx=0 names=()
  if [[ -n "$(pl_jm_id)" ]]; then
    for entry in "${PL_JOBS[@]}"; do
      IFS='|' read -r key script name <<< "${entry}"
      idx=$((idx + 1))
      echo -n "    [${idx}/${#PL_JOBS[@]}] Enviando ${script}..."
      pl_submit_job "${script}" "${key}" "" \
        && echo -e " ${GREEN}✅${NC}" \
        || echo -e " ${YELLOW}⚠️  (ver /tmp/${script%.py}.log en el jobmanager)${NC}"
      names+=("${name}")
      sleep 4
    done
    pl_wait_jobs_running 90 "${names[@]}" || echo -e "    ${YELLOW}⚠️  Timeout — verifica con: estado${NC}"
  else
    echo -e "    ${YELLOW}⚠️  jobmanager no encontrado${NC}"
  fi

  # ── 4. RustFS writer (cold path) ───────────────────────────
  echo ""
  echo ">>> [4/4] Arrancando rustfs-writer (cold path)..."
  pl_proc_start_default rustfs-writer || true

  pl_mark_initialized
}

if [[ "${_INIT_MODE}" == "init" ]]; then
  _ip_full_init
else
  bash "${_INIT_DIR}/resume_pipeline.sh" || true
fi
unset -f _ip_full_init

# ── Herramientas S3 opcionales (nunca bloquean el pipeline) ──
# AWS CLI con perfil "rustfs" + función `s3`, y cliente web s3manager en :19002.
echo ""
echo ">>> Herramientas S3 (opcionales: si fallan, solo avisan)..."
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
  # Cancela los jobs y los relanza RESTAURANDO desde su último checkpoint (no pierde estado ni offsets)
  echo ">>> Cancelando jobs existentes..."
  source /workspaces/programacion_IA_PAC_DES/.devcontainer/pipeline_lib.sh
  pl_cancel_all_jobs
  bash /workspaces/programacion_IA_PAC_DES/.devcontainer/resume_pipeline.sh --sin-procesos
  echo ">>> Estado:"
  flink-jobs
}

# Reanudar tras parar/reanudar el Codespace (no borra datos) y estado de todo el pipeline
alias reanudar='bash /workspaces/programacion_IA_PAC_DES/.devcontainer/resume_pipeline.sh'
alias resume='bash /workspaces/programacion_IA_PAC_DES/.devcontainer/resume_pipeline.sh'
alias estado='bash /workspaces/programacion_IA_PAC_DES/.devcontainer/estado_pipeline.sh'
# DESTRUCTIVO: topics + checkpoints + cadena de hashes; pide escribir SI (o usa --yes)
alias reset-pipeline='source /workspaces/programacion_IA_PAC_DES/.devcontainer/init_pipeline.sh --reset'
# Detiene procesos en background registrados en .state/procesos (bridge, rustfs-writer, ...)
procesos-parar() {
  source /workspaces/programacion_IA_PAC_DES/.devcontainer/pipeline_lib.sh
  local n
  if [[ $# -eq 0 ]]; then echo "Uso: procesos-parar <nombre>|todos   (registrados: $(pl_proc_names | tr '\n' ' '))"; return 0; fi
  if [[ "$1" == "todos" ]]; then pl_proc_stop_all; echo "Procesos detenidos"; return 0; fi
  for n in "$@"; do pl_proc_stop "${n}" && echo "${n} detenido"; done
}
# bridge y rustfs-writer: si ya corren en background (p. ej. relanzados por `reanudar`) no
# se duplican (un segundo bridge duplicaría mensajes en sensors_raw).
_bg_guard() {
  source /workspaces/programacion_IA_PAC_DES/.devcontainer/pipeline_lib.sh
  if pl_proc_alive "$1" "$2"; then
    echo "$1 ya está corriendo (background). Log: $(pl_proc_field "$1" 2). Para pararlo: procesos-parar $1"
    return 1
  fi
}
bridge() { _bg_guard bridge "python src/01_ingestion/mqtt_to_redpanda_bridge.py" || return 0; python src/01_ingestion/mqtt_to_redpanda_bridge.py "$@"; }
rustfs-writer() { _bg_guard rustfs-writer "python src/03_storage/kafka_to_rustfs.py" || return 0; python src/03_storage/kafka_to_rustfs.py "$@"; }

alias sim='python src/01_ingestion/sensor_simulator.py --machines 5 --fault-rate 0.1'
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
  flink-restart  → Cancela y relanza los 3 jobs Flink restaurando su último checkpoint
  tm-health      → Restarts, OOM y recursos del TaskManager
  resources      → CPU, RAM, disco y stats de contenedores
  prom-targets   → Estado de los targets de Prometheus (UI en :19090/targets)
  verify         → Verificación completa del pipeline
  mqtt-sub       → Suscribe a sensors/telemetry
  reanudar       → Tras parar/reanudar el Codespace: relanza jobs (desde checkpoint) y procesos, SIN borrar datos (--sin-procesos, --dry-run)
  resume         → Sinónimo de reanudar
  estado         → Panel: contenedores, jobs, checkpoints, procesos, topics y qué hacer ahora
  reset-pipeline → DESTRUCTIVO: borra topics, checkpoints y cadena y reinicia de cero (pide SI; --yes)
  procesos-parar → Detiene procesos en background (procesos-parar bridge | todos)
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
if pl_is_initialized; then
  echo "    Tras parar/reanudar el Codespace: la reanudación es automática (log: .state/reanudar.log). Comprueba con: estado"
fi
echo "    Aliases disponibles: reanudar | estado | reset-pipeline | sim | bridge | rustfs-writer | rustfs-status | rustfs-log | compact | s3 | s3web | dps | dc | api | ui | docs | nb | flink-run | flink-list | flink-jobs | flink-restart | mqtt-sub | prom-targets | verify | aliases"
echo ""
