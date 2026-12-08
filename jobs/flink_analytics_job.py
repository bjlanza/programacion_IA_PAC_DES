"""
flink_analytics_job.py — Hito 3: Inteligencia y Alertas con Flink

Consume de 'sensors_clean', calcula medias por minuto (Tumble Window)
por dispositivo, detecta alertas (avg > 80°C) y escribe en InfluxDB.

Flujo:
  sensors_clean (Kafka)
    → Tumble Window 1 min por device_id
    → avg_temp_c, max_temp_c, count
    → si avg_temp_c > 80°C → ALERT
    → InfluxDB measurement 'machine_stats'

Schema sensors_clean:
  device_id STRING, temperature_c DOUBLE, ts STRING (ISO-8601)

Ejecutar en el contenedor jobmanager:
  flink run -py /opt/flink/jobs/flink_analytics_job.py \\
    --jarfile /opt/flink/lib/flink-sql-connector-kafka-3.1.0-1.18.jar

Posición en el pipeline:
  Kafka 'sensors_clean' → **este job** → InfluxDB (bucket 'sensores',
  measurement 'machine_stats' con tag device_id y campos avg_temp_c, max_temp_c,
  count y alert). Es el hot path que consumen la API, Streamlit y Grafana.
  Se lanza también desde .devcontainer/init_pipeline.sh.

Variables de entorno:
  KAFKA_BROKER (redpanda:29092), KAFKA_INPUT (sensors_clean),
  KAFKA_GROUP (flink-analytics), INFLUX_URL (http://influxdb:8086),
  INFLUX_TOKEN, INFLUX_ORG (ilerna), INFLUX_BUCKET (sensores),
  ALERT_THRESHOLD (default: 80.0), LOG_LEVEL (INFO)
"""

import logging
import os
import time
import urllib.error
import urllib.request

from pyflink.datastream import StreamExecutionEnvironment
from pyflink.datastream.functions import MapFunction
from pyflink.table import StreamTableEnvironment

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("flink-analytics")

# ── Configuración ─────────────────────────────────────────────
KAFKA_BROKER  = os.getenv("KAFKA_BROKER",  "redpanda:29092")
KAFKA_INPUT   = os.getenv("KAFKA_INPUT",   "sensors_clean")
KAFKA_GROUP   = os.getenv("KAFKA_GROUP",   "flink-analytics")

INFLUX_URL    = os.getenv("INFLUX_URL",    "http://influxdb:8086")
INFLUX_TOKEN  = os.getenv("INFLUX_TOKEN",  "supersecrettoken")
INFLUX_ORG    = os.getenv("INFLUX_ORG",    "ilerna")
INFLUX_BUCKET = os.getenv("INFLUX_BUCKET", "sensores")

ALERT_THRESHOLD = float(os.getenv("ALERT_THRESHOLD", "80.0"))
"""Umbral (°C): si la media de la ventana lo supera, se escribe ``alert=1``."""


# ── Sink: escribe en InfluxDB vía HTTP Line Protocol ─────────

class InfluxDBWriter(MapFunction):
    """
    Escribe resultados de ventana en InfluxDB usando el Line Protocol
    a través de urllib (sin dependencias externas en el contenedor Flink).

    Implementado como MapFunction en lugar de SinkFunction para compatibilidad
    con PyFlink 1.17+ cuando el DataStream proviene de to_data_stream().
    """

    def __init__(self, url: str, token: str, org: str, bucket: str, threshold: float):
        """Prepara la URL de escritura de InfluxDB (``/api/v2/write``, precisión en segundos).

        Args:
            url: URL base de InfluxDB (p. ej. ``http://influxdb:8086``).
            token: Token de la API de InfluxDB.
            org: Organización de InfluxDB.
            bucket: Bucket destino.
            threshold: Umbral (°C) a partir del cual ``alert`` vale 1.
        """
        self._url       = f"{url}/api/v2/write?org={org}&bucket={bucket}&precision=s"
        self._token     = token
        self._threshold = threshold

    def map(self, value):
        """Escribe una ventana de 1 minuto en InfluxDB (Line Protocol por HTTP).

        Reintenta hasta 3 veces ante errores transitorios; si sigue fallando solo se
        registra en el log y no se detiene el job.

        Args:
            value: Row con ``device_id``, ``window_start``, ``window_end``,
                ``avg_temp_c``, ``max_temp_c`` y ``count_readings``.

        Returns:
            La misma fila de entrada (se imprime después con ``print()``).
        """
        device_id    = value[0]
        window_start = value[1]   # datetime
        avg_temp     = value[3]
        max_temp     = value[4]
        count        = value[5]
        alert        = 1 if avg_temp > self._threshold else 0

        ts_seconds = int(window_start.timestamp())

        # InfluxDB Line Protocol:
        # measurement,tag=value field=value timestamp
        line = (
            f"machine_stats,"
            f"device_id={device_id} "
            f"avg_temp_c={avg_temp:.4f},"
            f"max_temp_c={max_temp:.4f},"
            f"count={count}i,"
            f"alert={alert}i "
            f"{ts_seconds}"
        )

        req = urllib.request.Request(
            self._url,
            data=line.encode("utf-8"),
            headers={
                "Authorization": f"Token {self._token}",
                "Content-Type":  "text/plain; charset=utf-8",
            },
            method="POST",
        )

        # Hasta 3 intentos con espera corta (0,5 s y 1 s) ante fallos transitorios.
        # Un 4xx (p. ej. 401/422) no se reintenta: repetirlo no lo arreglaría.
        backoffs = (0.5, 1.0)
        for attempt in range(1, len(backoffs) + 2):
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    if resp.status in (200, 204):
                        status = "⚠ ALERTA" if alert else "✓"
                        log.info("%s %s | avg=%.2f°C max=%.2f°C n=%d",
                                 status, device_id, avg_temp, max_temp, count)
                        break
                    err = f"HTTP {resp.status}"
            except urllib.error.HTTPError as e:
                err = f"HTTP {e.code}: {e.read().decode(errors='replace')[:200]}"
                if 400 <= e.code < 500:
                    log.error("InfluxDB rechazó la escritura de %s (sin reintento): %s", device_id, err)
                    break
            except Exception as e:  # red caída, timeout, etc.
                err = str(e)
            if attempt > len(backoffs):
                log.error("Error escribiendo %s en InfluxDB tras %d intentos: %s",
                          device_id, attempt, err)
                break
            log.warning("InfluxDB intento %d/%d fallido (%s); reintentando en %.1fs",
                        attempt, len(backoffs) + 1, err, backoffs[attempt - 1])
            time.sleep(backoffs[attempt - 1])

        return value


