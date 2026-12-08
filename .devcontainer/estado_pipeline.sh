#!/usr/bin/env bash
# ─────────────────────────────────────────────
# estado_pipeline.sh — Panel de estado del pipeline en una sola pantalla
#
# Qué hace: muestra contenedores, jobs Flink (estado, tiempo en marcha, último checkpoint y
#           su antigüedad), procesos Python de .state/procesos (vivo/caído), mensajes por
#           topic y lag de los consumer groups, si existe la cadena de hashes del
#           simulador, el final de .state/reanudar.log y una pista de "qué hacer ahora".
# Uso:      pipeline-status     (alias de: bash .devcontainer/estado_pipeline.sh)
# Variables: PL_JM_URL (REST de Flink, por defecto http://jobmanager:8081)
# ─────────────────────────────────────────────
set -uo pipefail
# shellcheck source=pipeline_lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/pipeline_lib.sh"

HINTS=()
echo ""
echo -e "${PL_CYAN}═══ ESTADO DEL PIPELINE ═══${PL_NC}   $(date '+%Y-%m-%d %H:%M:%S')"

# ── Contenedores ────────────────────────────────────────────
echo ""
echo "── Contenedores"
PROJECT=""
WS="$(pl_cid workspace)"
[[ -n "${WS}" ]] && PROJECT="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "${WS}" 2>/dev/null)"
if [[ -n "${PROJECT}" ]]; then
  docker ps -a --filter "label=com.docker.compose.project=${PROJECT}" \
    --format 'table {{.Label "com.docker.compose.service"}}\t{{.Status}}' | sed 's/^/  /'
else
  docker ps -a --format 'table {{.Names}}\t{{.Status}}' 2>/dev/null | sed 's/^/  /' || echo "  (docker no disponible)"
fi
[[ -z "$(pl_jm_id)" ]] && HINTS+=("El jobmanager no está corriendo: espera unos segundos o revisa 'dps'.")

# ── Jobs Flink ──────────────────────────────────────────────
echo ""
echo "── Jobs Flink (último checkpoint)"
PL_JM_URL="${PL_JM_URL}" python3 - <<'PY' || echo "  (jobmanager no responde en ${PL_JM_URL})"
import json, os, sys, time, urllib.request

base = os.environ["PL_JM_URL"]
def get(path):
    with urllib.request.urlopen(base + path, timeout=5) as r:
        return json.load(r)

try:
    jobs = get("/jobs/overview")["jobs"]
except Exception:
    sys.exit(1)

def fmt(sec):
    sec = int(sec)
    if sec < 60:   return f"{sec}s"
    if sec < 3600: return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"

active = [j for j in jobs if j["state"] not in ("CANCELED", "FINISHED")]
if not active:
    print("  (ningún job activo)")
print(f"  {'JOB':<30} {'ESTADO':<11} {'UPTIME':<8} {'CHECKPOINT':<14}")
for j in sorted(active, key=lambda j: j["name"]):
    up = fmt(j.get("duration", 0) / 1000) if j["state"] == "RUNNING" else "-"
    chk = "-"
    try:
        c = get(f"/jobs/{j['jid']}/checkpoints")
        done = (c.get("latest") or {}).get("completed")
        if done:
            age = time.time() - done["latest_ack_timestamp"] / 1000
            chk = f"chk-{done['id']} (hace {fmt(age)})"
        else:
            chk = "ninguno aún"
    except Exception:
        pass
    print(f"  {j['name'][:30]:<30} {j['state']:<11} {up:<8} {chk}")
PY
for entry in "${PL_JOBS[@]}"; do
  IFS='|' read -r key script name <<< "${entry}"
  [[ -z "$(pl_job_active_id "${name}" 2>/dev/null)" ]] && HINTS+=("Job ${name} no está corriendo → pipeline-resume")
done

# ── Procesos Python ─────────────────────────────────────────
echo ""
echo "── Procesos en background (.state/procesos)"
NAMES="$(pl_proc_names)"
if [[ -z "${NAMES}" ]]; then
  echo "  (registro vacío)"
else
  for n in ${NAMES}; do
    if pl_proc_alive "${n}"; then echo -e "  ${PL_GREEN}vivo ${PL_NC} ${n}  ($(pl_proc_field "${n}" 3))"
    else echo -e "  ${PL_RED}caído${PL_NC} ${n}  ($(pl_proc_field "${n}" 3))"; HINTS+=("Proceso ${n} caído → pipeline-resume")
    fi
  done
fi

# ── Kafka ───────────────────────────────────────────────────
echo ""
echo "── Topics (mensajes) y consumer groups (lag)"
RP="$(pl_rp_id)"
if [[ -n "${RP}" ]]; then
  for t in "${PL_TOPICS[@]}"; do printf "  %-18s %s\n" "${t}" "$(pl_topic_count "${t}")"; done
  for g in $(timeout 10 docker exec "${RP}" rpk group list 2>/dev/null | awk 'NR>1{print $1}'); do
    lag="$(timeout 10 docker exec "${RP}" rpk group describe "${g}" 2>/dev/null | awk '/TOTAL-LAG/{print $2}')"
    printf "  group %-28s lag=%s\n" "${g}" "${lag:-?}"
  done
else
  echo "  (redpanda no encontrado)"
fi

# ── Cadena de hashes y reanudación ──────────────────────────
echo ""
echo "── Simulador y reanudación"
if [[ -f "${PL_CHAIN_FILE}" ]]; then echo "  Cadena de hashes: presente (${PL_CHAIN_FILE})"
else echo "  Cadena de hashes: no existe (el simulador empezará en GENESIS)"; fi
if pl_is_initialized; then echo "  Pipeline inicializado: $(cat "${PL_MARKER}")"
else echo "  Pipeline inicializado: NO"; HINTS+=("Primera vez: source .devcontainer/init_pipeline.sh"); fi
if [[ -f "${PL_RESUME_LOG}" ]]; then
  echo "  Últimas líneas de .state/reanudar.log:"
  tail -n 5 "${PL_RESUME_LOG}" | sed 's/^/    | /'
fi

# ── Qué hacer ahora ─────────────────────────────────────────
echo ""
echo -e "${PL_CYAN}── Qué hacer ahora${PL_NC}"
if (( ${#HINTS[@]} == 0 )); then
  echo "  Todo en marcha. Si no lo has hecho: sim (simulador), api, ui."
else
  for h in "${HINTS[@]}"; do echo "  · ${h}"; done
  echo "  · Si 'pipeline-resume' no lo arregla: pipeline-reset (empieza de cero, pide confirmación)"
fi
echo ""
