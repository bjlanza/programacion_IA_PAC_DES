"""Pestaña ❓ Ayuda: arquitectura, endpoints y comandos.

Vista del dashboard Streamlit (src/05_ui/app.py). Contenido en su mayoría
estático: descripción de las pestañas, diagrama de arquitectura, endpoints de la
API, comandos de arranque y la configuración activa (valores de settings.py).
"""

import pandas as pd
import requests
import streamlit as st

from settings import (
    INFLUX_URL,
    INFLUX_ORG,
    INFLUX_BUCKET,
    S3_ENDPOINT,
    S3_BUCKET,
    ALERT_THRESHOLD,
    REFRESH_SEC,
    FASTAPI_URL,
    FLINK_URL,
    KAFKA_BROKER,
)


def render() -> None:
    """Dibuja la guía de ayuda del dashboard."""
    st.subheader("❓ Guía rápida del dashboard")

    st.markdown("""
    Este dashboard monitoriza el pipeline de telemetría IoT en tiempo real.
    Usa las pestañas de arriba para navegar entre las diferentes vistas.
    """)

    st.divider()

    # ── Pestañas ─────────────────────────────────────────────
    st.markdown("### Pestañas disponibles")
    st.markdown("""
    | Pestaña | Descripción |
    |---------|-------------|
    | **📡 Tiempo Real** | Temperatura actual de cada máquina. Indicadores con alerta si supera el umbral. |
    | **📈 Historial** | Serie temporal de temperatura normalizada. Selecciona una o varias máquinas. |
    | **⚠️ Alertas** | Registros donde la temperatura promedio superó el umbral configurado. |
    | **🗄️ Lambda Query** | Query federada: combina InfluxDB (hot path) y RustFS (cold path) con DuckDB. |
    | **🤖 IA Anomalías** | IsolationForest desde FastAPI. Envía datos en batch y colorea por probabilidad de fallo. |
    | **🏥 Pipeline Health** | Estado de servicios, jobs Flink activos y topics Kafka. |
    | **🔐 Hash Chain** | Integridad SHA256 por dispositivo. Muestra mensajes rechazados en el DLQ. |
    | **🔬 Modelos Avanzados** | Prophet (forecasting), RandomForest, CUSUM (cambio de régimen), K-Means (clustering). |
    """)

    st.divider()

    # ── Arquitectura ──────────────────────────────────────────
    st.markdown("### Arquitectura del pipeline")
    st.markdown("""
    ```
    [sensor_simulator.py]  →  MQTT  →  [Mosquitto]
                                              |
                                  [mqtt_to_redpanda_bridge.py]
                                              |  sensors_raw
                                        [Redpanda]
                                         |        |
                           [flink_hash_verifier]  [flink_normalization]
                           sensors_verified/       sensors_clean
                           sensors_invalid (DLQ)        |
                                              [flink_analytics]
                                                    |
                                ┌───────────────────┤
                           [InfluxDB]           [kafka_to_rustfs.py]
                        (hot path, <1min)       [RustFS NDJSON]
                                |               (cold path, 60s)
                           [FastAPI]                   |  compact (batch)
                           [Streamlit ← este dashboard]  [RustFS Parquet]
    ```
    """)

    st.divider()

    # ── Endpoints FastAPI ─────────────────────────────────────
    st.markdown("### Endpoints FastAPI")
    st.markdown(f"Base URL: `{FASTAPI_URL}` — Documentación interactiva: `{FASTAPI_URL}/docs`")

    endpoints_data = [
        ("GET",  "/health",          "Health check del servicio"),
        ("GET",  "/machines/status", "Estado actual de todas las máquinas"),
        ("GET",  "/machines/{id}",   "Detalle de una máquina específica"),
        ("GET",  "/alerts",          "Últimas alertas activas"),
        ("GET",  "/stats",           "Estadísticas globales de las máquinas"),
        ("POST", "/model/train",     "Entrena el modelo IsolationForest con datos recientes"),
        ("GET",  "/model/status",    "Estado del modelo (entrenado o no, estadísticas)"),
        ("GET",  "/machines/{id}/predict", "Predice si una temperatura es anómala (IsolationForest)"),
    ]
    for method, path, desc in endpoints_data:
        badge = ":blue[GET]" if method == "GET" else ":orange[POST]"
        st.markdown(f"- {badge} `{path}` — {desc}")

    col_try1, col_try2 = st.columns(2)
    with col_try1:
        if st.button("🔗 Abrir /docs (FastAPI)"):
            st.markdown(f"[Abre {FASTAPI_URL}/docs]({FASTAPI_URL}/docs)")
    with col_try2:
        if st.button("🩺 Probar /health"):
            try:
                r = requests.get(f"{FASTAPI_URL}/health", timeout=3)
                st.json(r.json())
            except Exception as e:
                st.error(f"No se puede conectar: {e}")

    st.divider()

    # ── Variables de entorno ───────────────────────────────────
    st.markdown("### Configuración activa")
    with st.expander("Ver variables de entorno"):
        config_rows = [
            ("INFLUX_URL",    INFLUX_URL),
            ("INFLUX_ORG",    INFLUX_ORG),
            ("INFLUX_BUCKET", INFLUX_BUCKET),
            ("S3_ENDPOINT", S3_ENDPOINT),
            ("S3_BUCKET",  S3_BUCKET),
            ("FASTAPI_URL",   FASTAPI_URL),
            ("FLINK_URL",     FLINK_URL),
            ("KAFKA_BROKER",  KAFKA_BROKER),
            ("ALERT_THRESHOLD", str(ALERT_THRESHOLD)),
            ("REFRESH_SECONDS", str(REFRESH_SEC)),
        ]
        st.dataframe(
            pd.DataFrame(config_rows, columns=["Variable", "Valor"]),
            width='stretch',
            hide_index=True,
        )

    st.divider()

    # ── Comandos de arranque ───────────────────────────────────
    st.markdown("### Comandos de arranque del pipeline")
    st.code("""
# Desde el directorio raíz del proyecto (o usar los aliases):

# 0. Primera vez (una sola vez por Codespace): topics, bucket, jobs Flink y aliases
source .devcontainer/init_pipeline.sh

# 1. Simulador de sensores (publica en MQTT)
python src/01_ingestion/sensor_simulator.py --machines 5 --fault-rate 0.1
# alias: sim   ·   opciones: --seed N (repetible), --anomaly-rate R, --reset-chain

# 2. Bridge MQTT → Redpanda
python src/01_ingestion/mqtt_to_redpanda_bridge.py
# alias: bridge

# 3. Jobs Flink: los lanza init_pipeline.sh; para relanzarlos restaurando su último checkpoint
flink-restart
# alias: flink-jobs / flink-status / flink-logs / flink-tm-health

# 3b. Tras parar/reanudar el Codespace (no borra datos)
# alias: pipeline-resume  ·  panel: pipeline-status  ·  de cero: pipeline-reset (pide SI)

# 4. Cold path: Kafka → RustFS (ya lo arranca init_pipeline.sh)
python src/03_storage/kafka_to_rustfs.py
# alias: writer   ·  estado: s3-status  ·  log: writer-log

# Capa batch: compactar el NDJSON a Parquet (datalake/parquet/)
python src/03_storage/compact_to_parquet.py
# alias: compact [--day YYYY-MM-DD] [--dry-run]

# Ver el contenido del bucket sin consola web
python tests/list_datalake.py --preview
# o: s3 ls s3://datalake/ --recursive   ·   web: puerto 19002 (s3-web)

# 5. FastAPI
uvicorn src.api.main:app --host 0.0.0.0 --port 8000 --reload
# alias: api

# 6. Este dashboard
streamlit run src/05_ui/app.py --server.port 8501
# alias: ui
    """, language="bash")

    st.markdown("""
    ### Aliases disponibles

    `aliases` los lista en la terminal.

    | Grupo | Alias |
    |-------|-------|
    | **Lanzadores** | `sim`, `bridge`, `writer`, `api` (:8000), `ui` (:8501), `nb` (:8888), `docs` (:8001), `compact` |
    | **Pipeline** | `pipeline-init`, `pipeline-resume`, `pipeline-status`, `pipeline-reset` (destructivo), `pipeline-verify`, `pipeline-verify-db`, `pipeline-stop` (`bridge`, `writer` o `all`) |
    | **Flink** | `flink-jobs` (`--all`), `flink-status`, `flink-logs`, `flink-restart`, `flink-run`, `flink-tm-health` |
    | **S3 / RustFS** | `s3` (AWS CLI), `s3api`, `s3-web` (start, stop, status), `s3-status`, `writer-log` |
    | **MQTT** | `mqtt-install` (instala `mosquitto-clients`), `mqtt-sub` |
    | **Métricas y recursos** | `prom-targets`, `stack-resources` |
    | **Docker** | `dc`, `dps` |
    | **Ayuda** | `aliases` |
    """)

    st.divider()

    # ── Servicios ────────────────────────────────────────────
    st.markdown("### Servicios Docker")
    st.caption(
        "Este dashboard es la web / UI del proyecto (Streamlit, alias `ui`). "
        "Grafana, Flink UI y Redpanda Console son interfaces de otras herramientas."
    )
    services_info = [
        ("Mosquitto",       "11883",       "Broker MQTT",                    "anónimo"),
        ("Grafana",         "13000",       "Dashboards",                     "acceso anónimo"),
        ("Prometheus",      "19090",       "Métricas de la infraestructura (dashboard 'Salud del pipeline' en Grafana)", "—"),
        ("FastAPI",         "8000",       "API REST + modelo IA",           "—"),
        ("Redpanda Console","18080",       "UI de topics y mensajes",        "—"),
        ("Flink UI",        "18081",       "Jobs y métricas Flink",          "—"),
        ("InfluxDB",        "18086",       "Series temporales (hot path)",   "admin / Ilerna_Programaci0n"),
        ("Streamlit",       "8501",       "Este dashboard",                 "—"),
        ("Documentación",   "8001",       "Web MkDocs en local (alias `docs`; proceso del workspace, no contenedor)", "—"),
        ("JupyterLab",      "8888",       "Notebooks de análisis",          "—"),
        ("RustFS S3 API",    "19000",       "API S3 compatible",              "admin / Ilerna_Programaci0n"),
        ("RustFS Console",   "19001",       "Consola web RustFS (login puede fallar en Codespaces)", "admin / Ilerna_Programaci0n"),
        ("S3 Web",           "19002",       "Navegar el bucket (s3manager, solo lectura)", "—"),
        ("Redpanda",        "19092",       "Broker Kafka-compatible",        "—"),
    ]
    st.dataframe(
        pd.DataFrame(services_info, columns=["Servicio", "Puerto", "Descripción", "Credenciales"]),
        width='stretch',
        hide_index=True,
    )

    st.divider()
    st.caption("ILERNA Smart-Industry — Programación IA PAC DES")
