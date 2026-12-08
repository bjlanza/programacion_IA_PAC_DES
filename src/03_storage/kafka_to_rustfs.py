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
  alias ``writer`` (devcontainer) o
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
  WRITER_MAX_BUFFER (default: 50000) máximo de registros en memoria; al alcanzarlo
                    se pausa el consumo (no se descarta nada) hasta volcar con éxito
  METRICS_PORT      (default: 9102) métricas Prometheus en /metrics (0 = desactivadas)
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

try:  # prometheus_client es opcional: sin él el writer funciona sin métricas
    from prometheus_client import CollectorRegistry, Counter, Gauge, start_http_server
except ImportError:  # pragma: no cover
    Counter = Gauge = start_http_server = CollectorRegistry = None

# Registro propio (no el global): si el módulo se importa dos veces (tests,
# notebooks) no falla con "Duplicated timeseries".
_REGISTRY = CollectorRegistry() if CollectorRegistry is not None else None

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

WRITER_MAX_BUFFER = int(os.getenv("WRITER_MAX_BUFFER", "50000"))
"""Máximo de registros acumulados en memoria antes de pausar el consumo."""

METRICS_PORT = int(os.getenv("METRICS_PORT", "9102"))

BACKOFF_BASE_SECONDS = 2.0
BACKOFF_MAX_SECONDS = 60.0

_running = True
_stats = {"consumed": 0, "files_written": 0, "errors": 0}


# ── Métricas Prometheus ───────────────────────────────────────

class _NoMetric:
    """Sustituto sin efecto cuando prometheus_client no está disponible."""

    def inc(self, amount=1):
        pass

    def set(self, value):
        pass

    def set_to_current_time(self):
        pass


def _metric(kind, name: str, doc: str):
    """Crea una métrica Prometheus (Counter/Gauge) o un sustituto inerte."""
    return kind(name, doc, registry=_REGISTRY) if kind is not None else _NoMetric()


M_CONSUMED    = _metric(Counter, "iot_writer_records_consumed_total", "Registros consumidos de Kafka")
M_FILES       = _metric(Counter, "iot_writer_files_written_total", "Ficheros NDJSON escritos en RustFS")
M_BYTES       = _metric(Counter, "iot_writer_bytes_written_total", "Bytes escritos en RustFS")
M_FLUSH_ERR   = _metric(Counter, "iot_writer_flush_errors_total", "Volcados a RustFS fallidos")
M_BUFFER      = _metric(Gauge, "iot_writer_buffer_records", "Registros pendientes de volcar en memoria")
M_LAST_FLUSH  = _metric(Gauge, "iot_writer_last_flush_timestamp_seconds",
                        "Instante (epoch) del último volcado correcto")


def start_metrics_server(port: int = METRICS_PORT) -> bool:
    """Arranca el servidor HTTP de métricas Prometheus (0.0.0.0:port).

    Si no hay ``prometheus_client``, el puerto es 0 o está ocupado, avisa y el
    writer continúa sin métricas.

    Returns:
        True si el servidor quedó escuchando.
    """
    if not port or start_http_server is None:
        print(f"[writer] ⚠ Métricas Prometheus desactivadas (puerto={port})")
        return False
    try:
        start_http_server(port, addr="0.0.0.0", registry=_REGISTRY)
        print(f"[writer] Métricas Prometheus en http://0.0.0.0:{port}/metrics")
        return True
    except OSError as e:
        print(f"[writer] ⚠ No se pudo abrir el puerto de métricas {port} ({e}); sigo sin métricas")
        return False


# ── Política de volcado (lógica pura, testeable) ──────────────

def backoff_delay(failures: int) -> float:
    """Espera (s) tras ``failures`` volcados fallidos seguidos: exponencial con tope.

    Args:
        failures: Nº de fallos consecutivos (>= 1 para tener espera).

    Returns:
        0 si no hay fallos; si no, ``2 * 2**(failures-1)`` limitado a 60 s.
    """
    if failures <= 0:
        return 0.0
    return min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * (2 ** (failures - 1)))


