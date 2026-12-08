"""Pestaña 🏥 Pipeline Health: servicios, jobs Flink y topics Kafka.

Vista del dashboard Streamlit (src/05_ui/app.py). Comprueba por HTTP FastAPI,
InfluxDB, Flink, RustFS, Prometheus, Grafana y Redpanda, lista los jobs de Flink con su estado, la existencia de
los topics 'sensors_raw', 'sensors_clean', 'sensors_verified' y 'sensors_invalid',
los recursos del clúster Flink y las notificaciones que Grafana envía a la API
(webhook). Se refresca automáticamente.

Variables de entorno (vía settings.py): INFLUX_URL, S3_ENDPOINT, FASTAPI_URL, FLINK_URL,
PROMETHEUS_URL, GRAFANA_URL, REDPANDA_ADMIN_URL.
"""

import pandas as pd
import requests
import streamlit as st

from settings import (
    INFLUX_URL,
    S3_ENDPOINT,
    FASTAPI_URL,
    FLINK_URL,
    PROMETHEUS_URL,
    GRAFANA_URL,
    REDPANDA_ADMIN_URL,
)
from datasources import (
    get_flink_jobs,
    get_grafana_notifications,
    get_kafka_offsets,
    get_topic_stats,
    check_http_service,
)


def render() -> None:
    """Dibuja la pestaña: servicios, jobs Flink, topics Kafka, recursos de Flink y notificaciones de Grafana."""
    st.subheader("🏥 Estado del Pipeline")

    if st.button("🔄 Actualizar estado", key="refresh_health"):
        st.rerun()

    # ── Servicios ────────────────────────────────────────────
    st.markdown("### Servicios")
    services = {
        "FastAPI":    FASTAPI_URL + "/health",
        "InfluxDB":   INFLUX_URL + "/health",
        "Flink":      FLINK_URL + "/overview",
        "RustFS":     f"http://{S3_ENDPOINT}/health",
        "Prometheus": PROMETHEUS_URL + "/-/ready",
        "Grafana":    GRAFANA_URL + "/api/health",
        "Redpanda":   REDPANDA_ADMIN_URL + "/v1/status/ready",
    }
    items = list(services.items())
    for ini in range(0, len(items), 4):
        svc_cols = st.columns(4)
        for col, (name, url) in zip(svc_cols, items[ini:ini + 4]):
            with col:
                ok, detalle = check_http_service(url)
                if ok:
                    st.success(f"🟢 **{name}**\n\nOK")
                else:
                    st.error(f"🔴 **{name}**\n\n{detalle if detalle != 'Sin respuesta' else 'No disponible'}")

    st.divider()

    # ── Jobs Flink ───────────────────────────────────────────
    st.markdown("### Jobs Flink")
    jobs = get_flink_jobs()
    if not jobs:
        st.warning("No se puede conectar con Flink JobManager (`jobmanager:8081`)")
    else:
        jobs_df = pd.DataFrame(jobs)
        # Colorear estado
        def _color_estado(val):
            """Estilo CSS de la celda de estado: verde si RUNNING, rojo si FAILED, gris si CANCELED."""
            if val == "RUNNING":
                return "background-color: #1a4a1a; color: #4caf50"
            if val == "FAILED":
                return "background-color: #4a1a1a; color: #f44336"
            if val == "CANCELED":
                return "background-color: #3a3a3a; color: #bdbdbd"
            return ""

        st.dataframe(
            jobs_df.style.map(_color_estado, subset=["estado"]),
            width='stretch',
            hide_index=True,
        )

        running = sum(1 for j in jobs if j["estado"] == "RUNNING")
        failed   = sum(1 for j in jobs if j["estado"] == "FAILED")
        canceled = sum(1 for j in jobs if j["estado"] == "CANCELED")
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Jobs RUNNING", running)
        c2.metric("Jobs FAILED",  failed,  delta=f"-{failed}" if failed else None, delta_color="inverse")
        c3.metric("Jobs CANCELED", canceled,
                  help="Normal tras flink-restart o pipeline-reset: los jobs antiguos quedan CANCELED.")
        c4.metric("Jobs total",   len(jobs))

    st.divider()

    # ── Topics Kafka ─────────────────────────────────────────
    st.markdown("### Topics Kafka (Redpanda)")
    topics_check = ["sensors_raw", "sensors_clean", "sensors_verified", "sensors_invalid"]
    offsets = get_kafka_offsets(topics_check)
    if all(v["estado"] == "sin conexión" for v in offsets.values()):
        st.warning("No se puede conectar con Redpanda (`redpanda:29092`)")
    else:
        stats = get_topic_stats(tuple(topics_check))
        topic_rows = []
        for t, info in offsets.items():
            s = stats.get(t, {})
            n = s.get("mensajes")
            lag = s.get("lag") or {}
            topic_rows.append({
                "topic": t,
                "particiones": info["particiones"],
                "estado": info["estado"],
                "mensajes": f"{n:,}" if n is not None else "—",
                "lag por consumer group": ", ".join(f"{g}: {v:,}" for g, v in lag.items()) or "—",
            })
        st.dataframe(pd.DataFrame(topic_rows), width='stretch', hide_index=True)

    st.divider()

    # ── Flink overview ───────────────────────────────────────
    st.markdown("### Recursos Flink")
    try:
        ov = requests.get(f"{FLINK_URL}/overview", timeout=3).json()
        r1, r2, r3, r4 = st.columns(4)
        r1.metric("Task Slots totales",      ov.get("slots-total", "?"))
        r2.metric("Task Slots disponibles",  ov.get("slots-available", "?"))
        r3.metric("TaskManagers",            ov.get("taskmanagers", "?"))
        r4.metric("Jobs en ejecución",       ov.get("jobs-running", "?"))
    except Exception:
        st.info("Flink overview no disponible")

    st.divider()

    # ── Notificaciones de Grafana ────────────────────────────
    st.markdown("### Notificaciones de Grafana")
    notifs = get_grafana_notifications(50)
    if notifs is None:
        st.info("API no disponible")
    elif not notifs:
        st.info("Aún no hay notificaciones: Grafana avisa a la API cuando una regla salta")
    else:
        filas = []
        for n in notifs:
            labels = n.get("labels") or {}
            annotations = n.get("annotations") or {}
            hora = pd.to_datetime(n.get("received_at"), utc=True, errors="coerce")
            filas.append({
                "hora": hora.strftime("%H:%M:%S") if pd.notna(hora) else "—",
                "estado": n.get("status", "?"),
                "regla": labels.get("alertname", "—"),
                "device_id": labels.get("device_id", "—"),
                "resumen": annotations.get("summary") or annotations.get("description") or "—",
            })
        st.dataframe(pd.DataFrame(filas), width='stretch', hide_index=True)
