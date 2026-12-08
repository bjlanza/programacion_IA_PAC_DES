"""
test_simulator_realism.py — Realismo de la señal del simulador (sin MQTT, tiempo simulado).

El núcleo (``step`` / ``generate_reading``) no usa ``time.sleep``: el tiempo es un
argumento, así que se simulan horas en milisegundos.
"""
import importlib
import importlib.util
import itertools
import json
import logging
import math
import os
import random
import statistics
import sys
import types

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from src.processing.hash_chain import GENESIS_HASH, verify_message  # noqa: E402


def _stub_si_falta(nombre, atributos=None):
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
spec = importlib.util.spec_from_file_location(
    "sensor_simulator_r", os.path.join(ROOT, "src/01_ingestion/sensor_simulator.py"))
sim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sim)

MACHINES = list(sim.MACHINE_PROFILES)


def _unit_to_c(v, unit):
    return {"F": (v - 32) * 5 / 9, "K": v - 273.15}.get(unit, v)


def _serie(machine, n, seed=1, anomaly_rate=sim.DEFAULT_ANOMALY_RATE, stop_mean_s=sim.STOP_MEAN_S,
           dt=2.0):
    """Serie de temperaturas en °C con tiempo simulado."""
    rng = random.Random(seed)
    st = sim.MachineState.from_profile(machine)
    return [sim.step(st, i * dt, rng, anomaly_rate, stop_mean_s) for i in range(n)], st


def _autocorr1(x):
    m = statistics.fmean(x)
    num = sum((a - m) * (b - m) for a, b in zip(x, x[1:]))
    return num / sum((a - m) ** 2 for a in x)


def _corr(a, b):
    return statistics.correlation(a, b)


def _payload_temps(seed, n=60):
    sim.configure(seed=seed)
    sim._chain_state.clear()
    return [sim.generate_reading(m, 2.0 * i)["temperature"] for i in range(n) for m in MACHINES]


def test_misma_semilla_misma_secuencia():
    a, b, c = _payload_temps(7), _payload_temps(7), _payload_temps(8)
    assert a == b
    assert a != c


def test_unidad_fija_por_maquina():
    sim.configure(seed=2)
    sim._chain_state.clear()
    unidades = {m: set() for m in MACHINES}
    for i in range(300):
        for m in MACHINES:
            unidades[m].add(sim.generate_reading(m, 2.0 * i)["unit"])
    assert all(len(u) == 1 for u in unidades.values())
    assert {next(iter(u)) for u in unidades.values()} == {"C", "F", "K"}


def test_ruido_con_inercia():
    for m in MACHINES:
        serie, st = _serie(m, 3000, anomaly_rate=0.0, stop_mean_s=None)
        # residuo respecto a la curva determinista (sin deriva: la deriva es lenta y se incluye)
        rng_st = sim.MachineState.from_profile(m)
        residuo = [x - (rng_st.base_c + rng_st.amplitude * math.sin(
            2 * math.pi * i * 2.0 / rng_st.period_s + rng_st.phase))
            for i, x in enumerate(serie)]
        assert _autocorr1(residuo) > 0.5, m


def test_maquinas_no_sincronizadas():
    series = {m: _serie(m, 1800, anomaly_rate=0.0, stop_mean_s=None)[0] for m in MACHINES}
    for i, a in enumerate(MACHINES):
        for b in MACHINES[i + 1:]:
            assert abs(_corr(series[a], series[b])) < 0.7, (a, b)


def test_run_larga_alertas_y_rango():
    n = 1800   # 1 h a 2 s
    frac = {}
    for m in MACHINES:
        serie, _ = _serie(m, n, seed=11)
        assert all(-50 <= x <= 200 for x in serie)
        frac[m] = sum(x > 80 for x in serie) / n
    assert 0.10 <= frac["machine-004"] <= 0.60, frac
    for m in MACHINES:
        if m != "machine-004":
            assert frac[m] < 0.10, frac


def test_valores_publicados_en_rango_tras_conversion():
    sim.configure(seed=5, anomaly_rate=0.2)   # muchos episodios
    sim._chain_state.clear()
    for i in range(1500):
        for m in MACHINES:
            msg = sim.generate_reading(m, 2.0 * i)
            assert -50 <= _unit_to_c(msg["temperature"], msg["unit"]) <= 200


