"""
sensor_simulator.py - Simulador de sensores IoT → MQTT (ILERNA Smart-Industry)

Emula N máquinas industriales enviando temperatura en C/F/K con:
  · Hash-Chaining SHA256: cada mensaje incluye su hash y el hash del anterior.
    Esto permite verificar la integridad de la cadena en Flink (no repudio).
  · Fallos simulados: JSON malformado, campos faltantes, unidades incorrectas,
    temperaturas imposibles y rotura deliberada de la cadena de hashes.

Schema publicado:
  {
    "device_id":   "machine-001",
    "temperature": 176.5,
    "unit":        "F",
    "ts":          "2026-03-10T12:00:00Z",
    "prev_hash":   "abc123...",   ← hash del mensaje anterior (GENESIS="0"*64 si es el primero)
    "hash":        "def456..."    ← SHA256(payload_sin_hash + prev_hash)
  }

Posición en el pipeline:
  **este simulador** → MQTT (mosquitto:1883, topic 'sensors/telemetry')
    → mqtt_to_redpanda_bridge → Kafka 'sensors_raw' → Flink

Uso:
  alias ``sim`` (devcontainer: 5 máquinas, fault-rate 0.1) o
  ``python src/01_ingestion/sensor_simulator.py --machines N --interval S --fault-rate F --once --reset-chain``
  (todas las opciones son opcionales)

Variables de entorno:
  MQTT_HOST (mosquitto), MQTT_PORT (1883), MQTT_TOPIC (sensors/telemetry),
  SIM_CHAIN_STATE (/tmp/sim_chain_state.json), LOG_LEVEL (INFO).

Persistencia de la cadena:
  El último hash de cada dispositivo se guarda en un JSON (env SIM_CHAIN_STATE,
  por defecto /tmp/sim_chain_state.json). Así, si solo se reinicia el simulador,
  la cadena continúa donde se quedó y Flink (que conserva su estado) sigue
  aceptando los mensajes. Tras purgar los topics/estado de Flink hay que usar
  --reset-chain para que ambos vuelvan a empezar desde GENESIS.
"""

import argparse
import hashlib
import json
import logging
import math
import os
import random
import signal
import time

import paho.mqtt.client as mqtt

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("sensor-simulator")

# ── Configuración ─────────────────────────────────────────────
MQTT_HOST  = os.getenv("MQTT_HOST",  "mosquitto")
MQTT_PORT  = int(os.getenv("MQTT_PORT", "1883"))
MQTT_TOPIC = os.getenv("MQTT_TOPIC", "sensors/telemetry")

MACHINE_PROFILES = {
    # Perfil por máquina: temperatura base (°C) y amplitud de la sinusoide (periodo 120 s)
    "machine-001": {"base_c": 65.0, "amplitude": 8.0},
    "machine-002": {"base_c": 75.0, "amplitude": 10.0},
    "machine-003": {"base_c": 55.0, "amplitude": 5.0},
    "machine-004": {"base_c": 82.0, "amplitude": 12.0},  # suele superar 80°C → alerta
    "machine-005": {"base_c": 70.0, "amplitude": 6.0},
}

UNITS = ["C", "F", "K"]
"""Unidades en las que se publica cada lectura (se elige una al azar)."""
GENESIS_HASH = "0" * 64   # hash inicial de la cadena (bloque génesis)
"""Valor de ``prev_hash`` del primer mensaje de cada dispositivo (64 ceros)."""
CHAIN_STATE_FILE = os.getenv("SIM_CHAIN_STATE", "/tmp/sim_chain_state.json")
"""Ruta del JSON donde se persiste el último hash por dispositivo."""

_running = True
# Estado de la cadena de hashes por dispositivo (en memoria del simulador)
_chain_state: dict[str, str] = {}   # device_id → último hash publicado


def signal_handler(sig, frame):
    """Manejador de SIGINT/SIGTERM: pone ``_running`` a False para parar el bucle de ``run``."""
    global _running
    log.info("Señal recibida, deteniendo simulador...")
    _running = False


# ── Hash-Chaining ─────────────────────────────────────────────

def compute_hash(payload: dict, prev_hash: str) -> str:
    """Calcula SHA256 del contenido del mensaje + prev_hash.

    Los campos 'hash' y 'prev_hash' se excluyen del cálculo para evitar
    circularidad. El sort_keys garantiza determinismo independiente del orden.

    Args:
        payload: Mensaje del sensor (puede contener ya 'hash'/'prev_hash').
        prev_hash: Hash del mensaje anterior del mismo dispositivo.

    Returns:
        Digest SHA256 en hexadecimal (64 caracteres).
    """
    content = {k: v for k, v in payload.items() if k not in ("hash", "prev_hash")}
    raw = json.dumps(content, sort_keys=True) + prev_hash
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def sign_message(payload: dict, device_id: str, advance: bool = True) -> dict:
    """Añade prev_hash y hash al payload.

    Si advance=True (por defecto) actualiza el estado de la cadena: el siguiente
    mensaje se encadenará a este. Con advance=False el mensaje se firma pero la
    cadena NO avanza; se usa para mensajes que el bridge va a rechazar (Flink
    nunca los verá, así que no deben formar parte de la cadena).

    Args:
        payload: Mensaje a firmar (se modifica in situ).
        device_id: Dispositivo cuyo estado de cadena se usa.
        advance: Si es True, el hash resultante pasa a ser el ``prev_hash``
            del siguiente mensaje.

    Returns:
        El mismo ``payload`` con los campos ``prev_hash`` y ``hash`` añadidos.
    """
    prev_hash = _chain_state.get(device_id, GENESIS_HASH)
    payload["prev_hash"] = prev_hash
    payload["hash"]      = compute_hash(payload, prev_hash)
    if advance:
        _chain_state[device_id] = payload["hash"]
    return payload


