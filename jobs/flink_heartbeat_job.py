"""
flink_heartbeat_job.py — Detección de "máquina muda" (heartbeat) con timers de Flink

Consume 'sensors_clean' y vigila, por device_id, que la máquina siga enviando datos.
Si pasan HEARTBEAT_TIMEOUT_S segundos sin recibir ningún mensaje de un dispositivo,
emite un evento "offline"; cuando vuelve a enviar, emite un evento "online".

Flujo:
  sensors_clean (Kafka)
    → key_by device_id
    → KeyedProcessFunction (ValueState + timer de tiempo de proceso)
    → eventos online/offline
    → InfluxDB measurement 'machine_heartbeat'

Por qué tiempo de PROCESO y no de evento:
  · El watermark (tiempo de evento) solo avanza cuando llegan datos. Si una máquina
    se queda muda, su tiempo de evento se congela y un timer de tiempo de evento
    nunca saltaría: justo cuando más necesitamos detectarlo.
  · El timer de tiempo de proceso usa el reloj del Codespace, que sigue avanzando
    aunque no llegue nada. Por eso "última vez visto" es el reloj de pared al
    recibir el mensaje, no el campo ts del mensaje.

Lógica de decisión: funciones puras (on_element / on_timer) sin dependencias de
PyFlink, para poder probarlas con pytest (tests/test_heartbeat.py).

Estado por device_id (ValueState de una tupla):
  (last_seen_ms, offline, timer_ms)
  · last_seen_ms: reloj (ms) del último mensaje recibido.
  · offline: 1 si ya se avisó de que está muda, 0 si no.
  · timer_ms: instante del timer pendiente (0 si no hay).

Schema sensors_clean (salida de la normalización):
  device_id STRING, temperature_c DOUBLE, unit_original STRING, ts STRING, _ingested_at BIGINT

Checkpoints (`pipeline-resume`): operadores con uid() estable; el estado y los timers
pendientes se restauran con `flink run -s`. Tras una parada larga, los timers vencidos
saltan al reanudar y marcan offline a las máquinas que no han vuelto a hablar.

Ejecutar en el contenedor jobmanager:
  flink run -py /opt/flink/jobs/flink_heartbeat_job.py

Posición en el pipeline:
  Kafka 'sensors_clean' → **este job** → InfluxDB (bucket 'sensores', measurement
  'machine_heartbeat' con tag device_id y campos offline y silent_s). Lo usa la
  regla de alerta de Grafana "Máquina sin datos (heartbeat)".
  Se lanza también desde .devcontainer/init_pipeline.sh (PL_JOBS, clave "heartbeat").

Variables de entorno:
  KAFKA_BROKER (redpanda:29092), KAFKA_INPUT (sensors_clean),
  KAFKA_GROUP (flink-heartbeat), HEARTBEAT_TIMEOUT_S (60),
  INFLUX_URL (http://influxdb:8086), INFLUX_TOKEN, INFLUX_ORG (ilerna),
  INFLUX_BUCKET (sensores), LOG_LEVEL (INFO)
"""

import json
import logging
import os
import time
import urllib.error
import urllib.request

# PyFlink solo existe en el contenedor Flink: si falta (tests locales) se sustituyen
# las clases base por object para poder importar el módulo y probar la lógica pura.
try:
    from pyflink.common import Types, WatermarkStrategy
    from pyflink.common.serialization import SimpleStringSchema
    from pyflink.datastream import StreamExecutionEnvironment
    from pyflink.datastream.connectors.kafka import KafkaOffsetsInitializer, KafkaSource
    from pyflink.datastream.functions import KeyedProcessFunction, MapFunction
    from pyflink.datastream.state import ValueStateDescriptor
except ImportError:  # pragma: no cover - solo en entornos sin PyFlink
    Types = WatermarkStrategy = SimpleStringSchema = StreamExecutionEnvironment = None
    KafkaOffsetsInitializer = KafkaSource = ValueStateDescriptor = None
    KeyedProcessFunction = MapFunction = object

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("flink-heartbeat")

# ── Configuración ─────────────────────────────────────────────
KAFKA_BROKER  = os.getenv("KAFKA_BROKER",  "redpanda:29092")
KAFKA_INPUT   = os.getenv("KAFKA_INPUT",   "sensors_clean")
KAFKA_GROUP   = os.getenv("KAFKA_GROUP",   "flink-heartbeat")

INFLUX_URL    = os.getenv("INFLUX_URL",    "http://influxdb:8086")
INFLUX_TOKEN  = os.getenv("INFLUX_TOKEN",  "supersecrettoken")
INFLUX_ORG    = os.getenv("INFLUX_ORG",    "ilerna")
INFLUX_BUCKET = os.getenv("INFLUX_BUCKET", "sensores")


def _read_timeout() -> float:
    """Lee HEARTBEAT_TIMEOUT_S; si no es un número positivo usa 60 s."""
    try:
        value = float(os.getenv("HEARTBEAT_TIMEOUT_S", "60"))
    except ValueError:
        return 60.0
    return value if value > 0 else 60.0


