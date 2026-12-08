"""
flink_hash_verifier_job.py — Seguridad: Verificación de Hash-Chain con Flink

Consume de 'sensors_raw', verifica la integridad de la cadena SHA256 por
dispositivo y enruta los mensajes:

  ✅ sensors_verified  → mensajes con cadena íntegra
  ❌ sensors_invalid   → mensajes con cadena rota (DLQ) + reason="hash_chain_broken"

Algoritmo Hash-Chain:
  · El sensor_simulator mantiene un estado: prev_hash por dispositivo.
  · Cada mensaje incluye: "prev_hash" (hash anterior) y "hash" (hash actual).
  · hash = SHA256(json_del_payload_sin_campos_hash + prev_hash)
  · Flink mantiene el ÚLTIMO hash válido por device_id como estado.
  · Si hash_recibido ≠ SHA256(content + prev_hash_en_flink) → TAMPERING detectado.

Checkpoints (`pipeline-resume` tras parar el Codespace):
  · Los operadores llevan uid() estable; el estado y los offsets de Kafka se guardan cada 30 s
    (configuración en FLINK_PROPERTIES del docker-compose) y `pipeline-resume` restaura con `flink run -s`.
  · Los KafkaSink son AT_LEAST_ONCE: tras restaurar puede haber mensajes duplicados en los topics.

Estado Flink:
  · Keyed por device_id → ValueState[str] con el último hash válido.
  · Estado inicializado con GENESIS_HASH ("0"*64) para el primer mensaje.

Ejecutar en el contenedor jobmanager:
  flink run -py /opt/flink/jobs/flink_hash_verifier_job.py

Posición en el pipeline:
  Kafka 'sensors_raw' → **este job** (paralelo a la normalización) →
  'sensors_verified' (íntegros) y 'sensors_invalid' (DLQ, cadena rota).
  El dashboard Streamlit (pestaña Hash Chain) lee ambos topics.

Variables de entorno:
  KAFKA_BROKER    (default: redpanda:29092)
  KAFKA_INPUT     (default: sensors_raw)
  KAFKA_VERIFIED  (default: sensors_verified)
  KAFKA_DLQ       (default: sensors_invalid)
  LOG_LEVEL       (default: INFO)
"""

import hashlib
import json
import logging
import os

from pyflink.common import Types, WatermarkStrategy
from pyflink.common.serialization import SimpleStringSchema
from pyflink.datastream import StreamExecutionEnvironment
from pyflink.datastream.connectors.kafka import (
    DeliveryGuarantee,
    KafkaOffsetsInitializer,
    KafkaRecordSerializationSchema,
    KafkaSink,
    KafkaSource,
)
from pyflink.datastream.functions import KeyedProcessFunction
from pyflink.datastream.state import ValueStateDescriptor

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("flink-hash-verifier")

KAFKA_BROKER   = os.getenv("KAFKA_BROKER",   "redpanda:29092")
KAFKA_INPUT    = os.getenv("KAFKA_INPUT",    "sensors_raw")
KAFKA_VERIFIED = os.getenv("KAFKA_VERIFIED", "sensors_verified")
KAFKA_DLQ      = os.getenv("KAFKA_DLQ",      "sensors_invalid")

GENESIS_HASH = "0" * 64
"""``prev_hash`` esperado para el primer mensaje de cada dispositivo (64 ceros)."""

# Campos añadidos por el bridge DESPUÉS de que el simulador firmó el mensaje.
# Deben excluirse del hash para que la verificación coincida con la firma original.
BRIDGE_ADDED_FIELDS = {"_ingested_at", "_mqtt_topic", "_mqtt_qos"}
EXCLUDE_FROM_HASH   = {"hash", "prev_hash"} | BRIDGE_ADDED_FIELDS
"""Campos que no participan en el hash (``hash``, ``prev_hash`` y los del bridge)."""


