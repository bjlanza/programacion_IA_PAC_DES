"""
test_ingestion.py — Pruebas sin Docker de la robustez de ingesta y cold path.

Cubre: validate() del bridge (NaN/inf), reintento ante BufferError, política de
backoff/buffer del writer y ``_device_key`` del verificador Flink. Las
dependencias pesadas (paho, confluent_kafka, boto3, pyflink) se sustituyen por
stubs si no están instaladas.
"""
import importlib
import importlib.util
import json
import os
import sys
import types
from unittest.mock import MagicMock

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _stub_si_falta(nombre, atributos=None):
    """Registra un módulo falso en sys.modules si el real no se puede importar."""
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


def _cargar(nombre, ruta):
    spec = importlib.util.spec_from_file_location(nombre, os.path.join(ROOT, ruta))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_stub_si_falta("paho.mqtt.client", {"Client": object, "CallbackAPIVersion": object})
_stub_si_falta("confluent_kafka", {"Producer": object, "Consumer": object,
                                   "KafkaError": MagicMock(), "KafkaException": Exception})
_stub_si_falta("boto3", {"client": MagicMock()})
_stub_si_falta("botocore.config", {"Config": MagicMock()})
_stub_si_falta("botocore.exceptions", {"ClientError": Exception})
for _n in ("pyflink.common", "pyflink.common.serialization", "pyflink.datastream",
           "pyflink.datastream.connectors.kafka", "pyflink.datastream.functions",
           "pyflink.datastream.state"):
    try:
        importlib.import_module(_n)
    except ImportError:
        m = types.ModuleType(_n)
        m.__getattr__ = lambda name: MagicMock() if not name.startswith("__") else (_ for _ in ()).throw(AttributeError(name))
        sys.modules[_n] = m
sys.modules.setdefault("pyflink.datastream.functions", sys.modules["pyflink.datastream.functions"])
if not isinstance(getattr(sys.modules["pyflink.datastream.functions"], "KeyedProcessFunction", None), type):
    sys.modules["pyflink.datastream.functions"].KeyedProcessFunction = object

bridge = _cargar("bridge_ing_t", "src/01_ingestion/mqtt_to_redpanda_bridge.py")
writer = _cargar("writer_ing_t", "src/03_storage/kafka_to_rustfs.py")
verifier = _cargar("verifier_ing_t", "jobs/flink_hash_verifier_job.py")


def _msg(**kw):
    base = {"device_id": "machine-001", "temperature": 70.0, "unit": "C", "ts": "2026-01-01T00:00:00Z"}
    base.update(kw)
    return base


# ── _device_key ──────────────────────────────────────────────

def test_device_key_valido():
    assert verifier._device_key(json.dumps(_msg())) == "machine-001"


def test_device_key_json_invalido_no_lanza():
    assert verifier._device_key('{"device_id": "m1", roto') == "unknown"


def test_device_key_no_objeto_o_tipo_raro():
    assert verifier._device_key("no empieza por llave") == "unknown"
    assert verifier._device_key("") == "unknown"
    assert verifier._device_key(None) == "unknown"
    assert verifier._device_key("{}") == "unknown"


# ── validate() del bridge ────────────────────────────────────

@pytest.mark.parametrize("valor", [float("nan"), float("inf"), float("-inf"), "nan", "inf"])
def test_validate_rechaza_no_finitos(valor):
    motivo = bridge.validate(_msg(temperature=valor))
    assert motivo and "finita" in motivo


def test_validate_acepta_valido():
    assert bridge.validate(_msg()) is None


# ── Reintento del bridge ─────────────────────────────────────

class _FakeProducer:
    def __init__(self, fallos):
        self.fallos = fallos
        self.produced = []
        self.polls = []

    def produce(self, **kw):
        if self.fallos > 0:
            self.fallos -= 1
            raise BufferError("cola llena")
        self.produced.append(kw)

    def poll(self, t):
        self.polls.append(t)


def test_produce_reintenta_tras_buffer_error():
    p = _FakeProducer(fallos=1)
    assert bridge.produce_with_retry(p, "t", b"k", b"v", sleep=lambda s: None) is True
    assert len(p.produced) == 1 and p.polls  # reintentó y cedió tiempo al productor


def test_produce_agota_reintentos():
    p = _FakeProducer(fallos=99)
    assert bridge.produce_with_retry(p, "t", b"k", b"v", retries=2, sleep=lambda s: None) is False
    assert p.produced == []


# ── Política del writer ──────────────────────────────────────

def test_backoff_exponencial_con_tope():
    assert writer.backoff_delay(0) == 0
    assert writer.backoff_delay(1) == 2
    assert writer.backoff_delay(2) == 4
    assert writer.backoff_delay(3) == 8
    assert writer.backoff_delay(50) == 60


def test_buffer_is_full():
    assert not writer.buffer_is_full(49_999, 50_000)
    assert writer.buffer_is_full(50_000, 50_000)
    assert not writer.buffer_is_full(10**9, 0)  # 0 = sin límite
