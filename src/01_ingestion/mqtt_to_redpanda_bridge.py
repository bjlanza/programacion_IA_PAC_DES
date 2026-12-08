"""
mqtt_to_redpanda_bridge.py — Hito 1: Puente MQTT → Redpanda

Suscribe al topic MQTT 'sensors/telemetry', valida el JSON recibido
y publica mensajes válidos en el topic Kafka 'sensors_raw'.

Schema esperado (mínimo obligatorio):
  {
    "device_id":   "machine-001",   # str, no vacío
    "temperature": 75.3,            # float, numérico
    "unit":        "C",             # "C", "F" o "K"
    "ts":          "2026-..."       # ISO-8601
  }

Mensajes inválidos son descartados y registrados como warnings.

Posición en el pipeline:
  sensor_simulator → MQTT (mosquitto:1883, 'sensors/telemetry')
    → **este puente** → Kafka/Redpanda (redpanda:29092, 'sensors_raw')
    → Flink (normalización y verificación de hash-chain)

Los mensajes válidos se enriquecen con metadatos de trazabilidad
(``_mqtt_topic``, ``_mqtt_qos``, ``_ingested_at`` en ms epoch) y se usan
``device_id`` como clave Kafka para conservar el orden por dispositivo.

Cómo ejecutarlo:
  alias ``bridge`` (devcontainer) o
  ``python src/01_ingestion/mqtt_to_redpanda_bridge.py``. Ctrl+C / SIGTERM
  hacen un cierre ordenado (flush del productor).

Variables de entorno:
  MQTT_HOST (mosquitto), MQTT_PORT (1883), MQTT_TOPIC (sensors/telemetry),
  MQTT_QOS (1), KAFKA_BOOTSTRAP (redpanda:29092), KAFKA_TOPIC (sensors_raw),
  KAFKA_ACKS (all), KAFKA_KEY_FIELD (device_id), LOG_LEVEL (INFO),
  METRICS_PORT (9101; métricas Prometheus en /metrics, 0 = desactivadas),
  PRODUCE_RETRIES (5; reintentos si el buffer del productor está lleno).
"""

import json
import logging
import math
import os
import signal
import time
from datetime import datetime, timezone
from typing import Optional

import paho.mqtt.client as mqtt
from confluent_kafka import Producer

try:  # prometheus_client es opcional: sin él el puente funciona sin métricas
    from prometheus_client import CollectorRegistry, Counter, Histogram, start_http_server
except ImportError:  # pragma: no cover
    Counter = None
    Histogram = None
    start_http_server = None
    CollectorRegistry = None

# Registro propio (no el global): si el módulo se importa dos veces (tests,
# notebooks) no falla con "Duplicated timeseries".
_REGISTRY = CollectorRegistry() if CollectorRegistry is not None else None

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("mqtt-bridge")

# ── Configuración ─────────────────────────────────────────────
MQTT_HOST  = os.getenv("MQTT_HOST",  "mosquitto")
MQTT_PORT  = int(os.getenv("MQTT_PORT",  "1883"))
MQTT_TOPIC = os.getenv("MQTT_TOPIC", "sensors/telemetry")
MQTT_QOS   = int(os.getenv("MQTT_QOS",   "1"))

KAFKA_BOOTSTRAP = os.getenv("KAFKA_BOOTSTRAP", "redpanda:29092")
KAFKA_TOPIC     = os.getenv("KAFKA_TOPIC",     "sensors_raw")
KAFKA_KEY_FIELD = os.getenv("KAFKA_KEY_FIELD", "device_id")
KAFKA_ACKS      = os.getenv("KAFKA_ACKS",      "all")

# Configuración del productor confluent-kafka: idempotente, acks=all, con
# reintentos y pequeño batching (linger 20 ms) para throughput.
KAFKA_CONF = {
    "bootstrap.servers":  KAFKA_BOOTSTRAP,
    "acks":               KAFKA_ACKS,
    "enable.idempotence": True,
    "retries":            10,
    "retry.backoff.ms":   500,
    "linger.ms":          20,
    "batch.num.messages": 1000,
    "client.id":          "mqtt_to_redpanda_bridge",
}

# Unidades de temperatura aceptadas
VALID_UNITS = {"C", "F", "K"}
"""Unidades de temperatura aceptadas por el puente (Celsius, Fahrenheit, Kelvin)."""

METRICS_PORT = int(os.getenv("METRICS_PORT", "9101"))
PRODUCE_RETRIES = int(os.getenv("PRODUCE_RETRIES", "5"))
"""Reintentos de ``produce`` cuando el buffer interno del productor está lleno."""

_running = True
_stats = {"received": 0, "forwarded": 0, "invalid": 0, "errors": 0}


