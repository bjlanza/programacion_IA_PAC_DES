"""Configuración del dashboard Streamlit (variables de entorno con valores por defecto Docker).

Módulo de solo constantes, leídas una vez al importar. Los valores por defecto
usan los nombres de servicio de la red Docker del devcontainer.

Variables de entorno:
  INFLUX_URL, INFLUX_TOKEN, INFLUX_ORG, INFLUX_BUCKET  — InfluxDB (hot path)
  S3_ENDPOINT, S3_ACCESS_KEY, S3_SECRET_KEY, S3_BUCKET — RustFS (cold path)
  ALERT_THRESHOLD, REFRESH_SECONDS                     — umbral de alerta y auto-refresco
  FASTAPI_URL, FLINK_URL, KAFKA_BROKER                 — servicios consultados
  PROMETHEUS_URL, GRAFANA_URL, REDPANDA_ADMIN_URL      — comprobaciones de Pipeline Health
"""

import os

# ── Configuración ─────────────────────────────────────────────
INFLUX_URL    = os.getenv("INFLUX_URL",    "http://influxdb:8086")
"""URL base de InfluxDB."""
INFLUX_TOKEN  = os.getenv("INFLUX_TOKEN",  "supersecrettoken")
"""Token de la API de InfluxDB."""
INFLUX_ORG    = os.getenv("INFLUX_ORG",    "ilerna")
"""Organización de InfluxDB."""
INFLUX_BUCKET = os.getenv("INFLUX_BUCKET", "sensores")
"""Bucket con el measurement ``machine_stats`` (escrito por Flink)."""

# Almacén de objetos S3 (RustFS)
S3_ENDPOINT   = os.getenv("S3_ENDPOINT",   "rustfs:9000")
"""Endpoint S3 de RustFS (``host:puerto``, sin esquema)."""
S3_ACCESS_KEY = os.getenv("S3_ACCESS_KEY", "admin")
"""Access key S3."""
S3_SECRET_KEY = os.getenv("S3_SECRET_KEY", "Ilerna_Programaci0n")
"""Secret key S3."""
S3_BUCKET     = os.getenv("S3_BUCKET",     "datalake")
"""Bucket del data lake (``clean/`` NDJSON y ``parquet/``)."""

ALERT_THRESHOLD = float(os.getenv("ALERT_THRESHOLD", "80.0"))
"""Umbral de alerta en °C (avg_temp_c por encima = alerta)."""
REFRESH_SEC     = int(os.getenv("REFRESH_SECONDS",   "5"))
"""Segundos entre refrescos automáticos de las pestañas en vivo (y TTL de la caché)."""
FASTAPI_URL     = os.getenv("FASTAPI_URL", "http://localhost:8000")
"""URL base de la API FastAPI."""
FLINK_URL       = os.getenv("FLINK_URL",   "http://jobmanager:8081")
"""URL base de la API REST de Flink (JobManager)."""
KAFKA_BROKER    = os.getenv("KAFKA_BROKER", "redpanda:29092")
"""Bootstrap server de Kafka/Redpanda."""
PROMETHEUS_URL  = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")
"""URL base de Prometheus (red interna Docker)."""
GRAFANA_URL     = os.getenv("GRAFANA_URL", "http://grafana:3000")
"""URL base de Grafana (red interna Docker)."""
REDPANDA_ADMIN_URL = os.getenv("REDPANDA_ADMIN_URL", "http://redpanda:9644")
"""URL base de la Admin API de Redpanda (puerto interno 9644)."""