def buffer_is_full(buffered: int, max_buffer: int = WRITER_MAX_BUFFER) -> bool:
    """True si el buffer en memoria alcanzó el máximo y hay que dejar de consumir."""
    return max_buffer > 0 and buffered >= max_buffer


def _signal_handler(sig, frame):
    """SIGINT/SIGTERM: detiene el bucle; ``run`` volcará la ventana pendiente antes de salir."""
    global _running
    print("\n[writer] Señal recibida, volcando y deteniendo...")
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
        print(f"[writer] Bucket '{S3_BUCKET}' creado")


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
        M_FILES.inc()
        M_BYTES.inc(len(data))
        M_LAST_FLUSH.set_to_current_time()
        print(
            f"[writer] ✓ {len(records)} registros → "
            f"s3://{S3_BUCKET}/{object_name} ({len(data)/1024:.1f} KB)"
        )
        return True
    except Exception as e:
        _stats["errors"] += 1
        M_FLUSH_ERR.inc()
        print(f"[writer] ✗ Error escribiendo en RustFS: {e}")
        return False


def run():
    """Bucle principal: consume 'sensors_clean', agrupa en ventanas y las vuelca a RustFS.

    Usa ``enable.auto.commit=False``: solo confirma el offset si el volcado de
    la ventana tuvo éxito. Al terminar vuelca lo pendiente y cierra el consumidor.
    """
    print("[writer] Iniciando sensors_clean → RustFS JSON writer")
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
    print(f"[writer] Suscrito a '{KAFKA_TOPIC}'. Ctrl+C para detener.\n")

    start_metrics_server()

    window: list[dict] = []
    window_start = time.monotonic()
    failures = 0              # volcados fallidos consecutivos
    next_attempt = 0.0        # no reintentar el volcado antes de este instante (monotonic)
    paused = False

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
                    M_CONSUMED.inc()
                    if len(window) % 50 == 0:
                        print(f"[writer] ← {len(window)} en ventana actual...")
                except Exception as e:
                    _stats["errors"] += 1
                    print(f"[writer] ✗ Mensaje inválido: {e}")
            M_BUFFER.set(len(window))

            full = buffer_is_full(len(window))
            now = time.monotonic()
            if (now - window_start >= WINDOW_SECONDS or full) and now >= next_attempt:
                if not window:
                    window_start = now
                elif _flush(s3_client, window):
                    try:
                        consumer.commit(asynchronous=False)
                    except Exception as e:
                        print(f"[writer] ⚠ No se pudo confirmar el offset: {e}")
                    window = []
                    failures = 0
                    window_start = time.monotonic()
                    M_BUFFER.set(0)
                else:
                    failures += 1
                    delay = backoff_delay(failures)
                    next_attempt = time.monotonic() + delay
                    print(f"[writer] ⚠ Volcado fallido #{failures}; reintento en {delay:.0f}s "
                          f"({len(window)} registros en memoria)")

            # Contrapresión: con el buffer lleno se pausa el consumo (sin descartar datos)
            # y se reanuda cuando un volcado vacía la ventana.
            full = buffer_is_full(len(window))
            if full and not paused:
                consumer.pause(consumer.assignment())
                paused = True
                print(f"[writer] ⛔ Buffer lleno ({len(window)} >= {WRITER_MAX_BUFFER}): "
                      "consumo en pausa hasta que RustFS vuelva a aceptar escrituras")
            elif paused and not full:
                consumer.resume(consumer.assignment())
                paused = False
                print("[writer] ▶ Buffer vaciado: consumo reanudado")

    finally:
        if window and _flush(s3_client, window):
            try:
                consumer.commit(asynchronous=False)
            except Exception as e:
                print(f"[writer] ⚠ No se pudo confirmar el offset final: {e}")
        elif window:
            print(f"[writer] ✗ {len(window)} registros sin volcar al salir; "
                  "se releerán desde el último offset confirmado")
        consumer.close()
        print(f"\n[writer] Detenido. Stats: {_stats}")


if __name__ == "__main__":
    signal.signal(signal.SIGINT,  _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)
    run()
