"""Tests de la API FastAPI (src/api) sin Docker: InfluxDB y MQTT van simulados."""

import sys
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.api import anomaly_model, main  # noqa: E402
from src.api.anomaly_model import AnomalyDetector  # noqa: E402


def _datos(n_a=60, n_b=60, n_poca=12, seed=0):
    """Temperaturas sintéticas: A ~ 50 °C, B ~ 70 °C y C con pocas muestras."""
    rng = np.random.default_rng(seed)
    temps, devs = [], []
    for dev, media, n in (("machine-A", 50.0, n_a), ("machine-B", 70.0, n_b),
                          ("machine-C", 60.0, n_poca)):
        temps += list(rng.normal(media, 1.0, n))
        devs += [dev] * n
    return temps, devs


@pytest.fixture
def detector_entrenado(tmp_path, monkeypatch):
    """Detector entrenado con datos sintéticos, persistiendo en un tmp_path."""
    monkeypatch.setenv("ANOMALY_MODEL_PATH", str(tmp_path / "m.pkl"))
    det = AnomalyDetector(contamination=0.05)
    det.train(*_datos()[:1], device_ids=_datos()[1])
    return det


@pytest.fixture
def client(detector_entrenado, monkeypatch):
    """TestClient con el detector de prueba y sin InfluxDB real."""
    monkeypatch.setattr(main, "detector", detector_entrenado)
    return TestClient(main.app)


class _FalsoInflux:
    """Cliente InfluxDB simulado: query_api().query() devuelve tablas vacías."""

    def __init__(self):
        self.consultas = []

    def query_api(self):
        return self

    def query(self, q, org=None):
        self.consultas.append(q)
        return []

    def ping(self):
        return True

    def close(self):
        pass


def test_device_id_invalido_devuelve_422(client, monkeypatch):
    falso = _FalsoInflux()
    monkeypatch.setattr(main, "get_influx_client", lambda: falso)
    for ruta in ('/machines/a"b', '/machines/a"b/predict?temperature_c=50'):
        assert client.get(ruta).status_code == 422
    assert client.get("/machines/" + "x" * 65).status_code == 422
    assert falso.consultas == []          # nunca llegó a construir Flux


def test_device_id_valido_llega_a_flux(client, monkeypatch):
    falso = _FalsoInflux()
    monkeypatch.setattr(main, "get_influx_client", lambda: falso)
    assert client.get("/machines/machine-001").status_code == 404   # sin datos
    assert 'r.device_id == "machine-001"' in falso.consultas[0]


def test_predict_batch_un_resultado_por_lectura_y_detecta_outlier(client):
    lecturas = [{"device_id": "machine-A", "temperature_c": 50.0},
                {"device_id": "machine-A", "temperature_c": 120.0},
                {"device_id": "machine-B", "temperature_c": 70.0}]
    r = client.post("/model/predict_batch", json={"readings": lecturas})
    assert r.status_code == 200
    res = r.json()["results"]
    assert len(res) == 3
    assert [x["device_id"] for x in res] == ["machine-A", "machine-A", "machine-B"]
    assert set(res[0]) == {"device_id", "temperature_c", "is_anomaly", "score"}
    assert res[1]["is_anomaly"] is True
    assert res[0]["is_anomaly"] is False and res[2]["is_anomaly"] is False


def test_predict_batch_validaciones(client, monkeypatch):
    assert client.post("/model/predict_batch", json={"readings": []}).status_code == 422
    demasiadas = [{"device_id": "m", "temperature_c": 1.0}] * (main.MAX_BATCH + 1)
    assert client.post("/model/predict_batch", json={"readings": demasiadas}).status_code == 422
    mala = [{"device_id": 'a"b', "temperature_c": 1.0}]
    assert client.post("/model/predict_batch", json={"readings": mala}).status_code == 422
    monkeypatch.setattr(main, "detector", AnomalyDetector())
    ok = [{"device_id": "m", "temperature_c": 1.0}]
    assert client.post("/model/predict_batch", json={"readings": ok}).status_code == 503


def test_modelo_por_maquina_y_fallback(detector_entrenado):
    det = detector_entrenado
    assert det.devices_with_model == ["machine-A", "machine-B"]   # C tiene < 30 muestras
    # 70 °C es normal para B pero atípico para A (modelo propio de A)
    assert det.predict(70.0, "machine-A")["is_anomaly"] is True
    assert det.predict(70.0, "machine-B")["is_anomaly"] is False
    assert det.predict(70.0, "machine-A")["model_used"] == "machine-A"
    assert det.predict(60.0, "machine-C")["model_used"] == "global"
    assert det.predict(60.0, "desconocida")["model_used"] == "global"
    assert det.predict(60.0)["model_used"] == "global"


def test_model_status_lista_modelos_propios(client):
    st = client.get("/model/status").json()
    assert st["trained"] is True
    assert set(st["device_models"]) == {"machine-A", "machine-B"}
    assert st["fallback"] == "global"


def test_persistencia_ida_y_vuelta(tmp_path, monkeypatch, detector_entrenado):
    ruta = tmp_path / "sub" / "modelo.pkl"
    monkeypatch.setenv("ANOMALY_MODEL_PATH", str(ruta))
    assert anomaly_model.get_model_path() == ruta
    assert detector_entrenado.save() is True and ruta.exists()

    nuevo = AnomalyDetector()
    assert nuevo.load_from_disk() is True
    assert nuevo.is_trained and nuevo.devices_with_model == ["machine-A", "machine-B"]
    assert nuevo.predict(120.0, "machine-A")["is_anomaly"] is True