HEARTBEAT_TIMEOUT_S = _read_timeout()
"""Segundos sin datos tras los que una máquina se considera muda."""

INITIAL_STATE = (0, 0, 0)
"""Estado inicial: ``(last_seen_ms, offline, timer_ms)``."""


# ── Lógica pura (sin PyFlink) ─────────────────────────────────

def on_element(state, now_ms: int, timeout_s: float):
    """Decide qué hacer cuando llega un mensaje de una máquina.

    Actualiza ``last_seen``, emite un evento ``online`` si estaba muda y pide
    (re)registrar el timer en ``now + timeout``.

    Args:
        state: Tupla ``(last_seen_ms, offline, timer_ms)`` o ``None`` si es la primera vez.
        now_ms: Reloj de proceso actual en milisegundos.
        timeout_s: Segundos de silencio tras los que se considera muda.

    Returns:
        Tupla ``(nuevo_estado, eventos, timer_ms)``. ``eventos`` es una lista de dicts
        ``{"event": "online"|"offline", "offline": 0|1, "silent_s": float}``;
        ``timer_ms`` es el instante en que debe saltar el timer.
    """
    last_seen, offline, _ = state or INITIAL_STATE
    events = []
    if offline:
        silent_s = max(0.0, (now_ms - last_seen) / 1000.0) if last_seen else 0.0
        events.append({"event": "online", "offline": 0, "silent_s": silent_s})
    timer_ms = int(now_ms + timeout_s * 1000)
    return (int(now_ms), 0, timer_ms), events, timer_ms


def on_timer(state, now_ms: int, timeout_s: float):
    """Decide qué hacer cuando salta el timer de una máquina.

    Marca la máquina como muda y emite ``offline`` solo si realmente ha pasado el
    timeout desde el último mensaje y no se había avisado ya (sin duplicados).

    Args:
        state: Tupla ``(last_seen_ms, offline, timer_ms)`` o ``None``.
        now_ms: Instante del timer / reloj de proceso en milisegundos.
        timeout_s: Segundos de silencio tras los que se considera muda.

    Returns:
        Tupla ``(nuevo_estado, eventos)``. Tras disparar, ``timer_ms`` queda a 0.
    """
    last_seen, offline, _ = state or INITIAL_STATE
    if offline or not last_seen:
        return (last_seen, offline, 0), []
    silent_s = (now_ms - last_seen) / 1000.0
    if silent_s < timeout_s:
        # Timer adelantado (no debería ocurrir): no se declara muda todavía.
        return state, []
    return (last_seen, 1, 0), [{"event": "offline", "offline": 1, "silent_s": silent_s}]


def _device_key(msg) -> str:
    """Extrae el ``device_id`` de un mensaje de ``sensors_clean`` para ``key_by``.

    Nunca lanza: un mensaje que no es un objeto JSON válido recibe la clave
    ``"unknown"`` (el detector lo ignora) en lugar de tumbar el job.

    Args:
        msg: Mensaje de ``sensors_clean`` en texto.

    Returns:
        El ``device_id`` como string, o ``"unknown"`` si no se puede obtener.
    """
    try:
        if not msg.startswith("{"):
            return "unknown"
        return str(json.loads(msg).get("device_id", "unknown"))
    except (ValueError, TypeError, AttributeError):
        return "unknown"


def _escape_tag(value: str) -> str:
    """Escapa comas, espacios e iguales en un valor de tag del Line Protocol."""
    return str(value).replace("\\", "\\\\").replace(",", "\\,").replace(" ", "\\ ").replace("=", "\\=")


def to_line_protocol(device_id: str, offline: int, silent_s: float, ts_ms: int) -> str:
    """Construye la línea de InfluxDB (precisión en milisegundos) de un evento.

    Args:
        device_id: Identificador de la máquina (tag).
        offline: 1 si está muda, 0 si ha vuelto.
        silent_s: Segundos de silencio.
        ts_ms: Instante del evento en milisegundos.

    Returns:
        Línea ``machine_heartbeat,device_id=... offline=1i,silent_s=... ts``.
    """
    return (
        f"machine_heartbeat,device_id={_escape_tag(device_id)} "
        f"offline={int(offline)}i,silent_s={float(silent_s):.3f} "
        f"{int(ts_ms)}"
    )


# ── Detector (KeyedProcessFunction) ───────────────────────────