# ── Métricas Prometheus ───────────────────────────────────────

class _NoMetric:
    """Sustituto sin efecto cuando prometheus_client no está disponible."""

    def labels(self, *args, **kwargs):
        return self

    def inc(self, amount=1):
        pass

    def observe(self, value):
        pass


def _counter(name: str, doc: str, labels=()):
    """Crea un Counter de Prometheus, o un sustituto inerte si no hay librería."""
    if Counter is None:
        return _NoMetric()
    return Counter(name, doc, labels, registry=_REGISTRY)


M_RECEIVED  = _counter("iot_bridge_messages_received_total", "Mensajes MQTT recibidos")
M_FORWARDED = _counter("iot_bridge_messages_forwarded_total", "Mensajes producidos a Kafka")
M_INVALID   = _counter("iot_bridge_messages_invalid_total",
                       "Mensajes descartados por no cumplir el esquema", ["reason"])
M_ERRORS    = _counter("iot_bridge_errors_total", "Errores de producción/entrega a Kafka")
M_RETRIES   = _counter("iot_bridge_produce_retries_total",
                       "Reintentos de produce por buffer lleno")

M_LATENCY = (
    Histogram(
        "iot_bridge_ingest_latency_seconds",
        "Latencia entre el ts del sensor y la recepción en el puente",
        buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
        registry=_REGISTRY,
    )
    if Histogram is not None
    else _NoMetric()
)

MAX_LATENCY_S = 86400.0
"""Latencias superiores (1 día) se descartan: casi seguro es un ``ts`` erróneo."""

MAX_CLOCK_SKEW_S = 5.0
"""Tolerancia a desfase de reloj: un ``ts`` futuro dentro de este margen cuenta como 0 s."""


