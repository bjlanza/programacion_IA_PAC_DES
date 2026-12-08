"""
test_hash_chain_e2e.py — Simulador → validación del bridge → verificador de cadena.

Comprueba que los fallos simulados que el bridge rechaza (missing_field,
bad_unit) NO rompen la cadena de hashes de los mensajes posteriores, y que el
estado de la cadena se puede guardar/restaurar al reiniciar el simulador.

Sin Docker: paho y confluent_kafka se sustituyen por stubs si no están instalados.
"""
import importlib
import importlib.util
import json
import os
import sys
import types

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.processing.hash_chain import GENESIS_HASH, verify_message  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _stub_si_falta(nombre, atributos=None):
    """Registra un módulo vacío en sys.modules si el real no se puede importar."""
    try:
        importlib.import_module(nombre)
    except ImportError:
        partes = nombre.split(".")
        for i in range(1, len(partes) + 1):
            n = ".".join(partes[:i])
            if n not in sys.modules:
                sys.modules[n] = types.ModuleType(n)
        for k, v in (atributos or {}).items():
            setattr(sys.modules[nombre], k, v)


_stub_si_falta("paho.mqtt.client", {"Client": object, "CallbackAPIVersion": object})
_stub_si_falta("confluent_kafka", {"Producer": object})


def _cargar(nombre, ruta):
    spec = importlib.util.spec_from_file_location(nombre, os.path.join(ROOT, ruta))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sim = _cargar("sensor_simulator_t", "src/01_ingestion/sensor_simulator.py")
bridge = _cargar("bridge_t", "src/01_ingestion/mqtt_to_redpanda_bridge.py")


def _bridge(raw: str):
    """Réplica de on_message del bridge: devuelve el dict enriquecido o None si lo descarta."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(payload, dict) or bridge.validate(payload):
        return None
    payload["unit"] = payload["unit"].upper()
    payload["_mqtt_topic"] = "sensors/telemetry"
    payload["_mqtt_qos"] = 1
    payload["_ingested_at"] = 123
    return payload


def _simular(n, fault_rate, machines):
    """Ejecuta n rondas y devuelve (verificados, dlq, total) con listas de (indice, msg)."""
    sim._chain_state.clear()
    estado_flink = {}
    verificados, dlq = [], []
    idx = 0
    for ronda in range(n):
        for m in machines:
            if sim._rng.random() < fault_rate:
                raw = sim.generate_fault(m)
            else:
                raw = json.dumps(sim.generate_reading(m, 2.0 * ronda))
            msg = _bridge(raw)
            if msg is None:
                continue
            ok, _ = verify_message(msg, estado_flink.get(m, GENESIS_HASH))
            if ok:
                estado_flink[m] = msg["hash"]   # como Flink: solo avanza si es válido
                verificados.append((idx, msg))
            else:
                dlq.append((idx, msg))
            idx += 1
    return verificados, dlq, idx


def test_cadena_sobrevive_a_fallos_rechazados_por_el_bridge():
    sim.configure(seed=42)
    machines = list(sim.MACHINE_PROFILES)[:5]
    verificados, dlq, total = _simular(400, 0.1, machines)   # ~2000 mensajes
    print(f"verificados={len(verificados)} dlq={len(dlq)} total={total}")
    assert total > 1500
    # La verificación sigue ocurriendo hasta el final
    assert verificados[-1][0] >= total - 10
    # Lo único que llega a la DLQ del verificador son las cadenas manipuladas
    assert all(m["prev_hash"].startswith("tampered_") for _, m in dlq)
    assert len(dlq) < 0.05 * total
    # extreme_temp pasa el verificador (hash válido) y avanza la cadena
    assert any(m["temperature"] == 99999.0 for _, m in verificados)


def test_fallos_rechazados_no_avanzan_la_cadena(monkeypatch):
    sim.configure(seed=3)
    sim._chain_state.clear()
    sim._chain_state["machine-001"] = "abc"
    for tipo in ("missing_field", "bad_unit"):
        monkeypatch.setattr(sim._rng, "choice", lambda _l, t=tipo: t)
        raw = sim.generate_fault("machine-001")
        assert _bridge(raw) is None
        assert sim._chain_state["machine-001"] == "abc"
    monkeypatch.setattr(sim._rng, "choice", lambda _l: "extreme_temp")
    sim.generate_fault("machine-001")
    assert sim._chain_state["machine-001"] != "abc"


def test_persistencia_de_la_cadena(tmp_path):
    ruta = str(tmp_path / "estado.json")
    sim.configure(seed=1)
    sim._chain_state.clear()
    estado_flink = {}
    for i in range(5):
        msg = _bridge(json.dumps(sim.generate_reading("machine-002", 2.0 * i)))
        assert verify_message(msg, estado_flink.get("machine-002", GENESIS_HASH))[0]
        estado_flink["machine-002"] = msg["hash"]
    sim.save_chain_state(ruta)

    # "Reinicio" del simulador: estado en memoria vacío, se recarga del fichero
    sim._chain_state.clear()
    sim._chain_state.update(sim.load_chain_state(ruta))
    msg = _bridge(json.dumps(sim.generate_reading("machine-002", 10.0)))
    assert verify_message(msg, estado_flink["machine-002"])[0]

    # Reset: sin fichero se vuelve a GENESIS
    sim.reset_chain_state(ruta)
    assert sim.load_chain_state(ruta) == {}


def test_carga_con_fichero_corrupto(tmp_path):
    ruta = tmp_path / "malo.json"
    ruta.write_text("{no es json", encoding="utf-8")
    assert sim.load_chain_state(str(ruta)) == {}
    assert sim.load_chain_state(str(tmp_path / "no_existe.json")) == {}
