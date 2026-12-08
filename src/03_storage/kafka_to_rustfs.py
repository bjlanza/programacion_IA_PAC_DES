"""
kafka_to_rustfs.py — Consumidor directo sensors_clean → RustFS JSON

Alternativa al flink_to_rustfs_job.py que no requiere JARs de Flink.
Lee de 'sensors_clean', acumula en ventanas de 60 s y escribe
archivos JSON particionados por Hive en RustFS:

  s3a://datalake/clean/year=2026/month=03/day=15/hour=21/<ts>.json

DuckDB puede leerlos con:
  read_json('s3://datalake/clean/**/*.json', hive_partitioning=true)

Posición en el pipeline:
  Cold path: Kafka 'sensors_clean' → **este consumidor** → RustFS (S3, bucket
  'datalake', prefijo 'clean/'). Después compact_to_parquet.py lo convierte a Parquet.
  El offset se confirma (commit) solo tras escribir correctamente cada ventana.

Uso:
  alias ``rustfs-writer`` (devcontainer) o
  python src/03_storage/kafka_to_rustfs.py

Variables de entorno (opcionales):
  KAFKA_BROKER      (default: redpanda:29092)
  KAFKA_TOPIC       (default: sensors_clean)
  KAFKA_GROUP       (default: py-rustfs-writer)
  S3_ENDPOINT       (default: rustfs:9000)
  S3_ACCESS_KEY     (default: admin)
  S3_SECRET_KEY     (default: Ilerna_Programaci0n)
  S3_BUCKET         (default: datalake)
  S3_PATH           (default: clean)
  WINDOW_SECONDS    (default: 60)
"""

import json
import os
import signal
import time
from datetime import datetime, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from confluent_kafka import Consumer, KafkaError, KafkaException

# ── Configuración ──────────────────────────────────────────────
KAFKA_BROKER = os.getenv("KAFKA_BROKER", "redpanda:29092")
KAFKA_TOPIC  = os.getenv("KAFKA_TOPIC",  "sensors_clean")
KAFKA_GROUP  = os.getenv("KAFKA_GROUP",  "py-rustfs-writer")

S3_ENDPOINT   = os.getenv("S3_ENDPOINT",   "rustfs:9000")
S3_ACCESS_KEY = os.getenv("S3_ACCESS_KEY", "admin")
S3_SECRET_KEY = os.getenv("S3_SECRET_KEY", "Ilerna_Programaci0n")
S3_BUCKET     = os.getenv("S3_BUCKET",     "datalake")
S3_PATH       = os.getenv("S3_PATH",       "clean")

WINDOW_SECONDS = int(os.getenv("WINDOW_SECONDS", "60"))
"""Duración (s) de la ventana: cada ventana genera un fichero NDJSON en RustFS."""

_running = True
_stats = {"consumed": 0, "files_written": 0, "errors": 0}


def _signal_handler(sig, frame):
    """SIGINT/SIGTERM: detiene el bucle; ``run`` volcará la ventana pendiente antes de salir."""
    global _running
    print("\n[rustfs-writer] Señal recibida, volcando y deteniendo...")
    _running = False