def ingest_latency_s(ts_value, ingested_ms: float) -> Optional[float]:
    """Calcula la latencia sensor → puente en segundos.

    Acepta ``ts`` como string ISO-8601 (con ``Z``, offset o sin zona; sin zona se
    asume UTC) o como número epoch (segundos, o milisegundos si es >= 1e11). El
    ``ts`` del simulador tiene resolución de 1 s, así que la latencia puede
    aparecer inflada hasta 1 s.

    Args:
        ts_value: Valor del campo ``ts`` del mensaje.
        ingested_ms: Instante de recepción en milisegundos epoch.

    Returns:
        Latencia en segundos (>= 0), o ``None`` si ``ts`` no se puede interpretar,
        es futuro más allá de ``MAX_CLOCK_SKEW_S`` o supera ``MAX_LATENCY_S``.
    """
    try:
        if isinstance(ts_value, bool):
            return None
        if isinstance(ts_value, (int, float)):
            if not math.isfinite(ts_value):
                return None
            ts_s = ts_value / 1000.0 if abs(ts_value) >= 1e11 else float(ts_value)
        elif isinstance(ts_value, str):
            dt = datetime.fromisoformat(ts_value.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts_s = dt.timestamp()
        else:
            return None
        latency = ingested_ms / 1000.0 - ts_s
    except (ValueError, OverflowError, OSError, TypeError):
        return None
    if not math.isfinite(latency) or latency < -MAX_CLOCK_SKEW_S or latency > MAX_LATENCY_S:
        return None
    return max(latency, 0.0)


def _count_invalid(reason: str) -> None:
    """Suma un mensaje inválido en ``_stats`` y en la métrica (motivo de baja cardinalidad)."""
    _stats["invalid"] += 1
    M_INVALID.labels(reason).inc()


def start_metrics_server(port: int = METRICS_PORT) -> bool:
    """Arranca el servidor HTTP de métricas Prometheus (0.0.0.0:port).

    Si no hay ``prometheus_client``, el puerto es 0 o está ocupado, avisa con un
    warning y el puente continúa sin métricas.

    Args:
        port: Puerto TCP; 0 desactiva las métricas.

    Returns:
        True si el servidor quedó escuchando.
    """
    if not port or start_http_server is None:
        log.warning("Métricas Prometheus desactivadas (puerto=%s, librería=%s)",
                    port, start_http_server is not None)
        return False
    try:
        start_http_server(port, addr="0.0.0.0", registry=_REGISTRY)
        log.info("Métricas Prometheus en http://0.0.0.0:%d/metrics", port)
        return True
    except OSError as e:
        log.warning("No se pudo abrir el puerto de métricas %d (%s); sigo sin métricas", port, e)
        return False


# ── Validación de esquema ─────────────────────────────────────

def validate(payload: dict) -> Optional[str]:
    """Valida el esquema mínimo de un mensaje de sensor.

    Comprueba que ``device_id`` sea un string no vacío, que ``temperature``
    exista y sea convertible a float, que ``unit`` sea C/F/K (sin distinguir
    mayúsculas) y que ``ts`` esté presente.

    Args:
        payload: Mensaje ya decodificado desde JSON (objeto).

    Returns:
        ``None`` si el mensaje es válido; en otro caso, un texto con el motivo
        de rechazo.
    """
    if not isinstance(payload.get("device_id"), str) or not payload["device_id"].strip():
        return "device_id ausente o vacío"

    temp = payload.get("temperature")
    if temp is None:
        return "campo 'temperature' ausente"
    try:
        value = float(temp)
    except (TypeError, ValueError):
        return f"temperature no es numérico: {temp!r}"
    if not math.isfinite(value):
        return f"temperature no es finita (NaN/inf): {temp!r}"

    unit = payload.get("unit", "")
    if str(unit).upper() not in VALID_UNITS:
        return f"unidad no reconocida: {unit!r} (esperado C, F o K)"

    if not payload.get("ts"):
        return "campo 'ts' ausente"

    return None  # válido


# ── Kafka callbacks ───────────────────────────────────────────

def delivery_report(err, msg):
    """Callback de entrega de confluent-kafka: cuenta errores y registra éxitos (debug).

    Args:
        err: ``KafkaError`` si la entrega falló; ``None`` si fue correcta.
        msg: Mensaje Kafka entregado (topic, partición y offset).
    """
    if err is not None:
        _stats["errors"] += 1
        M_ERRORS.inc()
        log.error("Kafka delivery failed: %s", err)
    else:
        log.debug("Delivered → %s [%d] offset=%d",
                  msg.topic(), msg.partition(), msg.offset())


def extract_key(payload: dict) -> Optional[str]:
    """Obtiene la clave Kafka del mensaje según ``KAFKA_KEY_FIELD``.

    Args:
        payload: Mensaje ya validado.

    Returns:
        El valor del campo clave como string, o ``None`` si no está presente.
    """
    if KAFKA_KEY_FIELD and KAFKA_KEY_FIELD in payload:
        return str(payload[KAFKA_KEY_FIELD])
    return None


def produce_with_retry(producer, topic, key, value, on_delivery=None,
                       retries: int = PRODUCE_RETRIES, sleep=time.sleep) -> bool:
    """Produce a Kafka reintentando si el buffer interno del productor está lleno.

    Perder un mensaje rompe la hash-chain de esa máquina, así que ante
    ``BufferError`` se cede tiempo al productor (``poll``) y se vuelve a
    intentar antes de darlo por perdido.

    Args:
        producer: ``confluent_kafka.Producer`` (o compatible).
        topic: Topic destino.
        key: Clave en bytes, o ``None``.
        value: Valor en bytes.
        on_delivery: Callback de entrega.
        retries: Reintentos tras el primer intento.
        sleep: Función de espera (inyectable en tests).

    Returns:
        True si el mensaje quedó encolado; False si se agotaron los reintentos.
    """
    for attempt in range(retries + 1):
        try:
            producer.produce(topic=topic, key=key, value=value, on_delivery=on_delivery)
            return True
        except BufferError:
            if attempt >= retries:
                break
            M_RETRIES.inc()
            log.warning("Buffer Kafka lleno (intento %d/%d), espero y reintento",
                        attempt + 1, retries + 1)
            producer.poll(0.5 * (attempt + 1))  # procesa entregas y libera hueco
            sleep(0.05 * (attempt + 1))
    log.error("MENSAJE PERDIDO: buffer Kafka lleno tras %d intentos; "
              "la hash-chain del dispositivo quedará rota (key=%r)", retries + 1, key)
    return False


# ── MQTT callbacks ────────────────────────────────────────────

def on_connect(client, userdata, flags, reason_code, properties=None):
    """Callback MQTT de conexión: al conectar se suscribe a ``MQTT_TOPIC`` con ``MQTT_QOS``.

    Args:
        client: Cliente paho-mqtt.
        userdata: Datos de usuario (no se usan aquí).
        flags: Flags de conexión de la sesión MQTT.
        reason_code: Código de resultado; ``0`` indica éxito.
        properties: Propiedades MQTT v5 (opcional).
    """
    if reason_code == 0:
        log.info("MQTT conectado a %s:%s", MQTT_HOST, MQTT_PORT)
        client.subscribe(MQTT_TOPIC, qos=MQTT_QOS)
        log.info("Suscrito a topic=%s qos=%s", MQTT_TOPIC, MQTT_QOS)
    else:
        log.error("Conexión MQTT fallida reason_code=%s", reason_code)


def on_message(client, userdata, msg):
    """Cada mensaje MQTT → validar → producir a Kafka.

    Pasos: decodificar UTF-8, parsear JSON (debe ser un objeto), validar con
    :func:`validate`, enriquecer con ``_mqtt_topic``/``_mqtt_qos``/``_ingested_at``
    y producir a ``KAFKA_TOPIC``. Los mensajes inválidos se descartan con un
    warning y se contabilizan en ``_stats``.

    Args:
        client: Cliente paho-mqtt.
        userdata: Diccionario con la clave ``"producer"`` (``Producer`` de Kafka).
        msg: Mensaje MQTT recibido (``topic``, ``payload``, ``qos``).
    """
    producer: Producer = userdata["producer"]
    _stats["received"] += 1
    M_RECEIVED.inc()

    # 1. Decodificar bytes
    try:
        raw = msg.payload.decode("utf-8", errors="strict")
    except Exception as e:
        _count_invalid("not_utf8")
        log.warning("Payload no es UTF-8 (descartado): %s", e)
        return

    # 2. Parsear JSON
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("El JSON no es un objeto")
    except Exception as e:
        _count_invalid("bad_json")
        log.warning("JSON inválido (descartado): %s | raw=%r", e, raw[:200])
        return

    # 3. Validar esquema de sensor
    error = validate(payload)
    if error:
        _count_invalid("schema")
        log.warning("Mensaje rechazado — %s | payload=%r", error, payload)
        return

    # 4. Enriquecer con metadatos de trazabilidad
    payload["unit"] = payload["unit"].upper()  # normalizar a mayúsculas
    payload["_mqtt_topic"]   = msg.topic
    payload["_mqtt_qos"]     = msg.qos
    payload["_ingested_at"]  = int(time.time() * 1000)
    latency = ingest_latency_s(payload.get("ts"), payload["_ingested_at"])

    key   = extract_key(payload)
    value = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    # 5. Producir a Kafka (con reintento si el buffer está lleno)
    try:
        ok = produce_with_retry(
            producer, KAFKA_TOPIC,
            key.encode("utf-8") if key else None, value, delivery_report,
        )
        producer.poll(0)
        if ok:
            _stats["forwarded"] += 1
            M_FORWARDED.inc()
            if latency is not None:
                M_LATENCY.observe(latency)
            log.info("↦ %s | %.2f%s → %s",
                     payload["device_id"], float(payload["temperature"]), payload["unit"], KAFKA_TOPIC)
        else:
            _stats["errors"] += 1
            M_ERRORS.inc()
    except Exception as e:
        _stats["errors"] += 1
        M_ERRORS.inc()
        log.exception("Error produciendo a Kafka: %s", e)


def on_disconnect(client, userdata, flags, reason_code, properties=None):
    """Callback MQTT de desconexión: avisa si fue inesperada (``reason_code`` distinto de 0)."""
    if reason_code != 0:
        log.warning("Desconexión inesperada MQTT reason_code=%s", reason_code)


# ── Shutdown ──────────────────────────────────────────────────

def handle_shutdown(signum, frame):
    """Manejador de SIGINT/SIGTERM: pone ``_running`` a False para salir del bucle principal.

    Args:
        signum: Número de la señal recibida.
        frame: Frame de ejecución actual (no se usa).
    """
    global _running
    log.info("Señal %s recibida. Cerrando bridge...", signum)
    _running = False


# ── Main ──────────────────────────────────────────────────────

def main():
    """Punto de entrada: crea el productor Kafka y el cliente MQTT y espera hasta la señal de parada.

    Al terminar detiene el loop MQTT, desconecta y hace ``flush`` del productor
    (10 s) antes de mostrar las estadísticas finales.
    """
    signal.signal(signal.SIGINT,  handle_shutdown)
    signal.signal(signal.SIGTERM, handle_shutdown)

    log.info("Bridge: MQTT %s:%s (%s) → Kafka %s topic=%s",
             MQTT_HOST, MQTT_PORT, MQTT_TOPIC, KAFKA_BOOTSTRAP, KAFKA_TOPIC)

    start_metrics_server()
    producer = Producer(KAFKA_CONF)

    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id="mqtt_to_redpanda_bridge",
    )
    client.user_data_set({"producer": producer})
    client.on_connect    = on_connect
    client.on_message    = on_message
    client.on_disconnect = on_disconnect

    client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
    client.loop_start()

    log.info("Bridge en ejecución. Ctrl+C para detener.")
    try:
        while _running:
            time.sleep(0.2)
    finally:
        log.info("Deteniendo loop MQTT...")
        client.loop_stop()
        client.disconnect()

        log.info("Flush Kafka producer...")
        producer.flush(10)

        log.info("Bridge detenido. Stats finales: %s", _stats)


if __name__ == "__main__":
    main()
