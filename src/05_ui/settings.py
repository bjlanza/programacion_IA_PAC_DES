"""Configuración del dashboard (variables de entorno con valores por defecto Docker)."""

import os

# ── Configuración ─────────────────────────────────────────────
INFLUX_URL    = os.getenv("INFLUX_URL",    "http://influxdb:8086")
INFLUX_TOKEN  = os.getenv("INFLUX_TOKEN",  "supersecrettoken")
INFLUX_ORG    = os.getenv("INFLUX_ORG",    "ilerna")
INFLUX_BUCKET = os.getenv("INFLUX_BUCKET", "sensores")

# Almacén de objetos S3 (RustFS)
S3_ENDPOINT   = os.getenv("S3_ENDPOINT",   "rustfs:9000")
S3_ACCESS_KEY = os.getenv("S3_ACCESS_KEY", "admin")
S3_SECRET_KEY = os.getenv("S3_SECRET_KEY", "Ilerna_Programaci0n")
S3_BUCKET     = os.getenv("S3_BUCKET",     "datalake")

ALERT_THRESHOLD = float(os.getenv("ALERT_THRESHOLD", "80.0"))
REFRESH_SEC     = int(os.getenv("REFRESH_SECONDS",   "5"))
FASTAPI_URL     = os.getenv("FASTAPI_URL", "http://localhost:8000")
FLINK_URL       = os.getenv("FLINK_URL",   "http://jobmanager:8081")
KAFKA_BROKER    = os.getenv("KAFKA_BROKER", "redpanda:29092")