def _s3_client():
    """Cliente S3 (boto3) apuntando a RustFS, con rutas path-style."""
    return boto3.client(
        "s3",
        endpoint_url=f"http://{S3_ENDPOINT}",
        aws_access_key_id=S3_ACCESS_KEY,
        aws_secret_access_key=S3_SECRET_KEY,
        region_name="us-east-1",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def _ensure_bucket(client) -> None:
    """Crea ``S3_BUCKET`` si no existe."""
    try:
        client.head_bucket(Bucket=S3_BUCKET)
    except ClientError:
        client.create_bucket(Bucket=S3_BUCKET)
        print(f"[rustfs-writer] Bucket '{S3_BUCKET}' creado")


def _hive_path(ts: datetime, filename: str) -> str:
    """Construye la ruta Hive: clean/year=.../month=.../day=.../hour=.../<file>"""
    return (
        f"{S3_PATH}/"
        f"year={ts.strftime('%Y')}/"
        f"month={ts.strftime('%m')}/"
        f"day={ts.strftime('%d')}/"
        f"hour={ts.strftime('%H')}/"
        f"{filename}"
    )


def _flush(client, records: list[dict]) -> bool:
    """Escribe los registros de la ventana como un fichero NDJSON en RustFS.

    Args:
        client: Cliente boto3 S3.
        records: Registros acumulados en la ventana.

    Returns:
        True si no había nada que escribir o la subida fue correcta; False si falló.
    """
    if not records:
        return True
    try:
        now = datetime.now(timezone.utc)
        filename = now.strftime("%Y%m%d_%H%M%S") + ".json"
        object_name = _hive_path(now, filename)

        # Una línea JSON por registro (NDJSON — DuckDB lo lee directamente)
        data = "\n".join(json.dumps(r, ensure_ascii=False) for r in records).encode("utf-8")

        client.put_object(
            Bucket=S3_BUCKET,
            Key=object_name,
            Body=data,
            ContentType="application/json",
        )
        _stats["files_written"] += 1
        print(
            f"[rustfs-writer] ✓ {len(records)} registros → "
            f"s3://{S3_BUCKET}/{object_name} ({len(data)/1024:.1f} KB)"
        )
        return True
    except Exception as e:
        _stats["errors"] += 1
        print(f"[rustfs-writer] ✗ Error escribiendo en RustFS: {e}")
        return False


def run():
    """Bucle principal: consume 'sensors_clean', agrupa en ventanas y las vuelca a RustFS.

    Usa ``enable.auto.commit=False``: solo confirma el offset si el volcado de
    la ventana tuvo éxito. Al terminar vuelca lo pendiente y cierra el consumidor.
    """
    print("[rustfs-writer] Iniciando sensors_clean → RustFS JSON writer")
    print(f"  Kafka : {KAFKA_BROKER}  topic={KAFKA_TOPIC}  group={KAFKA_GROUP}")
    print(f"  RustFS : {S3_ENDPOINT}  bucket={S3_BUCKET}/{S3_PATH}  ventana={WINDOW_SECONDS}s")
    print()

    s3_client = _s3_client()
    _ensure_bucket(s3_client)

    consumer = Consumer({
        "bootstrap.servers": KAFKA_BROKER,
        "group.id":          KAFKA_GROUP,
        "auto.offset.reset": "earliest",
        "enable.auto.commit": False,
    })
    consumer.subscribe([KAFKA_TOPIC])
    print(f"[rustfs-writer] Suscrito a '{KAFKA_TOPIC}'. Ctrl+C para detener.\n")

    window: list[dict] = []
    window_start = time.monotonic()

    try:
        while _running:
            msg = consumer.poll(timeout=1.0)

            if msg is None:
                pass
            elif msg.error():
                if msg.error().code() != KafkaError._PARTITION_EOF:
                    raise KafkaException(msg.error())
            else:
                try:
                    record = json.loads(msg.value().decode("utf-8"))
                    window.append(record)
                    _stats["consumed"] += 1
                    if len(window) % 50 == 0:
                        print(f"[rustfs-writer] ← {len(window)} en ventana actual...")
                except Exception as e:
                    _stats["errors"] += 1
                    print(f"[rustfs-writer] ✗ Mensaje inválido: {e}")

            if time.monotonic() - window_start >= WINDOW_SECONDS:
                if window and _flush(s3_client, window):
                    try:
                        consumer.commit(asynchronous=False)
                    except Exception:
                        pass
                    window = []
                window_start = time.monotonic()

    finally:
        if window:
            _flush(s3_client, window)
        consumer.close()
        print(f"\n[rustfs-writer] Detenido. Stats: {_stats}")


if __name__ == "__main__":
    signal.signal(signal.SIGINT,  _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)
    run()