# ── Main ──────────────────────────────────────────────────────

def main():
    """Construye y lanza el job: tabla Kafka con watermark de 10 s, ventana Tumble de 1 min por device_id y sink a InfluxDB."""
    env   = StreamExecutionEnvironment.get_execution_environment()
    t_env = StreamTableEnvironment.create(env)

    log.info("Job analytics: %s → InfluxDB | umbral_alerta=%.1f°C",
             KAFKA_INPUT, ALERT_THRESHOLD)

    # ── Tabla fuente con event time ───────────────────────────
    # ts viene como STRING ISO-8601; lo convertimos a TIMESTAMP para windowing
    t_env.execute_sql(f"""
    CREATE TABLE sensors_clean (
        device_id      STRING,
        temperature_c  DOUBLE,
        unit_original  STRING,
        ts             STRING,
        _ingested_at   BIGINT,
        event_time     AS TO_TIMESTAMP(ts, 'yyyy-MM-dd''T''HH:mm:ss''Z'''),
        WATERMARK FOR event_time AS event_time - INTERVAL '10' SECOND
    ) WITH (
        'connector'                     = 'kafka',
        'topic'                         = '{KAFKA_INPUT}',
        'properties.bootstrap.servers'  = '{KAFKA_BROKER}',
        'properties.group.id'           = '{KAFKA_GROUP}',
        'scan.startup.mode'             = 'earliest-offset',
        'format'                        = 'json',
        'json.ignore-parse-errors'      = 'true'
    )
    """)

    # ── Ventana Tumble de 1 minuto por dispositivo ────────────
    result_table = t_env.sql_query(f"""
    SELECT
        device_id,
        TUMBLE_START(event_time, INTERVAL '1' MINUTE)   AS window_start,
        TUMBLE_END(event_time,   INTERVAL '1' MINUTE)   AS window_end,
        AVG(temperature_c)                               AS avg_temp_c,
        MAX(temperature_c)                               AS max_temp_c,
        COUNT(*)                                         AS count_readings
    FROM sensors_clean
    WHERE temperature_c IS NOT NULL
    GROUP BY
        device_id,
        TUMBLE(event_time, INTERVAL '1' MINUTE)
    """)

    # Convertir Table → DataStream para usar sink personalizado
    # to_append_stream fue eliminado en Flink 1.17+; usar to_data_stream
    ds = t_env.to_data_stream(result_table)

    # ── Sink: InfluxDB ────────────────────────────────────────
    # MapFunction con efecto lateral + print() como sink dummy (PyFlink 1.17+
    # no admite SinkFunction Python puro en DataStreams de to_data_stream())
    ds.map(InfluxDBWriter(
        url=INFLUX_URL,
        token=INFLUX_TOKEN,
        org=INFLUX_ORG,
        bucket=INFLUX_BUCKET,
        threshold=ALERT_THRESHOLD,
    )).uid("influx-writer").print()

    log.info("Ejecutando job de analítica...")
    env.execute("sensor-analytics-tumble-1min")


if __name__ == "__main__":
    main()
