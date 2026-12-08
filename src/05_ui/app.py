"""
app.py - Dashboard Streamlit — ILERNA Smart-Industry (Hito 4)

Punto de entrada: configura la página, la barra lateral y reparte cada pestaña
a su módulo en views/. Los accesos a datos están en datasources.py y la configuración
(variables de entorno) en settings.py.

Pestañas (views/):
  📡 Tiempo Real       — realtime.py        Temperatura actual de cada máquina (InfluxDB)
  📈 Historial         — history.py         Serie temporal de temperatura normalizada
  ⚠️  Alertas          — alerts.py          Eventos con avg > 80°C
  🗄️  Lambda Query     — lambda_query.py    InfluxDB (hot) + RustFS NDJSON (cold) via DuckDB
  🤖 IA Anomalías      — ai_anomalies.py    Predicción con IsolationForest desde FastAPI
  🏥 Pipeline Health   — pipeline_health.py Estado de servicios, jobs Flink y topics Kafka
  🔐 Hash Chain        — hash_security.py   Integridad SHA256 por dispositivo (verified / DLQ)
  🔬 Modelos Avanzados — advanced_models.py Prophet, RandomForest, CUSUM, K-Means
  ❓ Ayuda            — ayuda.py           Arquitectura, endpoints FastAPI, comandos de arranque

Arquitectura Lambda:
  Hot path  → Flink → InfluxDB                    (segundos de latencia, últimas horas)
  Cold path → kafka_to_rustfs.py → RustFS (NDJSON)  (minutos de latencia, histórico)
  Query layer → DuckDB UNION ALL                  (visión unificada en tiempo real)

Uso:
  alias ``ui`` (devcontainer) o
  streamlit run src/05_ui/app.py --server.port 8501
  Puerto 8501. Los imports (settings, datasources, style, views) son relativos
  a este directorio, por lo que debe ejecutarse con ``streamlit run``.

Variables de entorno (ver settings.py):
  INFLUX_URL, INFLUX_TOKEN, INFLUX_ORG, INFLUX_BUCKET, S3_ENDPOINT, S3_ACCESS_KEY,
  S3_SECRET_KEY, S3_BUCKET, ALERT_THRESHOLD, REFRESH_SECONDS, FASTAPI_URL,
  FLINK_URL, KAFKA_BROKER.

Entradas: InfluxDB (hot), RustFS por DuckDB (cold), API FastAPI :8000, API REST
de Flink :8081 y topics Kafka 'sensors_verified' / 'sensors_invalid'.

Auto-refresco: solo las pestañas en vivo (Tiempo Real, Historial, Alertas,
Pipeline Health, Hash Chain) y el estado de servicios se refrescan; Lambda,
IA y Modelos Avanzados se ejecutan bajo demanda.
"""

import streamlit as st

from datasources import check_services
from settings import ALERT_THRESHOLD, INFLUX_URL, REFRESH_SEC
from style import FAVICON, aplicar_estilo, pie_ilerna
from views import (
    advanced_models,
    ai_anomalies,
    alerts,
    ayuda,
    hash_security,
    history,
    lambda_query,
    pipeline_health,
    realtime,
)

# ── Página ────────────────────────────────────────────────────
st.set_page_config(
    page_title="ILERNA Smart-Industry",
    page_icon=str(FAVICON),
    layout="wide",
)
aplicar_estilo()
st.title("🏭 ILERNA Smart-Industry — Monitor de Temperatura")

# ── Auto-refresco por fragmentos ──────────────────────────────
# En vez de dormir y relanzar TODO el script (lo que bloqueaba la UI, repetía
# todas las consultas y borraba los resultados de los botones), solo las zonas
# "en vivo" se refrescan cada REFRESH_SEC. El resto reacciona solo a la interacción.
auto_refresh = st.session_state.get("auto_refresh", True)


def live(fn):
    """Envuelve fn en un fragmento que se refresca solo si el auto-refresco está activo.

    Args:
        fn: Función de Streamlit (p. ej. el ``render`` de una vista).

    Returns:
        Fragmento de Streamlit (``st.fragment``) con ``run_every=REFRESH_SEC``
        si el auto-refresco está activo, o sin refresco periódico en caso contrario.
    """
    return st.fragment(run_every=REFRESH_SEC if auto_refresh else None)(fn)


def _service_status() -> None:
    """Pinta en la barra lateral un indicador verde/rojo por servicio (FastAPI, Flink, Kafka, InfluxDB)."""
    for name, ok in check_services().items():
        st.caption(("🟢" if ok else "🔴") + f" {name}")


# ── Sidebar ───────────────────────────────────────────────────
with st.sidebar:
    st.header("⚙️ Opciones")
    range_min = st.slider("Ventana Tiempo Real (min)", 1, 120, 15,
                         help="Solo afecta a la pestaña 📡 Tiempo Real. Las demás pestañas tienen su propio selector.")
    st.toggle("Auto-refresco", value=True, key="auto_refresh")
    if st.button("🔄 Refrescar"):
        st.rerun()
    st.divider()
    st.caption(f"Umbral alerta: **{ALERT_THRESHOLD}°C**")
    st.caption(f"InfluxDB: `{INFLUX_URL}`")
    st.divider()
    st.markdown("**Estado servicios**")
    live(_service_status)()


# ── Pestañas ──────────────────────────────────────────────────
tab_rt, tab_hist, tab_alerts, tab_lambda, tab_ai, tab_health, tab_hash, tab_advanced, tab_help = st.tabs([
    "📡 Tiempo Real",
    "📈 Historial",
    "⚠️  Alertas",
    "🗄️  Lambda Query",
    "🤖 IA Anomalías",
    "🏥 Pipeline Health",
    "🔐 Hash Chain",
    "🔬 Modelos Avanzados",
    "❓ Ayuda",
])

with tab_rt:
    live(realtime.render)(range_min)
with tab_hist:
    live(history.render)()
with tab_alerts:
    live(alerts.render)()
with tab_lambda:
    lambda_query.render()
with tab_ai:
    ai_anomalies.render()
with tab_health:
    live(pipeline_health.render)()
with tab_hash:
    live(hash_security.render)()
with tab_advanced:
    advanced_models.render()
with tab_help:
    ayuda.render()

pie_ilerna()