# ── Persistencia del estado de la cadena ──────────────────────

def load_chain_state(path: str | None = None) -> dict[str, str]:
    """Lee el estado guardado. Si el fichero no existe o está corrupto, {} (GENESIS).

    Args:
        path: Ruta del JSON; por defecto ``CHAIN_STATE_FILE``.

    Returns:
        Diccionario ``device_id → último hash``.
    """
    path = path or CHAIN_STATE_FILE
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        log.warning("Estado de cadena ilegible (%s); se empieza desde GENESIS", e)
    return {}


def save_chain_state(path: str | None = None) -> None:
    """Guarda _chain_state de forma atómica (fichero temporal + rename).

    Args:
        path: Ruta del JSON; por defecto ``CHAIN_STATE_FILE``. Los errores de
            escritura solo generan un warning.
    """
    path = path or CHAIN_STATE_FILE
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_chain_state, f)
        os.replace(tmp, path)
    except OSError as e:
        log.warning("No se pudo guardar el estado de la cadena: %s", e)


def reset_chain_state(path: str | None = None) -> None:
    """Borra el fichero de estado (usar tras purgar topics / reiniciar Flink).

    Args:
        path: Ruta del JSON; por defecto ``CHAIN_STATE_FILE``. Si no existe, no hace nada.
    """
    try:
        os.remove(path or CHAIN_STATE_FILE)
    except FileNotFoundError:
        pass


# ── Generación de lecturas ────────────────────────────────────

def celsius_to_unit(temp_c: float, unit: str) -> float:
    """Convierte una temperatura en °C a la unidad indicada.

    Args:
        temp_c: Temperatura en Celsius.
        unit: "F", "K" o cualquier otro valor (se devuelve en Celsius).

    Returns:
        Temperatura expresada en ``unit``.
    """
    if unit == "F":
        return temp_c * 9 / 5 + 32
    if unit == "K":
        return temp_c + 273.15
    return temp_c


