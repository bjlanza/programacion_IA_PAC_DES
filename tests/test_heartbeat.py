"""Tests de la lógica pura del job de heartbeat (sin PyFlink ni Flink)."""

import importlib.util
import pathlib
import sys

_PATH = pathlib.Path(__file__).resolve().parent.parent / "jobs" / "flink_heartbeat_job.py"
_spec = importlib.util.spec_from_file_location("flink_heartbeat_job", _PATH)
hb = importlib.util.module_from_spec(_spec)
sys.modules["flink_heartbeat_job"] = hb
_spec.loader.exec_module(hb)

T = 60  # timeout en segundos


def test_primer_mensaje_registra_timer_sin_eventos():
    state, events, timer = hb.on_element(None, 1_000_000, T)
    assert events == []
    assert state == (1_000_000, 0, 1_000_000 + T * 1000)
    assert timer == state[2]


def test_no_offline_antes_del_timeout():
    state, _, _ = hb.on_element(None, 1_000_000, T)
    new_state, events = hb.on_timer(state, 1_000_000 + 59_000, T)
    assert events == []
    assert new_state[1] == 0


def test_offline_tras_el_timeout():
    state, _, timer = hb.on_element(None, 1_000_000, T)
    new_state, events = hb.on_timer(state, timer, T)
    assert len(events) == 1
    assert events[0]["event"] == "offline"
    assert events[0]["offline"] == 1
    assert events[0]["silent_s"] == T
    assert new_state == (1_000_000, 1, 0)


def test_online_al_reanudar_datos():
    state, _, timer = hb.on_element(None, 1_000_000, T)
    state, _ = hb.on_timer(state, timer, T)
    state, events, new_timer = hb.on_element(state, 1_000_000 + 90_000, T)
    assert [e["event"] for e in events] == ["online"]
    assert events[0]["offline"] == 0
    assert events[0]["silent_s"] == 90
    assert state[1] == 0
    assert new_timer == 1_000_000 + 90_000 + T * 1000


def test_sin_eventos_offline_duplicados():
    state, _, timer = hb.on_element(None, 1_000_000, T)
    state, first = hb.on_timer(state, timer, T)
    state, second = hb.on_timer(state, timer + 60_000, T)
    assert len(first) == 1
    assert second == []


def test_timer_se_reprograma_con_cada_mensaje():
    state, _, t1 = hb.on_element(None, 1_000_000, T)
    state, events, t2 = hb.on_element(state, 1_030_000, T)
    assert events == []
    assert t2 == t1 + 30_000
    # el timer antiguo (t1) ya no declara muda a la máquina: sigue habiendo actividad reciente
    state, ev = hb.on_timer(state, t1, T)
    assert ev == []
    assert state[1] == 0


def test_timer_con_estado_vacio_no_emite():
    assert hb.on_timer(None, 5_000, T)[1] == []


def test_device_key_robusta():
    assert hb._device_key('{"device_id": "m1", "temperature_c": 20}') == "m1"
    assert hb._device_key("no es json") == "unknown"
    assert hb._device_key("{roto") == "unknown"
    assert hb._device_key("[1]") == "unknown"
    assert hb._device_key(None) == "unknown"
    assert hb._device_key('{"x": 1}') == "unknown"


def test_line_protocol():
    line = hb.to_line_protocol("maq 1", 1, 61.5, 1700000000000)
    assert line == "machine_heartbeat,device_id=maq\\ 1 offline=1i,silent_s=61.500 1700000000000"