def _forzado(kind=None, parar=False, n=200, seed=3, machine="machine-001"):
    rng = random.Random(seed)
    st = sim.MachineState.from_profile(machine)
    for i in range(10):   # calentamiento previo
        sim.step(st, 2.0 * i, rng, 0.0, None)
    base = [st.last_temp_c]
    if kind:
        sim.force_episode(st, kind, 20.0, rng)
    if parar:
        sim.force_stop(st, 20.0, rng)
    serie = [sim.step(st, 20.0 + 2.0 * i, rng, 0.0, None) for i in range(n)]
    return base[0], serie, st


def test_episodio_sensor_congelado():
    _, serie, st = _forzado("sensor_congelado")
    # primer tramo: valores idénticos (>= 9 repeticiones) y luego vuelve a variar
    rep = max(sum(1 for _ in g) for _, g in itertools.groupby(serie))
    assert rep >= 10
    assert st.episode is None
    assert len(set(serie)) > 100


def test_episodio_sobrecalentamiento():
    base, serie, st = _forzado("sobrecalentamiento")
    pico = max(serie)
    assert pico - max(serie[-50:]) > 8 or pico > base + 12
    i = serie.index(pico)
    assert 5 < i < 100          # sube durante un tiempo y luego baja
    assert serie[i + 30] < pico - 5
    assert pico < 200 and st.episode is None


def test_episodio_picos():
    _, serie, _ = _forzado("picos", n=40)
    saltos = [abs(b - a) for a, b in zip(serie, serie[1:])]
    assert max(saltos) > 7


def test_episodio_oscilacion():
    _, normal, _ = _forzado(None, n=40)
    _, osc, _ = _forzado("oscilacion", n=40)
    var = lambda s: statistics.fmean(abs(b - a) for a, b in zip(s, s[1:]))   # noqa: E731
    assert var(osc) > 1.5 * var(normal)


def test_parada_decae_hacia_ambiente_y_rearranca():
    _, serie, st = _forzado(parar=True, n=300)
    assert min(serie) < sim.AMBIENT_C + 8
    assert min(serie) > sim.AMBIENT_C - 5
    assert serie[-1] > 45            # vuelve a calentar hasta su curva
    assert st.mode == "produccion"


def test_episodios_se_registran_en_el_log(caplog):
    with caplog.at_level(logging.INFO, logger="sensor-simulator"):
        _forzado("picos", n=60)
    assert any("EPISODIO inicio" in r.message and "picos" in r.message for r in caplog.records)
    assert any("EPISODIO fin" in r.message for r in caplog.records)


def test_cadena_de_hashes_sigue_verificando():
    sim.configure(seed=9, anomaly_rate=0.1)
    sim._chain_state.clear()
    prev = {}
    for i in range(200):
        for m in MACHINES:
            msg = json.loads(json.dumps(sim.generate_reading(m, 2.0 * i)))
            assert set(msg) == {"device_id", "temperature", "unit", "ts", "prev_hash", "hash"}
            ok, _ = verify_message(msg, prev.get(m, GENESIS_HASH))
            assert ok
            prev[m] = msg["hash"]


def test_events_out_no_cambia_lecturas_y_registra_eventos(tmp_path):
    ruta = tmp_path / "ev.jsonl"

    def correr(events_out):
        sim.configure(seed=11, anomaly_rate=0.2, events_out=events_out)
        sim._chain_state.clear()
        temps = []
        for i in range(300):
            temps.append(sim.generate_reading("machine-001", 2.0 * i))
        return [(r["temperature"], r["hash"]) for r in temps]

    try:
        sin = correr(None)
        con = correr(str(ruta))
    finally:
        sim.configure(seed=None)   # desactiva los eventos
    assert sin == con
    eventos = [json.loads(linea) for linea in ruta.read_text(encoding="utf-8").splitlines()]
    assert eventos
    for e in eventos:
        assert set(e) == {"device_id", "event", "type", "ts", "seed"}
        assert e["device_id"] == "machine-001" and e["seed"] == 11
        assert e["event"] in ("episode_start", "episode_end", "state_change", "fault")
    inicios = [e for e in eventos if e["event"] == "episode_start"]
    assert inicios and all(e["type"] in sim.EPISODE_KINDS for e in inicios)
    # cada fin va precedido de un inicio del mismo tipo
    abierto = None
    for e in eventos:
        if e["event"] == "episode_start":
            abierto = e["type"]
        elif e["event"] == "episode_end":
            assert abierto == e["type"]
            abierto = None