def generate_reading(machine_id: str, t: float) -> dict:
    """Genera una lectura válida y firmada (avanza la cadena de hashes).

    La temperatura sigue ``base_c + amplitude·sin(2πt/120) + ruido gaussiano(σ=1.5)``
    y se expresa en una unidad aleatoria de ``UNITS``.

    Args:
        machine_id: Clave de ``MACHINE_PROFILES`` (p. ej. "machine-001").
        t: Segundos transcurridos desde el inicio de la simulación.

    Returns:
        Mensaje con ``device_id``, ``temperature``, ``unit``, ``ts``,
        ``prev_hash`` y ``hash``.
    """
    profile = MACHINE_PROFILES[machine_id]
    temp_c = (
        profile["base_c"]
        + profile["amplitude"] * math.sin(2 * math.pi * t / 120)
        + random.gauss(0, 1.5)
    )
    unit = random.choice(UNITS)
    payload = {
        "device_id":   machine_id,
        "temperature": round(celsius_to_unit(temp_c, unit), 2),
        "unit":        unit,
        "ts":          time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    return sign_message(payload, machine_id)


def generate_fault(machine_id: str) -> str:
    """Genera un mensaje defectuoso. Puede incluir rotura de cadena.

    Tipos (al azar): ``bad_json``, ``missing_field``, ``extreme_temp``,
    ``bad_unit`` y ``broken_chain``.

    Args:
        machine_id: Dispositivo que "emite" el fallo.

    Returns:
        El mensaje ya serializado como texto (JSON, o JSON inválido en ``bad_json``).
    """
    fault_type = random.choice([
        "bad_json", "missing_field", "extreme_temp", "bad_unit", "broken_chain"
    ])
    if fault_type == "bad_json":
        return "{device_id: machine-bad, INVALID..."
    # OJO con la cadena: el bridge rechaza missing_field y bad_unit, así que
    # Flink nunca los recibe. Se firman con advance=False para que no avancen
    # _chain_state; si avanzaran, todos los mensajes posteriores del dispositivo
    # fallarían la verificación (prev_hash no coincide) y acabarían en la DLQ.
    elif fault_type == "missing_field":
        payload = {"device_id": machine_id, "unit": "C",
                   "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        return json.dumps(sign_message(payload, machine_id, advance=False))
    elif fault_type == "extreme_temp":
        # Sí pasa el bridge (es numérico y la unidad es válida) y llega a Flink,
        # por eso este mensaje DEBE avanzar la cadena. La normalización lo
        # rechazará después por temperatura fuera de rango.
        payload = {"device_id": machine_id, "temperature": 99999.0, "unit": "C",
                   "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        return json.dumps(sign_message(payload, machine_id))
    elif fault_type == "bad_unit":
        payload = {"device_id": machine_id, "temperature": 75.0, "unit": "RANKINE",
                   "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        return json.dumps(sign_message(payload, machine_id, advance=False))
    else:  # broken_chain: mensaje válido pero con hash manipulado
        last_good = _chain_state.get(machine_id, GENESIS_HASH)
        payload = generate_reading(machine_id, time.time())   # avanza _chain_state...
        _chain_state[machine_id] = last_good                  # ...así que lo restauramos
        payload["prev_hash"] = "tampered_" + "0" * 56   # rompe la cadena
        payload["hash"]      = compute_hash(payload, payload["prev_hash"])
        # El mensaje manipulado va al DLQ y Flink no actualiza su estado; como el
        # simulador tampoco avanza, el siguiente mensaje vuelve a encadenar bien.
        log.warning("💀 CADENA ROTA simulada para %s", machine_id)
        return json.dumps(payload)


# ── MQTT callbacks ────────────────────────────────────────────

def on_connect(client, userdata, flags, reason_code, properties=None):
    """Callback MQTT de conexión: registra si la conexión fue correcta (``reason_code == 0``)."""
    if reason_code == 0:
        log.info("Conectado a MQTT %s:%s | topic=%s", MQTT_HOST, MQTT_PORT, MQTT_TOPIC)
    else:
        log.error("Error MQTT reason_code=%s", reason_code)


def run(machines: list[str], interval: float, fault_rate: float, once: bool):
    """Bucle principal: publica una lectura (o fallo) por máquina y ronda en MQTT.

    Restaura el estado de la cadena desde disco, publica con QoS 1 en
    ``MQTT_TOPIC`` y guarda el estado tras cada mensaje.

    Args:
        machines: IDs de dispositivo a simular.
        interval: Segundos de espera entre rondas.
        fault_rate: Probabilidad (0.0-1.0) de que un mensaje sea un fallo simulado.
        once: Si es True, hace una sola ronda y termina.
    """
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id="ilerna-sensor-simulator",
    )
    client.on_connect = on_connect
    client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
    client.loop_start()
    time.sleep(0.5)

    log.info("Simulando %d máquina(s) | intervalo=%.1fs | fault_rate=%.0f%% | hash-chaining=ON",
             len(machines), interval, fault_rate * 100)

    # Continuar la cadena donde se quedó (útil si solo se reinicia el simulador)
    _chain_state.update(load_chain_state())
    if _chain_state:
        log.info("Cadena restaurada desde %s (%d dispositivos)",
                 CHAIN_STATE_FILE, len(_chain_state))

    start = time.time()
    while _running:
        t = time.time() - start
        for machine_id in machines:
            if random.random() < fault_rate:
                payload = generate_fault(machine_id)
                log.warning("💥 FALLO simulado para %s", machine_id)
            else:
                data    = generate_reading(machine_id, t)
                payload = json.dumps(data)
                log.info("→ %s | %.2f%s | hash=%.8s...",
                         machine_id, data["temperature"], data["unit"], data["hash"])

            result = client.publish(MQTT_TOPIC, payload, qos=1)
            if result.rc != mqtt.MQTT_ERR_SUCCESS:
                log.error("Error MQTT publish rc=%s", result.rc)
            save_chain_state()   # barato: solo unos pocos dispositivos

        if once:
            break
        time.sleep(interval)

    client.loop_stop()
    client.disconnect()
    log.info("Simulador detenido. Estado final de cadenas: %s",
             {k: v[:16] + "..." for k, v in _chain_state.items()})


if __name__ == "__main__":
    signal.signal(signal.SIGINT,  signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    parser = argparse.ArgumentParser(description="Simulador de sensores industriales IoT")
    parser.add_argument("--machines",   type=int,   default=5,    help="Número de máquinas (1-5)")
    parser.add_argument("--interval",   type=float, default=2.0,  help="Segundos entre rondas")
    parser.add_argument("--fault-rate", type=float, default=0.05, help="Tasa de fallos 0.0-1.0")
    parser.add_argument("--once",       action="store_true",      help="Una ronda y salir")
    parser.add_argument("--reset-chain", action="store_true",
                        help="Borra el estado de la cadena (empezar desde GENESIS)")
    args = parser.parse_args()

    if args.reset_chain:
        reset_chain_state()
        log.info("Estado de cadena borrado (%s)", CHAIN_STATE_FILE)

    n = max(1, min(args.machines, len(MACHINE_PROFILES)))
    run(list(MACHINE_PROFILES.keys())[:n], args.interval, args.fault_rate, args.once)
