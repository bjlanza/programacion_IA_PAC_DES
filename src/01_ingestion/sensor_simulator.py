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

Modelo de señal (realista, reproducible):
  Cada máquina tiene su propio perfil (``MACHINE_PROFILES``) y un ``MachineState``:

    temp_c(t) = base_c + deriva + amplitud·sin(2π·t/periodo + fase) + ruido_AR1

  · Periodo y fase propios: las máquinas NO se mueven sincronizadas.
  · Unidad FIJA por máquina (001 C, 002 F, 003 K, 004 C, 005 F): así Flink sigue
    convirtiendo las tres unidades, pero cada sensor es coherente.
  · Ruido con inercia (AR(1)): ``ruido_t = φ·ruido_(t-1) + ε`` con φ≈0.85, de modo
    que lecturas consecutivas están correlacionadas (como un sensor físico).
  · Deriva lenta: paseo aleatorio acotado a ±3 °C que desplaza la línea base.
  · Estados de operación (probabilidades por ronda escaladas por el intervalo):
      - ``produccion``: funcionamiento normal (la curva de arriba).
      - ``parada``: la máquina se detiene (en media cada ~20 min); la temperatura
        decae exponencialmente hacia la ambiente (22 °C).
      - ``arranque``: tras la parada, calentamiento exponencial hasta volver a la
        curva; entonces vuelve a ``produccion``.
  · Episodios de anomalía (lecturas VÁLIDAS, firmadas y en rango, para que la
    pestaña de IA las detecte; no son fallos de mensaje). Se inician con
    probabilidad ``--anomaly-rate`` por máquina y ronda (referida a 2 s) y se
    registran en el log (INFO) al empezar y terminar:
      - ``sobrecalentamiento``: rampa de +15..30 °C durante 1-3 min y recuperación.
      - ``sensor_congelado``: repite exactamente el mismo valor 10-30 lecturas.
      - ``picos``: picos aislados de +10..20 °C durante 20-60 s.
      - ``oscilacion``: oscilación rápida (periodo 8-14 s, amplitud 4-8 °C).
    El payload NO incluye información del episodio: solo el log lo delata.
  · machine-004 (base 77 °C, amplitud 11) supera 80 °C de forma recurrente pero no
    constante; el resto solo lo hace durante un sobrecalentamiento.
  · Toda la aleatoriedad (señal, fallos, episodios) sale de un único
    ``random.Random`` propio; con ``--seed N`` (o env ``SIM_SEED``) la secuencia de
    temperaturas es idéntica entre ejecuciones.

Uso:
  alias ``sim`` (devcontainer: 5 máquinas, fault-rate 0.1) o
  ``python src/01_ingestion/sensor_simulator.py --machines N --interval S --fault-rate F --once --reset-chain --seed N --anomaly-rate R``
  (todas las opciones son opcionales; ``--anomaly-rate`` por defecto 0.02;
  ``--events-out PATH`` o ``-`` para desactivar los eventos de verdad terreno)

Variables de entorno:
  MQTT_HOST (mosquitto), MQTT_PORT (1883), MQTT_TOPIC (sensors/telemetry),
  SIM_CHAIN_STATE (<raíz del repo>/.state/sim_chain_state.json), SIM_SEED (semilla), SIM_EVENTS_OUT (eventos), LOG_LEVEL (INFO).

Eventos de verdad terreno (ground truth):
  Para poder EVALUAR los detectores (regla de Flink, IsolationForest, CUSUM) el
  simulador escribe, aparte del MQTT, un fichero JSON Lines con un evento por línea
  (env SIM_EVENTS_OUT o ``--events-out``; por defecto <raíz del repo>/.state/sim_events.jsonl,
  que está en .gitignore; ``--events-out -`` lo desactiva):
    {"device_id": "machine-004", "event": "episode_start", "type": "picos",
     "ts": "2026-03-10T12:00:00Z", "seed": 42}
  ``event`` es ``episode_start``, ``episode_end``, ``state_change`` (``type`` =
  produccion/parada/arranque) o ``fault`` (``type`` = tipo de fallo de mensaje).
  Se abre en modo añadir (nunca se trunca; borra el fichero a mano para empezar de
  cero) y crece unos pocos cientos de bytes por episodio (del orden de KB por hora).
  NUNCA se incluye en el payload MQTT: el esquema y la cadena de hashes no cambian,
  y escribirlo no consume números aleatorios (la misma semilla da las mismas lecturas).