def compute_hash(payload: dict, prev_hash: str) -> str:
    """Replica el cálculo del simulador: SHA256(campos_originales + prev_hash).

    El simulador firma con todos los campos excepto 'hash' y 'prev_hash'.
    El bridge añade _ingested_at/_mqtt_topic/_mqtt_qos después de la firma,
    por lo que también se excluyen aquí para que el resultado sea idéntico.

    Args:
        payload: Mensaje de ``sensors_raw`` ya decodificado.
        prev_hash: Hash del mensaje anterior del mismo dispositivo.

    Returns:
        Digest SHA256 en hexadecimal (64 caracteres).
    """
    content = {k: v for k, v in payload.items() if k not in EXCLUDE_FROM_HASH}
    raw = json.dumps(content, sort_keys=True) + prev_hash
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class HashChainVerifier(KeyedProcessFunction):
    """Función stateful keyed por device_id que verifica la hash-chain.

    Para cada mensaje:
      1. Recupera el último hash válido del estado (o GENESIS si es el primero).
      2. Recomputa el hash esperado con SHA256.
      3. Si coincide → emite al stream principal y actualiza el estado.
      4. Si no coincide → emite al side output (DLQ) con motivo de rechazo.
    """

    def open(self, runtime_context):
        """Inicializa el estado Flink ``last_valid_hash`` (ValueState de tipo STRING).

        Args:
            runtime_context: Contexto de ejecución de Flink para este operador.
        """
        descriptor = ValueStateDescriptor("last_valid_hash", Types.STRING())
        self.last_hash_state = runtime_context.get_state(descriptor)

    def process_element(self, raw_msg: str, ctx):
        """Verifica un mensaje y lo etiqueta como ``"ok"`` o ``"dlq"``.

        Args:
            raw_msg: Mensaje JSON en texto, tal como llega de ``sensors_raw``.
            ctx: Contexto del ``KeyedProcessFunction`` (no se usa).

        Yields:
            Tuplas ``(etiqueta, texto)``: ``("ok", mensaje_original)`` si la
            cadena es íntegra, o ``("dlq", json_con_reason)`` si el JSON es
            inválido, el ``prev_hash`` no coincide con el estado o el ``hash``
            es incorrecto.
        """
        try:
            data = json.loads(raw_msg)
        except json.JSONDecodeError:
            bad = json.dumps({
                "raw":    raw_msg[:500],
                "reason": "JSON inválido en hash verifier",
            })
            yield "dlq", bad
            return

        reported_hash  = data.get("hash", "")
        reported_prev  = data.get("prev_hash", GENESIS_HASH)

        state_hash = self.last_hash_state.value() or GENESIS_HASH

        # Verificación 1: prev_hash coincide con estado Flink
        if reported_prev != state_hash:
            data["reason"]        = "hash_chain_broken: prev_hash no coincide con estado Flink"
            data["expected_prev"] = state_hash
            yield "dlq", json.dumps(data)
            return

        # Verificación 2: hash declarado es correcto
        expected_hash = compute_hash(data, reported_prev)
        if reported_hash != expected_hash:
            data["reason"]         = "hash_chain_broken: hash incorrecto (posible manipulación)"
            data["expected_hash"]  = expected_hash
            yield "dlq", json.dumps(data)
            return

        # ✅ Cadena íntegra → actualizar estado y emitir
        self.last_hash_state.update(reported_hash)
        yield "ok", raw_msg


def _device_key(msg) -> str:
    """Extrae el ``device_id`` de un mensaje crudo para usarlo como clave de ``key_by``.

    Nunca lanza: un mensaje que empieza por ``{`` pero no es JSON válido (o cuyo
    JSON no es un objeto) recibe la clave ``"unknown"`` en lugar de tumbar el job
    en bucle de reinicios. Así llega al verificador, que lo envía a la DLQ.

    Args:
        msg: Mensaje de ``sensors_raw`` en texto.

    Returns:
        El ``device_id`` como string, o ``"unknown"`` si no se puede obtener.
    """
    try:
        if not msg.startswith("{"):
            return "unknown"
        return str(json.loads(msg).get("device_id", "unknown"))
    except (ValueError, TypeError, AttributeError):
        return "unknown"


def main():
    """Construye y lanza el job: KafkaSource ``sensors_raw`` → key_by device_id → verificador → dos KafkaSink."""
    env = StreamExecutionEnvironment.get_execution_environment()
    env.set_parallelism(1)

    source = (
        KafkaSource.builder()
        .set_bootstrap_servers(KAFKA_BROKER)
        .set_topics(KAFKA_INPUT)
        .set_group_id("flink-hash-verifier")
        .set_starting_offsets(KafkaOffsetsInitializer.earliest())
        .set_value_only_deserializer(SimpleStringSchema())
        .build()
    )

    def _kafka_sink(topic: str) -> KafkaSink:
        """Crea un KafkaSink (texto, at-least-once) hacia ``topic``."""
        return (
            KafkaSink.builder()
            .set_bootstrap_servers(KAFKA_BROKER)
            .set_record_serializer(
                KafkaRecordSerializationSchema.builder()
                .set_topic(topic)
                .set_value_serialization_schema(SimpleStringSchema())
                .build()
            )
            .set_delivery_guarantee(DeliveryGuarantee.AT_LEAST_ONCE)
            .build()
        )

    # uid() fija un identificador estable por operador: es lo que permite restaurar el estado
    # (ValueState del verificador y offsets de Kafka) desde un checkpoint tras reanudar el Codespace.
    stream = env.from_source(source, WatermarkStrategy.no_watermarks(), "Kafka Source").uid("hash-kafka-source")

    # Keyear por device_id para que el estado sea independiente por máquina
    # El campo device_id está dentro del JSON, así que lo extraemos primero
    keyed = stream.key_by(_device_key)

    tagged_stream = keyed.process(
        HashChainVerifier(),
        Types.TUPLE([Types.STRING(), Types.STRING()])
    ).uid("hash-chain-verifier")

    # Stream principal → sensors_verified
    tagged_stream.filter(lambda t: t[0] == "ok").uid("hash-filter-ok") \
                 .map(lambda t: t[1], Types.STRING()).uid("hash-map-ok") \
                 .sink_to(_kafka_sink(KAFKA_VERIFIED)).uid("hash-sink-verified")

    # DLQ → sensors_invalid
    tagged_stream.filter(lambda t: t[0] == "dlq").uid("hash-filter-dlq") \
                 .map(lambda t: t[1], Types.STRING()).uid("hash-map-dlq") \
                 .sink_to(_kafka_sink(KAFKA_DLQ)).uid("hash-sink-dlq")

    log.info("Hash verifier: %s → %s (DLQ: %s)", KAFKA_INPUT, KAFKA_VERIFIED, KAFKA_DLQ)
    env.execute("sensor-hash-chain-verifier")


if __name__ == "__main__":
    main()
