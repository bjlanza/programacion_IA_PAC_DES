#!/usr/bin/env bash
# ─────────────────────────────────────────────
# resume_pipeline.sh — Reanuda el pipeline tras parar/reanudar el Codespace (NO borra datos)
#
# Qué hace: (1) espera a redpanda, jobmanager, taskmanager e influxdb, (2) crea topics y
#           bucket solo si faltan (y reaplica INFLUX_RETENTION al bucket de InfluxDB), (3) relanza cada job Flink que no esté corriendo,
#           restaurándolo desde su último checkpoint (offsets Kafka + estado del hash
#           verifier) o de cero si no hay ninguno, (4) decide qué hacer con la cadena de
#           hashes del simulador, (5) relanza los procesos Python en background (bridge,
#           writer y los de .state/procesos) y (6) imprime un resumen.
# Uso:      pipeline-resume [--sin-procesos] [--dry-run]
#           bash .devcontainer/resume_pipeline.sh [--sin-procesos] [--dry-run]
#           Lo lanza solo postStartCommand si existe .state/pipeline_inicializado
#           (log en .state/reanudar.log).
# Variables: PL_JM_URL (REST de Flink), WAIT_TIMEOUT (s, por defecto 180)
# ─────────────────────────────────────────────
set -euo pipefail

SIN_PROCESOS=0
export PL_DRY_RUN=0
for arg in "$@"; do
  case "${arg}" in
    --sin-procesos) SIN_PROCESOS=1 ;;
    --dry-run)      PL_DRY_RUN=1 ;;
    -h|--help)      sed -n 2,16p "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "Opción desconocida: ${arg} (usa --sin-procesos o --dry-run)"; exit 2 ;;
  esac
done

# shellcheck source=pipeline_lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/pipeline_lib.sh"
pl_activate_venv
pl_state_init

echo ""
echo "╔══════════════════════════════════════════════════════╗"
echo "║     ILERNA - Reanudando pipeline (sin borrar datos)  ║"
echo "╚══════════════════════════════════════════════════════╝"
[[ "${PL_DRY_RUN}" == "1" ]] && echo "    (modo --dry-run: solo muestra lo que haría)"
echo "    $(date '+%Y-%m-%d %H:%M:%S')"
echo ""

if ! pl_is_initialized; then
  pl_warn "El pipeline nunca se inicializó en este Codespace."
  echo "    Ejecuta primero:  source .devcontainer/init_pipeline.sh"
  exit 1
fi

# ── 1. Infraestructura ──────────────────────────────────────
echo ">>> [1/5] Esperando a la infraestructura..."
pl_wait_infra "${WAIT_TIMEOUT:-180}" || exit 1

# ── 2. Topics y bucket (solo crear si faltan) ───────────────
echo ""
echo ">>> [2/5] Comprobando topics y bucket (sin borrar nada)..."
pl_ensure_topics || true
pl_ensure_bucket 0
pl_ensure_influx_retention

# ── 3. Jobs Flink ───────────────────────────────────────────
echo ""
echo ">>> [3/5] Jobs Flink..."
declare -A JOB_STATUS=()
VERIFIER_FRESH=0
SUBMITTED=()
for entry in "${PL_JOBS[@]}"; do
  IFS='|' read -r key script name <<< "${entry}"
  jid="$(pl_job_active_id "${name}" || true)"
  if [[ -n "${jid}" ]]; then
    JOB_STATUS[${key}]="ya corría (${jid:0:8})"
    pl_info "${name}: ya corría"
    continue
  fi
  chk="$(pl_latest_checkpoint "${key}" || true)"
  if [[ -n "${chk}" ]]; then
    JOB_STATUS[${key}]="restaurado desde $(basename "${chk}")"
    pl_info "${name}: restaurando desde ${chk}"
  else
    JOB_STATUS[${key}]="arrancado de cero (sin checkpoint)"
    [[ "${key}" == "hash_verifier" ]] && VERIFIER_FRESH=1
    pl_warn "${name}: no hay checkpoint, arranque de cero"
  fi
  pl_submit_job "${script}" "${key}" "${chk}" || pl_warn "Fallo al enviar ${script} (ver /tmp/${script%.py}.log en el jobmanager)"
  SUBMITTED+=("${name}")
  sleep 4
