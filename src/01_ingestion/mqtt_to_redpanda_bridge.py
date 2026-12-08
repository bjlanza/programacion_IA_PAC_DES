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
  KAFKA_ACKS (all), KAFKA_KEY_FIELD (device_id), LOG_LEVEL (INFO).
"""

import json
import logging
import os
import signal
import time
from typing import Optional

import paho.mqtt.client as mqtt
from confluent_kafka import Producer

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

_running = True
_stats = {"received": 0, "forwarded": 0, "invalid": 0, "errors": 0}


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
        float(temp)
    except (TypeError, ValueError):
        return f"temperature no es numérico: {temp!r}"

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

    # 1. Decodificar bytes
    try:
        raw = msg.payload.decode("utf-8", errors="strict")
    except Exception as e:
        _stats["invalid"] += 1
        log.warning("Payload no es UTF-8 (descartado): %s", e)
        return

    # 2. Parsear JSON
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("El JSON no es un objeto")
    except Exception as e:
        _stats["invalid"] += 1
        log.warning("JSON inválido (descartado): %s | raw=%r", e, raw[:200])
        return

    # 3. Validar esquema de sensor
    error = validate(payload)
    if error:
        _stats["invalid"] += 1
        log.warning("Mensaje rechazado — %s | payload=%r", error, payload)
        return

    # 4. Enriquecer con metadatos de trazabilidad
    payload["unit"] = payload["unit"].upper()  # normalizar a mayúsculas
    payload["_mqtt_topic"]   = msg.topic
    payload["_mqtt_qos"]     = msg.qos
    payload["_ingested_at"]  = int(time.time() * 1000)

    key   = extract_key(payload)
    value = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    # 5. Producir a Kafka
    try:
        producer.produce(
            topic=KAFKA_TOPIC,
            key=key.encode("utf-8") if key else None,
            value=value,
            on_delivery=delivery_report,
        )
        producer.poll(0)
        _stats["forwarded"] += 1
        log.info("↦ %s | %.2f%s → %s",
                 payload["device_id"], payload["temperature"], payload["unit"], KAFKA_TOPIC)
    except BufferError:
        log.warning("Buffer Kafka lleno, forzando flush...")
        producer.flush(2)
    except Exception as e:
        _stats["errors"] += 1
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