Persistencia de la cadena:
  El último hash de cada dispositivo se guarda en un JSON (env SIM_CHAIN_STATE,
  por defecto <raíz del repo>/.state/sim_chain_state.json). Así, si solo se reinicia el simulador,
  la cadena continúa donde se quedó y Flink (que conserva su estado) sigue
  aceptando los mensajes. Tras purgar los topics/estado de Flink hay que usar
  --reset-chain para que ambos vuelvan a empezar desde GENESIS.
"""

import argparse
import dataclasses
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
    # Perfil por máquina: base_c (°C), amplitude (°C), period_s (s), phase (rad),
    # unit (fija) y sigma (desviación típica estacionaria del ruido AR(1), °C).
    "machine-001": {"base_c": 65.0, "amplitude": 8.0,  "period_s": 150.0, "phase": 0.0, "unit": "C", "sigma": 1.2},
    "machine-002": {"base_c": 68.0, "amplitude": 8.0,  "period_s": 90.0,  "phase": 1.3, "unit": "F", "sigma": 1.5},
    "machine-003": {"base_c": 55.0, "amplitude": 5.0,  "period_s": 300.0, "phase": 2.6, "unit": "K", "sigma": 0.8},
    "machine-004": {"base_c": 77.0, "amplitude": 11.0, "period_s": 180.0, "phase": 3.9, "unit": "C", "sigma": 1.5},  # supera 80°C con frecuencia → alerta
    "machine-005": {"base_c": 68.0, "amplitude": 6.0,  "period_s": 240.0, "phase": 5.2, "unit": "F", "sigma": 1.0},
}

UNITS = ["C", "F", "K"]
"""Unidades válidas del esquema (cada máquina usa una fija, ver ``MACHINE_PROFILES``)."""
AMBIENT_C = 22.0
"""Temperatura ambiente (°C) hacia la que decae una máquina parada."""
REF_INTERVAL_S = 2.0
"""Intervalo de referencia (s): las probabilidades por ronda se escalan por ``dt / REF_INTERVAL_S``."""
AR_PHI = 0.85
"""Coeficiente φ del ruido AR(1) por ronda de referencia (inercia del sensor)."""
DRIFT_MAX_C = 3.0
"""Límite (±°C) de la deriva lenta de la línea base."""
DRIFT_STEP_C = 0.08
"""Desviación típica del paso aleatorio de la deriva por ronda de referencia."""
DRIFT_TAU_S = 600.0
"""Constante de tiempo (s) con la que la deriva tiende a volver a cero."""
STOP_MEAN_S = 1200.0
"""Tiempo medio (s) en producción entre paradas."""
STOP_DURATION_S = (60.0, 150.0)
"""Rango (s) de duración de una parada."""
TAU_COOL_S = 60.0
"""Constante de tiempo (s) del enfriamiento exponencial en ``parada``."""
TAU_WARM_S = 45.0
"""Constante de tiempo (s) del calentamiento exponencial en ``arranque``."""
DEFAULT_ANOMALY_RATE = 0.02
"""Probabilidad por máquina y ronda de referencia de iniciar un episodio de anomalía."""
EPISODE_KINDS = ("sobrecalentamiento", "sensor_congelado", "picos", "oscilacion")
"""Tipos de episodio de anomalía disponibles."""
CLAMP_C = (-45.0, 195.0)
"""Límites de seguridad (°C) de toda lectura válida (el rango admitido por Flink es -50..200)."""

GENESIS_HASH = "0" * 64   # hash inicial de la cadena (bloque génesis)
"""Valor de ``prev_hash`` del primer mensaje de cada dispositivo (64 ceros)."""
CHAIN_STATE_FILE = os.getenv("SIM_CHAIN_STATE") or os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".state", "sim_chain_state.json")
)
"""Ruta del JSON donde se persiste el último hash por dispositivo."""

EVENTS_FILE = os.getenv("SIM_EVENTS_OUT") or os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".state", "sim_events.jsonl")
)
"""Ruta por defecto del JSON Lines con la verdad terreno (episodios, estados y fallos)."""

_running = True
_events_path: str | None = None
"""Fichero de eventos activo (None: desactivado; ``configure`` lo establece)."""
_seed: int | None = None
_rng = random.Random()
"""Generador aleatorio propio del simulador (señal, fallos y episodios). Ver ``configure``."""
_anomaly_rate = DEFAULT_ANOMALY_RATE
_machine_states: dict[str, "MachineState"] = {}   # device_id → estado físico de la máquina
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
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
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


@dataclasses.dataclass
class Episode:
    """Episodio de anomalía en curso en una máquina.

    Attributes:
        kind: Uno de ``EPISODE_KINDS``.
        start_t: Instante de inicio (s de simulación).
        duration_s: Duración prevista en segundos.
        params: Parámetros propios del tipo (pico, valor congelado, etc.).
    """

    kind: str
    start_t: float
    duration_s: float
    params: dict = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class MachineState:
    """Estado físico de una máquina simulada (se conserva entre rondas).

    Attributes:
        machine_id: Identificador, p. ej. ``machine-001``.
        base_c: Temperatura base en °C.
        amplitude: Amplitud de la sinusoide en °C.
        period_s: Periodo de la sinusoide en segundos.
        phase: Fase inicial en radianes.
        unit: Unidad fija del sensor (C, F o K).
        sigma: Desviación típica del ruido en °C.
        phi: Coeficiente de autocorrelación del ruido por ronda de referencia.
        noise: Valor actual del ruido AR(1) en °C.
        drift: Deriva lenta actual de la base en °C.
        mode: ``produccion``, ``parada`` o ``arranque``.
        mode_until: Fin de la parada (s de simulación), solo en ``parada``.
        thermal_c: Temperatura "física" actual, usada para enfriar y calentar.
        last_temp_c: Última temperatura emitida (°C).
        last_t: Instante de la última ronda, o None si aún no hay ninguna.
        episode: Episodio de anomalía en curso, o None.
    """

    machine_id: str
    base_c: float
    amplitude: float
    period_s: float
    phase: float
    unit: str
    sigma: float
    phi: float = AR_PHI
    noise: float = 0.0
    drift: float = 0.0
    mode: str = "produccion"
    mode_until: float = 0.0
    thermal_c: float = 0.0
    last_temp_c: float = 0.0
    last_t: float | None = None
    episode: Episode | None = None

    @classmethod
    def from_profile(cls, machine_id: str) -> "MachineState":
        """Crea el estado inicial de una máquina a partir de ``MACHINE_PROFILES``.

        Args:
            machine_id: Clave de ``MACHINE_PROFILES``.

        Returns:
            Un ``MachineState`` en modo producción, sin ruido ni deriva.
        """
        p = MACHINE_PROFILES[machine_id]
        st = cls(machine_id, p["base_c"], p["amplitude"], p["period_s"],
                 p["phase"], p["unit"], p["sigma"])
        st.thermal_c = st.last_temp_c = st.curve(0.0)
        return st

    def curve(self, t: float) -> float:
        """Curva determinista (base + deriva + sinusoide) en °C en el instante ``t``."""
        return (self.base_c + self.drift
                + self.amplitude * math.sin(2 * math.pi * t / self.period_s + self.phase))


def _emit_event(device_id: str, event: str, kind: str) -> None:
    """Añade un evento de verdad terreno al JSON Lines (si está activado).

    No usa el generador aleatorio ni toca el payload MQTT. Los errores de
    escritura solo generan un warning.

    Args:
        device_id: Máquina afectada.
        event: ``episode_start``, ``episode_end``, ``state_change`` o ``fault``.
        kind: Tipo de episodio, de estado o de fallo.
    """
    if not _events_path:
        return
    rec = {"device_id": device_id, "event": event, "type": kind,
           "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "seed": _seed}
    try:
        os.makedirs(os.path.dirname(os.path.abspath(_events_path)), exist_ok=True)
        with open(_events_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError as e:
        log.warning("No se pudo escribir el evento: %s", e)


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _start_episode(state: MachineState, kind: str, t: float, rng: random.Random) -> None:
    """Inicia un episodio de anomalía de tipo ``kind`` y lo registra en el log."""
    if kind == "sobrecalentamiento":
        ep = Episode(kind, t, rng.uniform(60, 180), {"peak": rng.uniform(15, 30)})
    elif kind == "sensor_congelado":
        n = rng.randint(10, 30)
        ep = Episode(kind, t, n * REF_INTERVAL_S, {"remaining": n, "value": None})
    elif kind == "picos":
        ep = Episode(kind, t, rng.uniform(20, 60), {"first": True})
    elif kind == "oscilacion":
        ep = Episode(kind, t, rng.uniform(60, 150),
                     {"amp": rng.uniform(4, 8), "period": rng.uniform(8, 14)})
    else:
        raise ValueError(f"Episodio desconocido: {kind}")
    state.episode = ep
    _emit_event(state.machine_id, "episode_start", kind)
    log.info("EPISODIO inicio | %s | %s | duración prevista ~%.0fs",
             state.machine_id, kind, ep.duration_s)


def _end_episode(state: MachineState, t: float) -> None:
    """Termina el episodio en curso y lo registra en el log."""
    ep = state.episode
    log.info("EPISODIO fin    | %s | %s | duración real %.0fs",
             state.machine_id, ep.kind, t - ep.start_t)
    state.episode = None
    _emit_event(state.machine_id, "episode_end", ep.kind)


def force_episode(state: MachineState, kind: str, t: float, rng: random.Random) -> None:
    """Fuerza el inicio de un episodio (útil para tests y demostraciones).

    Args:
        state: Máquina afectada.
        kind: Uno de ``EPISODE_KINDS``.
        t: Instante actual de la simulación (s).
        rng: Generador aleatorio a usar.
    """
    if state.episode is not None:
        _end_episode(state, t)
    _start_episode(state, kind, t, rng)


def force_stop(state: MachineState, t: float, rng: random.Random) -> None:
    """Fuerza una parada de la máquina en el instante ``t`` (útil para tests)."""
    if state.episode is not None:
        _end_episode(state, t)
    state.mode = "parada"
    state.mode_until = t + rng.uniform(*STOP_DURATION_S)
    _emit_event(state.machine_id, "state_change", "parada")
    log.info("ESTADO %s | parada (hasta t=%.0fs)", state.machine_id, state.mode_until)


def _episode_value(state: MachineState, x: float, t: float, rng: random.Random) -> float:
    """Aplica el episodio en curso a la temperatura normal ``x``; lo termina si toca."""
    ep = state.episode
    u = (t - ep.start_t) / ep.duration_s
    if ep.kind == "sensor_congelado":
        if ep.params["value"] is None:
            ep.params["value"] = x
        ep.params["remaining"] -= 1
        value = ep.params["value"]
        if ep.params["remaining"] <= 0:
            _end_episode(state, t)
        return value
    if u >= 1.0:
        _end_episode(state, t)
        return x
    if ep.kind == "sobrecalentamiento":
        shape = u / 0.7 if u < 0.7 else (1.0 - u) / 0.3   # sube 70 %, baja 30 %
        return x + ep.params["peak"] * shape
    if ep.kind == "picos":
        if ep.params["first"] or rng.random() < 0.3:
            ep.params["first"] = False
            return x + rng.uniform(10, 20)
        return x
    # oscilacion
    return x + ep.params["amp"] * math.sin(2 * math.pi * (t - ep.start_t) / ep.params["period"])


def step(state: MachineState, t: float, rng: random.Random,
         anomaly_rate: float = DEFAULT_ANOMALY_RATE,
         stop_mean_s: float | None = STOP_MEAN_S) -> float:
    """Avanza la máquina hasta el instante ``t`` y devuelve su temperatura en °C.

    No usa ``time.sleep`` ni el reloj real: el tiempo es el argumento ``t``, así
    se puede simular horas en milisegundos. Las probabilidades por ronda se
    escalan con ``dt / REF_INTERVAL_S`` para no depender del intervalo.

    Args:
        state: Estado de la máquina (se modifica).
        t: Segundos de simulación transcurridos.
        rng: Generador aleatorio.
        anomaly_rate: Probabilidad de iniciar un episodio por ronda de referencia.
        stop_mean_s: Tiempo medio entre paradas, o None para desactivarlas.

    Returns:
        Temperatura en °C, siempre dentro de ``CLAMP_C``.
    """
    dt = REF_INTERVAL_S if state.last_t is None else max(0.0, t - state.last_t)
    state.last_t = t
    scale = dt / REF_INTERVAL_S

    # Deriva acotada (paseo aleatorio con retorno a 0) y ruido AR(1)
    state.drift = _clamp(state.drift * (1 - dt / DRIFT_TAU_S)
                         + rng.gauss(0, DRIFT_STEP_C * math.sqrt(scale)),
                         -DRIFT_MAX_C, DRIFT_MAX_C)
    phi = state.phi ** scale
    state.noise = phi * state.noise + math.sqrt(1 - phi * phi) * state.sigma * rng.gauss(0, 1)
    target = state.curve(t)

    if state.mode == "parada":
        state.thermal_c += (AMBIENT_C - state.thermal_c) * (1 - math.exp(-dt / TAU_COOL_S))
        x = state.thermal_c + 0.3 * state.noise
        if t >= state.mode_until:
            state.mode = "arranque"
            _emit_event(state.machine_id, "state_change", "arranque")
            log.info("ESTADO %s | arranque", state.machine_id)
    elif state.mode == "arranque":
        state.thermal_c += (target - state.thermal_c) * (1 - math.exp(-dt / TAU_WARM_S))
        x = state.thermal_c + 0.5 * state.noise
        if abs(target - state.thermal_c) < 2.0:
            state.mode = "produccion"
            _emit_event(state.machine_id, "state_change", "produccion")
            log.info("ESTADO %s | producción", state.machine_id)
    else:
        state.thermal_c = target
        x = target + state.noise
        if stop_mean_s and rng.random() < dt / stop_mean_s:
            force_stop(state, t, rng)
        elif state.episode is None and rng.random() < anomaly_rate * scale:
            _start_episode(state, rng.choice(EPISODE_KINDS), t, rng)
        if state.episode is not None:
            x = _episode_value(state, x, t, rng)

    x = _clamp(x, *CLAMP_C)
    state.last_temp_c = x
    return x


def configure(seed: int | None = None, anomaly_rate: float = DEFAULT_ANOMALY_RATE,
              events_out: str | None = None) -> None:
    """Reinicia el generador aleatorio y el estado de las máquinas.

    Args:
        seed: Semilla; con el mismo valor la secuencia de temperaturas es idéntica.
            None usa una semilla del sistema.
        anomaly_rate: Probabilidad de episodio por máquina y ronda de referencia.
        events_out: Ruta del JSON Lines de eventos (verdad terreno); None, "" o
            "-" lo desactivan.
    """
    global _rng, _anomaly_rate, _events_path, _seed
    _rng = random.Random(seed)
    _seed = seed
    _events_path = None if events_out in (None, "", "-") else events_out
    _anomaly_rate = anomaly_rate
    _machine_states.clear()


def get_state(machine_id: str) -> MachineState:
    """Devuelve (creándolo si hace falta) el ``MachineState`` de una máquina."""
    if machine_id not in _machine_states:
        _machine_states[machine_id] = MachineState.from_profile(machine_id)
    return _machine_states[machine_id]


def _make_payload(machine_id: str, temp_c: float) -> dict:
    """Construye y firma el mensaje (avanza la cadena) para una temperatura en °C."""
    unit = get_state(machine_id).unit
    payload = {
        "device_id":   machine_id,
        "temperature": round(celsius_to_unit(temp_c, unit), 2),
        "unit":        unit,
        "ts":          time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    return sign_message(payload, machine_id)


def generate_reading(machine_id: str, t: float) -> dict:
    """Genera una lectura válida y firmada (avanza la cadena de hashes).

    La temperatura sale de ``step`` (curva propia + ruido AR(1) + deriva +
    estados y episodios, ver el docstring del módulo) y se expresa en la unidad
    fija de la máquina. Usa el generador ``_rng`` (ver ``configure``).

    Args:
        machine_id: Clave de ``MACHINE_PROFILES`` (p. ej. "machine-001").
        t: Segundos de simulación transcurridos desde el inicio.

    Returns:
        Mensaje con ``device_id``, ``temperature``, ``unit``, ``ts``,
        ``prev_hash`` y ``hash``.
    """
    temp_c = step(get_state(machine_id), t, _rng, _anomaly_rate)
    return _make_payload(machine_id, temp_c)


def generate_fault(machine_id: str) -> str:
    """Genera un mensaje defectuoso. Puede incluir rotura de cadena.

    Tipos (al azar): ``bad_json``, ``missing_field``, ``extreme_temp``,
    ``bad_unit`` y ``broken_chain``.

    Args:
        machine_id: Dispositivo que "emite" el fallo.

    Returns:
        El mensaje ya serializado como texto (JSON, o JSON inválido en ``bad_json``).
    """
    fault_type = _rng.choice([
        "bad_json", "missing_field", "extreme_temp", "bad_unit", "broken_chain"
    ])
    _emit_event(machine_id, "fault", fault_type)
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
        payload = _make_payload(machine_id, get_state(machine_id).last_temp_c)   # avanza _chain_state...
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


def run(machines: list[str], interval: float, fault_rate: float, once: bool,
        seed: int | None = None, anomaly_rate: float = DEFAULT_ANOMALY_RATE,
        events_out: str | None = EVENTS_FILE):
    """Bucle principal: publica una lectura (o fallo) por máquina y ronda en MQTT.

    Restaura el estado de la cadena desde disco, publica con QoS 1 en
    ``MQTT_TOPIC`` y guarda el estado tras cada mensaje.

    Args:
        machines: IDs de dispositivo a simular.
        interval: Segundos de espera entre rondas.
        fault_rate: Probabilidad (0.0-1.0) de que un mensaje sea un fallo simulado.
        once: Si es True, hace una sola ronda y termina.
        seed: Semilla del generador aleatorio (None: aleatoria, se muestra en el log).
        anomaly_rate: Probabilidad de episodio de anomalía por máquina y ronda.
        events_out: JSON Lines de verdad terreno (modo añadir); "-" lo desactiva.
    """
    if seed is None:
        seed = random.SystemRandom().randrange(2**31)
    configure(seed, anomaly_rate, events_out)
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id="ilerna-sensor-simulator",
    )
    client.on_connect = on_connect
    client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
    client.loop_start()
    time.sleep(0.5)

    log.info("Simulando %d máquina(s) | intervalo=%.1fs | fault_rate=%.0f%% | anomaly_rate=%.3f "
             "| seed=%d | hash-chaining=ON | eventos=%s",
             len(machines), interval, fault_rate * 100, anomaly_rate, seed, _events_path or "off")

    # Continuar la cadena donde se quedó (útil si solo se reinicia el simulador)
    _chain_state.update(load_chain_state())
    if _chain_state:
        log.info("Cadena restaurada desde %s (%d dispositivos)",
                 CHAIN_STATE_FILE, len(_chain_state))

    start = time.time()
    while _running:
        t = time.time() - start
        for machine_id in machines:
            if _rng.random() < fault_rate:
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
    parser.add_argument("--seed", type=int, default=None,
                        help="Semilla aleatoria (o env SIM_SEED) para repetir la misma simulación")
    parser.add_argument("--anomaly-rate", type=float, default=DEFAULT_ANOMALY_RATE,
                        help="Probabilidad de episodio de anomalía por máquina y ronda (defecto 0.02)")
    parser.add_argument("--events-out", default=None,
                        help="JSON Lines de verdad terreno (env SIM_EVENTS_OUT; defecto .state/sim_events.jsonl; '-' desactiva)")
    args = parser.parse_args()
    if args.seed is None and os.getenv("SIM_SEED"):
        args.seed = int(os.environ["SIM_SEED"])

    if args.reset_chain:
        reset_chain_state()
        log.info("Estado de cadena borrado (%s)", CHAIN_STATE_FILE)

    n = max(1, min(args.machines, len(MACHINE_PROFILES)))
    run(list(MACHINE_PROFILES.keys())[:n], args.interval, args.fault_rate, args.once,
        args.seed, args.anomaly_rate, args.events_out or EVENTS_FILE)