done
if (( ${#SUBMITTED[@]} > 0 )) && [[ "${PL_DRY_RUN}" != "1" ]]; then
  pl_wait_jobs_running 120 "${SUBMITTED[@]}" || pl_warn "Algún job no llegó a RUNNING: revisa 'pipeline-status' y 'flink-logs'"
fi

# ── 4. Cadena de hashes del simulador ───────────────────────
# Con checkpoint: el verifier recupera su ValueState y los offsets de Kafka; los mensajes
# posteriores al checkpoint se reprocesan (at-least-once) y el estado queda consistente
# con el fichero de la cadena del simulador, así que NO se toca.
# Sin checkpoint: el verifier empieza en 'earliest'. Si sensors_raw conserva mensajes, los
# reprocesa todos y reconstruye su estado, así que la cadena existente sigue siendo válida
# (si la borráramos, el simulador empezaría en GENESIS y todo iría al DLQ). Solo si
# sensors_raw está vacío la cadena vieja no tiene sentido y se reinicia.
echo ""
echo ">>> [4/5] Cadena de hashes del simulador..."
CHAIN_NOTE="sin cambios"
if [[ "${VERIFIER_FRESH}" == "1" ]]; then
  RAW_COUNT="$(pl_topic_count sensors_raw)"
  if [[ "${RAW_COUNT}" -gt 0 ]]; then
    CHAIN_NOTE="conservada (el verifier reconstruye su estado releyendo ${RAW_COUNT} mensajes de sensors_raw)"
    pl_warn "Hash verifier sin checkpoint: reprocesará sensors_raw desde el principio (habrá duplicados en sensors_verified/sensors_invalid)."
  elif [[ -f "${PL_CHAIN_FILE}" ]]; then
    pl_dry "borrar ${PL_CHAIN_FILE}" || pl_reset_chain
    CHAIN_NOTE="REINICIADA (verifier de cero y sensors_raw vacío)"
    pl_warn "Cadena del simulador reiniciada. Si 'sim' estaba corriendo, páralo (Ctrl+C) y vuelve a lanzarlo."
  fi
else
  if [[ -f "${PL_CHAIN_FILE}" ]]; then CHAIN_NOTE="conservada (coherente con el checkpoint del verifier)"; fi
  pl_info "Cadena: ${CHAIN_NOTE}"
fi

# ── 5. Procesos Python en background ────────────────────────
echo ""
echo ">>> [5/5] Procesos Python en background..."
declare -A PROC_STATUS=()
if [[ "${SIN_PROCESOS}" == "1" ]]; then
  pl_info "--sin-procesos: no se relanza nada"
else
  # Unión de los registrados en .state/procesos y los por defecto (bridge, writer)
  ALL_PROCS=()
  for entry in "${PL_DEFAULT_PROCS[@]}"; do
    IFS='|' read -r pname plog pcmd <<< "${entry}"
    ALL_PROCS+=("${pname}|${plog}|${pcmd}")
  done
  for pname in $(pl_proc_names); do
    case " ${ALL_PROCS[*]%%|*} " in *" ${pname} "*) continue ;; esac
    ALL_PROCS+=("${pname}|$(pl_proc_field "${pname}" 2)|$(pl_proc_field "${pname}" 3)")
  done
  for entry in "${ALL_PROCS[@]}"; do
    IFS='|' read -r pname plog pcmd <<< "${entry}"
    if pl_proc_alive "${pname}" "${pcmd}"; then
      PROC_STATUS[${pname}]="ya corría"
      pl_proc_register "${pname}" "${plog}" "${pcmd}"
      pl_info "${pname}: ya corría"
    elif pl_proc_start "${pname}" "${plog}" "${pcmd}"; then
      PROC_STATUS[${pname}]="relanzado"
    else
      PROC_STATUS[${pname}]="FALLÓ (tail ${plog})"
    fi
  done
fi

# ── Resumen ─────────────────────────────────────────────────
echo ""
echo "╔══════════════════════════════════════════════════════╗"
echo "║  Resumen de la reanudación                           ║"
echo "╚══════════════════════════════════════════════════════╝"
printf "  %-28s %s\n" "JOB FLINK" "RESULTADO"
for entry in "${PL_JOBS[@]}"; do
  IFS='|' read -r key script name <<< "${entry}"
  printf "  %-28s %s\n" "${name}" "${JOB_STATUS[${key}]:-?}"
done
echo ""
printf "  %-28s %s\n" "PROCESO" "RESULTADO"
for pname in "${!PROC_STATUS[@]}"; do printf "  %-28s %s\n" "${pname}" "${PROC_STATUS[${pname}]}"; done
[[ ${#PROC_STATUS[@]} -eq 0 ]] && echo "  (ninguno)"
echo ""
echo "  Cadena de hashes: ${CHAIN_NOTE}"
echo ""
echo "  Siguientes pasos:"
echo "    · pipeline-status → comprueba jobs, checkpoints y procesos"
echo "    · sim             → arranca el simulador (si no estaba corriendo)"
echo "    · Hay duplicados puntuales tras reanudar (Kafka sink at-least-once): es normal."
echo "    · Si algo no cuadra: pipeline-reset (borra topics y estado, empieza de cero)"
echo ""