class HeartbeatDetector(KeyedProcessFunction):
    """Detecta máquinas mudas con ValueState y un timer de tiempo de proceso por device_id."""

    def __init__(self, timeout_s: float):
        """Guarda el timeout.

        Args:
            timeout_s: Segundos sin datos tras los que una máquina se considera muda.
        """
        self._timeout_s = timeout_s
        self._state = None

    def open(self, runtime_context):
        """Inicializa el ValueState ``heartbeat_state`` = ``(last_seen_ms, offline, timer_ms)``.

        Args:
            runtime_context: Contexto de ejecución de Flink para este operador.
        """
        descriptor = ValueStateDescriptor(
            "heartbeat_state", Types.TUPLE([Types.LONG(), Types.INT(), Types.LONG()])
        )
        self._state = runtime_context.get_state(descriptor)

    @staticmethod
    def _emit(ctx, events, now_ms):
        """Convierte los eventos en tuplas ``(device_id, offline, silent_s, ts_ms)``."""
        device_id = ctx.get_current_key()
        for ev in events:
            yield (device_id, ev["offline"], float(ev["silent_s"]), int(now_ms))

    def process_element(self, value, ctx):
        """Registra actividad de la máquina y reprograma su timer.

        Args:
            value: Mensaje JSON de ``sensors_clean`` (solo importa que haya llegado).
            ctx: Contexto del ``KeyedProcessFunction`` (clave y timer service).

        Yields:
            Tuplas ``(device_id, offline, silent_s, ts_ms)`` cuando una máquina vuelve.
        """
        if ctx.get_current_key() == "unknown":
            return
        timers = ctx.timer_service()
        now_ms = timers.current_processing_time()
        old = self._state.value() or INITIAL_STATE
        new_state, events, timer_ms = on_element(old, now_ms, self._timeout_s)
        if old[2]:
            timers.delete_processing_time_timer(old[2])
        timers.register_processing_time_timer(timer_ms)
        self._state.update(new_state)
        yield from self._emit(ctx, events, now_ms)

    def on_timer(self, timestamp, ctx):
        """Salta el timer: si pasó el timeout sin datos, emite el evento offline.

        Args:
            timestamp: Instante (ms, tiempo de proceso) para el que se registró el timer.
            ctx: Contexto del timer.

        Yields:
            Tuplas ``(device_id, offline, silent_s, ts_ms)`` al declarar muda la máquina.
        """
        old = self._state.value() or INITIAL_STATE
        new_state, events = on_timer(old, timestamp, self._timeout_s)
        self._state.update(new_state)
        for out in self._emit(ctx, events, timestamp):
            log.warning("Máquina muda: %s (%.1f s sin datos)", out[0], out[2])
            yield out


# ── Sink: escribe en InfluxDB vía HTTP Line Protocol ─────────

class InfluxDBWriter(MapFunction):
    """
    Escribe los eventos de heartbeat en InfluxDB usando el Line Protocol
    a través de urllib (sin dependencias externas en el contenedor Flink).

    Implementado como MapFunction (igual que en flink_analytics_job.py) porque
    PyFlink no admite SinkFunction Python puro.
    """

    def __init__(self, url: str, token: str, org: str, bucket: str):
        """Prepara la URL de escritura de InfluxDB (``/api/v2/write``, precisión en ms).

        Args:
            url: URL base de InfluxDB (p. ej. ``http://influxdb:8086``).
            token: Token de la API de InfluxDB.
            org: Organización de InfluxDB.
            bucket: Bucket destino.
        """
        self._url   = f"{url}/api/v2/write?org={org}&bucket={bucket}&precision=ms"
        self._token = token

    def map(self, value):
        """Escribe un evento de heartbeat en InfluxDB (Line Protocol por HTTP).

        Reintenta hasta 3 veces ante errores transitorios; si sigue fallando solo se
        registra en el log y no se detiene el job.

        Args:
            value: Tupla ``(device_id, offline, silent_s, ts_ms)``.

        Returns:
            La misma tupla de entrada.
        """
        device_id, offline, silent_s, ts_ms = value
        line = to_line_protocol(device_id, offline, silent_s, ts_ms)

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
                        log.info("%s %s | silencio=%.1fs",
                                 "OFFLINE" if offline else "ONLINE", device_id, silent_s)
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
    """Construye y lanza el job: KafkaSource ``sensors_clean`` → key_by device_id → detector → InfluxDB."""
    env = StreamExecutionEnvironment.get_execution_environment()
    env.set_parallelism(1)

    # Arranca en los mensajes nuevos: reprocesar histórico no aporta nada a un heartbeat
    # basado en el reloj actual. Al reanudar, los offsets los restaura el checkpoint.
    source = (
        KafkaSource.builder()
        .set_bootstrap_servers(KAFKA_BROKER)
        .set_topics(KAFKA_INPUT)
        .set_group_id(KAFKA_GROUP)
        .set_starting_offsets(KafkaOffsetsInitializer.latest())
        .set_value_only_deserializer(SimpleStringSchema())
        .build()
    )

    stream = env.from_source(
        source, WatermarkStrategy.no_watermarks(), "Kafka Source"
    ).uid("heartbeat-source")

    events = stream.key_by(_device_key).process(
        HeartbeatDetector(HEARTBEAT_TIMEOUT_S),
        Types.TUPLE([Types.STRING(), Types.INT(), Types.DOUBLE(), Types.LONG()]),
    ).uid("heartbeat-detector")

    events.map(InfluxDBWriter(
        url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG, bucket=INFLUX_BUCKET,
    )).uid("heartbeat-influx-writer").print()

    log.info("Job heartbeat: %s → InfluxDB | timeout=%.0fs", KAFKA_INPUT, HEARTBEAT_TIMEOUT_S)
    env.execute("sensor-heartbeat-detector")


if __name__ == "__main__":
    main()