def test_carga_incompatible_o_corrupta_no_rompe(tmp_path, monkeypatch):
    ruta = tmp_path / "roto.pkl"
    ruta.write_bytes(b"no es un pickle")
    monkeypatch.setenv("ANOMALY_MODEL_PATH", str(ruta))
    det = AnomalyDetector()
    assert det.load_from_disk() is False and not det.is_trained
    assert AnomalyDetector().load_from_disk(tmp_path / "no_existe.pkl") is False


class _FalsoMqtt:
    """Sustituto de paho.mqtt.client.Client que confirma (o no) la publicación."""
    confirma = True
    rc = 0

    def __init__(self, *a, **k):
        pass

    def connect(self, *a, **k):
        pass

    def loop_start(self):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def publish(self, topic, payload, qos=0):
        outer = type(self)

        class Info:
            rc = outer.rc

            def wait_for_publish(self, timeout=None):
                pass

            def is_published(self):
                return outer.confirma
        return Info()


def test_publish_confirmado_y_sin_confirmar(client, monkeypatch):
    monkeypatch.setattr(main.mqtt, "Client", _FalsoMqtt)
    cuerpo = {"device_id": "machine-001", "temperature": 21.5}
    r = client.post("/machines/publish", json=cuerpo)
    assert r.status_code == 202 and "sensors_invalid" in r.json()["note"]

    monkeypatch.setattr(_FalsoMqtt, "confirma", False)
    assert client.post("/machines/publish", json=cuerpo).status_code == 502


def test_publish_sin_broker_devuelve_503(client, monkeypatch):
    class Caido(_FalsoMqtt):
        def connect(self, *a, **k):
            raise ConnectionRefusedError("sin broker")
    monkeypatch.setattr(main.mqtt, "Client", Caido)
    r = client.post("/machines/publish", json={"device_id": "m1", "temperature": 1.0})
    assert r.status_code == 503


def test_cliente_influx_compartido_y_cierre(monkeypatch):
    creados = []

    class Cliente:
        def __init__(self, **k):
            creados.append(self)
            self.cerrado = False

        def close(self):
            self.cerrado = True

    monkeypatch.setattr(main, "InfluxDBClient", Cliente)
    monkeypatch.setattr(main, "_influx_client", None)
    assert main.get_influx_client() is main.get_influx_client()
    assert len(creados) == 1
    with TestClient(main.app):
        pass                                   # el lifespan cierra al apagar
    assert creados[0].cerrado is True


def _payload(*estados):
    return {"status": "firing", "alerts": [
        {"status": e, "labels": {"alertname": "Máquina sobrecalentada",
                                 "device_id": f"machine-{i}"},
         "annotations": {"summary": "x"}, "startsAt": "2026-01-01T00:00:00Z",
         "valueString": "[ var='B' value=85 ]"}
        for i, e in enumerate(estados)]}


@pytest.fixture
def sin_alertas(monkeypatch):
    monkeypatch.delenv("ALERT_WEBHOOK_TOKEN", raising=False)
    main._alertas_recibidas.clear()
    yield
    main._alertas_recibidas.clear()


def test_webhook_grafana_guarda_alertas(client, sin_alertas):
    r = client.post("/alerts/grafana", json=_payload("firing", "resolved"))
    assert r.status_code == 200
    assert r.json() == {"received": 2}
    assert len(main._alertas_recibidas) == 2


def test_alertas_recibidas_filtro_orden_y_limite(client, sin_alertas):
    client.post("/alerts/grafana", json=_payload("firing", "resolved", "firing"))
    todas = client.get("/alerts/notifications").json()
    assert todas["count"] == 3
    assert [a["labels"]["device_id"] for a in todas["alerts"]] == [
        "machine-2", "machine-1", "machine-0"]          # más reciente primero
    firing = client.get("/alerts/notifications?status=firing").json()
    assert {a["status"] for a in firing["alerts"]} == {"firing"}
    assert firing["count"] == 2
    assert client.get("/alerts/notifications?limit=1").json()["count"] == 1
    assert client.get("/alerts/notifications?status=otro").status_code == 422


def test_alertas_recibidas_se_limitan_a_200(client, sin_alertas):
    client.post("/alerts/grafana", json=_payload(*["firing"] * 150))
    client.post("/alerts/grafana", json=_payload(*["firing"] * 150))
    assert len(main._alertas_recibidas) == main.MAX_ALERTAS_RECIBIDAS


def test_webhook_grafana_exige_token_si_esta_definido(client, sin_alertas, monkeypatch):
    monkeypatch.setenv("ALERT_WEBHOOK_TOKEN", "secreto")
    p = _payload("firing")
    assert client.post("/alerts/grafana", json=p).status_code == 401
    mal = {"Authorization": "Bearer otro"}
    assert client.post("/alerts/grafana", json=p, headers=mal).status_code == 401
    ok = {"Authorization": "Bearer secreto"}
    assert client.post("/alerts/grafana", json=p, headers=ok).status_code == 200
    assert len(main._alertas_recibidas) == 1


def test_webhook_grafana_cuerpo_malformado_422(client, sin_alertas):
    assert client.post("/alerts/grafana", json={"status": "firing"}).status_code == 422
    assert client.post("/alerts/grafana", json={"alerts": "x"}).status_code == 422
    assert client.post("/alerts/grafana", json={"alerts": [{"labels": {}}]}).status_code == 422
