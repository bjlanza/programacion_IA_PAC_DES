"""
main.py - FastAPI REST API para el dashboard de sensores (ILERNA Smart-Industry)

Endpoints:
  GET  /health                      → Estado de la API
  GET  /machines/status             → Estado actual de todas las máquinas (Hito 4)
  GET  /machines/{device_id}        → Historial de una máquina
  GET  /machines/{device_id}/predict→ Predicción de anomalía con IsolationForest (IA Cloud)
  GET  /alerts                      → Alertas recientes (avg > 80°C, detección Flink)
  GET  /stats                       → Estadísticas agregadas
  POST /machines/publish            → Publica lectura manual vía MQTT
  POST /model/train                 → Entrena los modelos ML (uno por máquina + global)
  POST /model/predict_batch         → Predicción de anomalías para un lote de lecturas
  GET  /model/status                → Estado del modelo ML (y máquinas con modelo propio)
  GET  /metrics                     → Métricas en formato Prometheus (scrape de Prometheus)

Posición en el pipeline:
  Capa de servicio (serving layer). Lee de InfluxDB ('machine_stats', escrita por
  el job Flink de analítica) y expone los datos por REST; además publica lecturas
  manuales en MQTT ('sensors/telemetry') y sirve el modelo de IA (IsolationForest).

Uso:
  alias ``api`` (devcontainer) o
  uvicorn src.api.main:app --host 0.0.0.0 --port 8000 --reload
  Puerto 8000; documentación interactiva en /docs (Swagger) y /redoc.

Variables de entorno:
  INFLUX_URL (http://influxdb:8086), INFLUX_TOKEN, INFLUX_ORG (ilerna),
  INFLUX_BUCKET (sensores), MQTT_HOST (mosquitto), MQTT_PORT (1883),
  MQTT_TOPIC (sensors/telemetry), ALERT_THRESHOLD (80.0),
  ALERT_WEBHOOK_TOKEN (opcional; si existe, POST /alerts/grafana exige
  ``Authorization: Bearer <token>``),
  ANOMALY_MODEL_PATH (<repo>/.state/isolation_forest.pkl, ver anomaly_model.py).
"""

import hmac
import json
import logging
import os
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

import paho.mqtt.client as mqtt
from fastapi import FastAPI, Header, HTTPException, Path, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from influxdb_client import InfluxDBClient
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel, Field

from .anomaly_model import detector

# ── Configuración ─────────────────────────────────────────────
INFLUX_URL    = os.getenv("INFLUX_URL",    "http://influxdb:8086")
INFLUX_TOKEN  = os.getenv("INFLUX_TOKEN",  "supersecrettoken")
INFLUX_ORG    = os.getenv("INFLUX_ORG",    "ilerna")
INFLUX_BUCKET = os.getenv("INFLUX_BUCKET", "sensores")

MQTT_HOST  = os.getenv("MQTT_HOST",  "mosquitto")
MQTT_PORT  = int(os.getenv("MQTT_PORT", "1883"))
MQTT_TOPIC = os.getenv("MQTT_TOPIC", "sensors/telemetry")

ALERT_THRESHOLD = float(os.getenv("ALERT_THRESHOLD", "80.0"))
"""Umbral (°C) de avg_temp_c a partir del cual una ventana se considera alerta."""

log = logging.getLogger("api")

DEVICE_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
"""Formato válido de ``device_id``: evita inyectar comillas en las consultas Flux."""

MAX_BATCH = 1000
"""Máximo de lecturas por petición en ``POST /model/predict_batch``."""

MQTT_PUBLISH_TIMEOUT = 3.0
"""Segundos máximos esperando el PUBACK del broker en ``POST /machines/publish``."""

_influx_client: Optional[InfluxDBClient] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Ciclo de vida de la API: el cliente InfluxDB compartido se cierra al apagar.

    El cliente se crea de forma perezosa en ``get_influx_client()``, así que la API
    arranca aunque InfluxDB no esté disponible todavía.
    """
    yield
    close_influx_client()


# ── App ───────────────────────────────────────────────────────
app = FastAPI(
    lifespan=lifespan,
    title="ILERNA Smart-Industry — Sensor API",
    description=(
        "API REST para monitorización de temperatura de máquinas industriales. "
        "Datos normalizados a Celsius por Apache Flink."
    ),
    version="2.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Métricas Prometheus ───────────────────────────────────────
# Se usa la ruta de la plantilla (/machines/{device_id}) y no la URL real para
# no crear una serie temporal nueva por cada dispositivo (cardinalidad acotada).
HTTP_REQUESTS = Counter(
    "api_http_requests_total", "Peticiones HTTP atendidas por la API",
    ["method", "path", "status"],
)
HTTP_LATENCY = Histogram(
    "api_http_request_duration_seconds", "Latencia de las peticiones HTTP",
    ["method", "path"],
)
MQTT_PUBLISHED = Counter(
    "api_mqtt_published_total", "Lecturas publicadas en MQTT desde POST /machines/publish",
)
GRAFANA_ALERTS = Counter(
    "api_grafana_alerts_received_total", "Alertas recibidas de Grafana en POST /alerts/grafana",
    ["status"],
)


@app.middleware("http")
async def medir_peticiones(request: Request, call_next):
    """Middleware que cuenta peticiones y mide su latencia para Prometheus (excluye /metrics).

    Args:
        request: Petición HTTP entrante.
        call_next: Siguiente manejador de la cadena de middleware.

    Returns:
        La respuesta generada por el endpoint.
    """
    inicio = time.perf_counter()
    response = await call_next(request)
    ruta = request.scope.get("route")
    path = getattr(ruta, "path", "desconocida")
    if path != "/metrics":
        HTTP_REQUESTS.labels(request.method, path, str(response.status_code)).inc()
        HTTP_LATENCY.labels(request.method, path).observe(time.perf_counter() - inicio)
    return response


@app.get("/metrics", include_in_schema=False)
def metrics():
    """Métricas en formato de texto Prometheus (las recoge el servicio `prometheus`).

    Returns:
        Respuesta de texto plano con ``CONTENT_TYPE_LATEST``.
    """
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


from fastapi.responses import HTMLResponse

@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def root():
    """Página de bienvenida HTML con enlaces a /docs, /redoc y los endpoints principales.

    Returns:
        HTML estático.
    """
    return """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>ILERNA Smart-Industry API</title>
<style>body{font-family:monospace;max-width:600px;margin:60px auto;padding:0 20px}
a{color:#0066cc}code{background:#f4f4f4;padding:2px 6px;border-radius:3px}</style>
</head><body>
<h2>ILERNA Smart-Industry — Sensor API</h2>
<p>Pipeline de monitorización de temperatura industrial en tiempo real.</p>
<ul>
  <li><a href="/docs">📖 Documentación interactiva (Swagger UI)</a></li>
  <li><a href="/redoc">📄 Documentación alternativa (ReDoc)</a></li>
  <li><a href="/health">❤️ Health check</a></li>
  <li><a href="/machines/status">🏭 Estado de máquinas</a></li>
  <li><a href="/alerts">⚠️ Alertas activas</a></li>
</ul>
<p><code>uvicorn src.api.main:app --host 0.0.0.0 --port 8000 --reload</code></p>
</body></html>"""

# ── Modelos ───────────────────────────────────────────────────

class MachineReading(BaseModel):
    """Lectura de temperatura de una máquina para publicar vía MQTT."""
    device_id:   str
    temperature: float
    unit:        str = "C"   # "C", "F" o "K"


# ── InfluxDB helper ───────────────────────────────────────────

def get_influx_client() -> InfluxDBClient:
    """Devuelve el cliente InfluxDB compartido (``INFLUX_URL``/``INFLUX_TOKEN``/``INFLUX_ORG``).

    Se crea en la primera llamada y se reutiliza en todas las peticiones; crear el
    objeto no abre ninguna conexión, por lo que no falla si InfluxDB está caído.
    Lo cierra el ``lifespan`` al apagar la API: los endpoints no deben cerrarlo.

    Returns:
        Cliente compartido.
    """
    global _influx_client
    if _influx_client is None:
        _influx_client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)
    return _influx_client


def close_influx_client() -> None:
    """Cierra y olvida el cliente InfluxDB compartido (si existe)."""
    global _influx_client
    if _influx_client is not None:
        try:
            _influx_client.close()
        except Exception as e:
            log.warning("Error cerrando el cliente InfluxDB: %s", e)
        _influx_client = None


# ── Endpoints ─────────────────────────────────────────────────

@app.get("/health", tags=["Sistema"])
def health():
    """Estado de la API y conectividad con InfluxDB.

    Returns:
        ``{"status", "influxdb" ("ok"/"error"), "ts"}``. Siempre responde 200.
    """
    try:
        influx_ok = bool(get_influx_client().ping())
    except Exception:
        influx_ok = False

    return {
        "status":   "ok",
        "influxdb": "ok" if influx_ok else "error",
        "ts":       datetime.now(timezone.utc).isoformat(),
    }


@app.get("/machines/status", tags=["Máquinas"])
def machines_status(
    range_minutes: int = Query(5, ge=1, le=60, description="Ventana para última lectura")
):
    """Estado actual de todas las máquinas.

    Devuelve la última temperatura normalizada (°C) por dispositivo,
    indicando si está en alerta (avg_temp_c > umbral).

    Args:
        range_minutes: Ventana (1-60 min) en la que se busca la última lectura.

    Returns:
        ``{"threshold_c", "range_minutes", "count", "machines": [...]}`` con
        ``device_id``, ``avg_temp_c``, ``alert`` y ``ts`` por máquina.

    Raises:
        HTTPException: 500 si falla la consulta a InfluxDB.
    """
    client = get_influx_client()
    query_api = client.query_api()

    # Obtener última lectura de cada dispositivo desde machine_stats (escritas por Flink)
    query = f"""
    from(bucket: "{INFLUX_BUCKET}")
      |> range(start: -{range_minutes}m)
      |> filter(fn: (r) => r._measurement == "machine_stats")
      |> filter(fn: (r) => r._field == "avg_temp_c" or r._field == "alert")
      |> group(columns: ["device_id", "_field"])
      |> last()
      |> pivot(rowKey: ["device_id"], columnKey: ["_field"], valueColumn: "_value")
    """
    try:
        tables = query_api.query(query, org=INFLUX_ORG)
        machines = []
        for table in tables:
            for r in table.records:
                avg = r.values.get("avg_temp_c")
                alert_flag = r.values.get("alert", 0)
                ts_val = r.values.get("_time") or r.values.get("_start")
                machines.append({
                    "device_id":   r.values.get("device_id"),
                    "avg_temp_c":  round(avg, 2) if avg is not None else None,
                    "alert":       bool(alert_flag),
                    "ts":          ts_val.isoformat() if ts_val else None,
                })

        return {
            "threshold_c":  ALERT_THRESHOLD,
            "range_minutes": range_minutes,
            "count":        len(machines),
            "machines":     sorted(machines, key=lambda x: x["device_id"] or ""),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/machines/{device_id}", tags=["Máquinas"])
def get_machine_history(
    device_id: str = Path(..., pattern=DEVICE_ID_PATTERN, description="Identificador del dispositivo"),
    range_minutes: int = Query(30, ge=1, le=1440),
    limit: int = Query(200, ge=1, le=2000),
):
    """Historial de temperatura normalizada (°C) de una máquina.

    Args:
        device_id: Identificador del dispositivo (p. ej. "machine-001"); solo
            ``[A-Za-z0-9_-]`` (1-64 caracteres), si no devuelve 422.
        range_minutes: Ventana temporal hacia atrás (1-1440 min).
        limit: Máximo de puntos devueltos (1-2000).

    Returns:
        ``{"device_id", "count", "history": [{"ts", "avg_temp_c"}, ...]}``.

    Raises:
        HTTPException: 404 si no hay datos; 500 si falla InfluxDB.
    """
    client = get_influx_client()
    query_api = client.query_api()
    query = f"""
    from(bucket: "{INFLUX_BUCKET}")
      |> range(start: -{range_minutes}m)
      |> filter(fn: (r) => r._measurement == "machine_stats")
      |> filter(fn: (r) => r.device_id == "{device_id}")
      |> filter(fn: (r) => r._field == "avg_temp_c")
      |> sort(columns: ["_time"], desc: false)
      |> limit(n: {limit})
    """
    try:
        tables = query_api.query(query, org=INFLUX_ORG)
        records = [
            {"ts": r.get_time().isoformat(), "avg_temp_c": round(r.get_value(), 3)}
            for table in tables
            for r in table.records
        ]
        if not records:
            raise HTTPException(
                status_code=404,
                detail=f"Sin datos para '{device_id}' en los últimos {range_minutes}min"
            )
        return {"device_id": device_id, "count": len(records), "history": records}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/alerts", tags=["Alertas"])
def get_alerts(
    range_minutes: int = Query(60, ge=1, le=1440),
):
    """Ventanas de tiempo donde avg_temp_c superó el umbral de alerta.

    Args:
        range_minutes: Ventana temporal hacia atrás (1-1440 min).

    Returns:
        ``{"threshold_c", "range_minutes", "count", "alerts": [...]}`` ordenadas
        de más reciente a más antigua.

    Raises:
        HTTPException: 500 si falla la consulta a InfluxDB.
    """
    client = get_influx_client()
    query_api = client.query_api()
    query = f"""
    from(bucket: "{INFLUX_BUCKET}")
      |> range(start: -{range_minutes}m)
      |> filter(fn: (r) => r._measurement == "machine_stats")
      |> filter(fn: (r) => r._field == "avg_temp_c")
      |> filter(fn: (r) => r._value > {ALERT_THRESHOLD})
      |> sort(columns: ["_time"], desc: true)
    """
    try:
        tables = query_api.query(query, org=INFLUX_ORG)
        alerts = [
            {
                "ts":         r.get_time().isoformat(),
                "device_id":  r.values.get("device_id"),
                "avg_temp_c": round(r.get_value(), 2),
            }
            for table in tables
            for r in table.records
        ]
        return {
            "threshold_c":   ALERT_THRESHOLD,
            "range_minutes": range_minutes,
            "count":         len(alerts),
            "alerts":        alerts,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Alertas de Grafana (webhook) ──────────────────────────────
MAX_ALERTAS_RECIBIDAS = 200
_alertas_recibidas: deque = deque(maxlen=MAX_ALERTAS_RECIBIDAS)
_alertas_lock = threading.Lock()


class GrafanaAlert(BaseModel):
    """Una alerta dentro del payload del webhook de Grafana."""

    model_config = {"extra": "allow"}

    status: str = Field(..., description="'firing' o 'resolved'")
    labels: dict = Field(default_factory=dict)
    annotations: dict = Field(default_factory=dict)
    startsAt: Optional[str] = None
    endsAt: Optional[str] = None
    values: Optional[dict] = None
    valueString: Optional[str] = None
    fingerprint: Optional[str] = None


class GrafanaWebhook(BaseModel):
    """Payload del webhook de Grafana (formato Alertmanager)."""

    model_config = {"extra": "allow"}

    status: Optional[str] = None
    alerts: list[GrafanaAlert]


@app.post("/alerts/grafana", tags=["Alertas"])
def receive_grafana_alerts(
    body: GrafanaWebhook,
    authorization: Optional[str] = Header(None),
):
    """Recibe el webhook de Grafana y guarda las alertas en memoria (últimas 200).

    Si la variable de entorno ``ALERT_WEBHOOK_TOKEN`` está definida, exige la
    cabecera ``Authorization: Bearer <token>``.

    Args:
        body: Payload del webhook de Grafana.
        authorization: Cabecera Authorization de la petición.

    Returns:
        ``{"received": n}`` con el número de alertas almacenadas.

    Raises:
        HTTPException: 401 si el token es obligatorio y falta o no coincide.
    """
    token = os.getenv("ALERT_WEBHOOK_TOKEN")
    if token:
        esperado = f"Bearer {token}"
        if not authorization or not hmac.compare_digest(
            authorization.encode(), esperado.encode()
        ):
            raise HTTPException(status_code=401, detail="Token de webhook inválido")
    ahora = datetime.now(timezone.utc).isoformat()
    with _alertas_lock:
        for a in body.alerts:
            _alertas_recibidas.append({
                "received_at": ahora,
                "status": a.status,
                "labels": a.labels,
                "annotations": a.annotations,
                "starts_at": a.startsAt,
                "ends_at": a.endsAt,
                "values": a.values,
                "value_string": a.valueString,
            })
            GRAFANA_ALERTS.labels(a.status).inc()
    return {"received": len(body.alerts)}


@app.get("/alerts/notifications", tags=["Alertas"])
def get_alert_notifications(
    status: Optional[str] = Query(None, pattern="^(firing|resolved)$"),
    limit: int = Query(50, ge=1, le=MAX_ALERTAS_RECIBIDAS),
):
    """Alertas recibidas de Grafana, de más reciente a más antigua.

    Args:
        status: Filtro opcional: ``firing`` o ``resolved``.
        limit: Máximo de alertas a devolver (1-200).

    Returns:
        ``{"count": n, "alerts": [...]}``.
    """
    with _alertas_lock:
        todas = list(_alertas_recibidas)
    todas.reverse()
    if status:
        todas = [a for a in todas if a["status"] == status]
    todas = todas[:limit]
    return {"count": len(todas), "alerts": todas}


@app.get("/stats", tags=["Estadísticas"])
def get_stats(range_minutes: int = Query(60, ge=1, le=1440)):
    """Estadísticas globales (media, min, max) por máquina en la ventana indicada.

    Args:
        range_minutes: Ventana temporal hacia atrás (1-1440 min).

    Returns:
        ``{"range_minutes", "stats": [{"device_id", "count", "mean_c", "min_c", "max_c"}]}``.

    Raises:
        HTTPException: 500 si falla la consulta a InfluxDB.
    """
    client = get_influx_client()
    query_api = client.query_api()
    query = f"""
    from(bucket: "{INFLUX_BUCKET}")
      |> range(start: -{range_minutes}m)
      |> filter(fn: (r) => r._measurement == "machine_stats")
      |> filter(fn: (r) => r._field == "avg_temp_c")
      |> group(columns: ["device_id"])
      |> reduce(
          identity: {{count: 0, sum: 0.0, min: 9999.0, max: -9999.0}},
          fn: (r, accumulator) => ({{
              count: accumulator.count + 1,
              sum:   accumulator.sum + r._value,
              min:   if r._value < accumulator.min then r._value else accumulator.min,
              max:   if r._value > accumulator.max then r._value else accumulator.max,
          }})
      )
    """
    try:
        tables = query_api.query(query, org=INFLUX_ORG)
        stats = []
        for table in tables:
            for r in table.records:
                count = r.values.get("count", 0)
                stats.append({
                    "device_id": r.values.get("device_id"),
                    "count":     count,
                    "mean_c":    round(r.values.get("sum", 0) / count, 2) if count else None,
                    "min_c":     round(r.values.get("min", 0), 2),
                    "max_c":     round(r.values.get("max", 0), 2),
                })
        return {"range_minutes": range_minutes, "stats": sorted(stats, key=lambda x: x["device_id"] or "")}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/machines/{device_id}/predict", tags=["IA — Detección de Anomalías"])
def predict_anomaly(
    device_id: str = Path(..., pattern=DEVICE_ID_PATTERN, description="Identificador del dispositivo"),
    temperature_c: float = Query(..., description="Temperatura en °C a evaluar"),
):
    """Predice si una temperatura es anómala usando IsolationForest.

    **IA Edge vs Cloud:**
    - **Flink** detecta anomalías por umbral fijo (avg > 80°C) — rápido, sin modelo.
    - **Este endpoint** usa un modelo ML estadístico entrenado con datos históricos,
      capaz de detectar comportamientos inusuales aunque no superen el umbral fijo.

    Entrena el modelo primero con `POST /model/train`.

    Args:
        device_id: Dispositivo; si tiene modelo propio se usa ese, si no el global.
        temperature_c: Temperatura en °C a evaluar.

    Returns:
        ``{"device_id", "temperature_c", "is_anomaly", "anomaly_score",
        "failure_prob", "interpretation", "model_stats", "model_used"}``.

    Raises:
        HTTPException: 503 si el modelo no está entrenado.
    """
    result = detector.predict(temperature_c, device_id)
    if "error" in result:
        raise HTTPException(status_code=503, detail=result["error"])
    return {"device_id": device_id, **result}


@app.post("/model/train", tags=["IA — Detección de Anomalías"])
def train_model(
    range_minutes: int = Query(120, ge=10, le=10080,
                               description="Minutos de datos históricos para entrenar"),
    contamination: float = Query(0.1, ge=0.01, le=0.5,
                                 description="Fracción esperada de anomalías (0.01-0.5)"),
):
    """Entrena los modelos IsolationForest con temperaturas reales de InfluxDB.

    Los modelos aprenden la distribución "normal" de temperatura y luego pueden
    detectar puntos estadísticamente raros, sin necesidad de etiquetas. Se entrena
    un modelo por máquina (si tiene al menos 30 muestras) y un modelo global que
    sirve de respaldo para el resto.

    Args:
        range_minutes: Minutos de histórico de ``avg_temp_c`` usados (10-10080).
        contamination: Fracción esperada de anomalías (0.01-0.5).

    Returns:
        ``{"status": "trained", "range_minutes", "trained", "samples", "stats",
        "device_models"}``.

    Raises:
        HTTPException: 500 si falla InfluxDB; 422 si hay menos de 10 muestras.
    """
    client = get_influx_client()
    query_api = client.query_api()
    query = f"""
    from(bucket: "{INFLUX_BUCKET}")
      |> range(start: -{range_minutes}m)
      |> filter(fn: (r) => r._measurement == "machine_stats")
      |> filter(fn: (r) => r._field == "avg_temp_c")
    """
    try:
        tables = query_api.query(query, org=INFLUX_ORG)
        pares = [(r.values.get("device_id"), r.get_value())
                 for table in tables for r in table.records
                 if r.get_value() is not None]
        temperatures = [t for _, t in pares]
        device_ids = [d for d, _ in pares]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error consultando InfluxDB: {e}")

    if len(temperatures) < 10:
        raise HTTPException(
            status_code=422,
            detail=f"Datos insuficientes: {len(temperatures)} muestras (mínimo 10). "
                   f"¿Está el pipeline corriendo?"
        )

    detector.contamination = contamination
    try:
        result = detector.train(temperatures, device_ids)
        return {"status": "trained", "range_minutes": range_minutes, **result}
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


class BatchReading(BaseModel):
    """Una lectura a evaluar en ``POST /model/predict_batch``."""
    device_id:     str = Field(..., pattern=DEVICE_ID_PATTERN)
    temperature_c: float


class BatchRequest(BaseModel):
    """Cuerpo de ``POST /model/predict_batch``: entre 1 y ``MAX_BATCH`` lecturas."""
    readings: list[BatchReading] = Field(..., min_length=1, max_length=MAX_BATCH)


@app.post("/model/predict_batch", tags=["IA — Detección de Anomalías"])
def predict_batch(body: BatchRequest):
    """Predice anomalías para un lote de lecturas con una sola petición HTTP.

    Es la versión vectorizada de ``GET /machines/{device_id}/predict``: agrupa las
    lecturas por modelo (propio de la máquina o global) y hace una única llamada
    de predicción por modelo.

    Args:
        body: ``{"readings": [{"device_id", "temperature_c"}, ...]}`` (1-1000 lecturas).

    Returns:
        ``{"results": [{"device_id", "temperature_c", "is_anomaly", "score"}, ...],
        "model": {"per_device_models", "fallback": "global"}}``; ``results`` conserva
        el orden de entrada y ``score`` más negativo significa más anómalo.

    Raises:
        HTTPException: 503 si el modelo no está entrenado; 422 si el cuerpo no es válido.
    """
    try:
        results = detector.predict_batch([(r.device_id, r.temperature_c) for r in body.readings])
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    return {
        "results": results,
        "model": {"per_device_models": detector.devices_with_model, "fallback": "global"},
    }


@app.get("/model/status", tags=["IA — Detección de Anomalías"])
def model_status():
    """Estado actual del modelo de detección de anomalías.

    Returns:
        ``{"trained": False, "message"}`` o, si está entrenado,
        ``{"trained": True, "samples", "contamination", "stats", "device_models",
        "fallback"}``; ``device_models`` indica qué máquinas tienen modelo propio
        (y con cuántas muestras); el resto usa el modelo global.
    """
    if not detector.is_trained:
        return {
            "trained":  False,
            "message":  "Modelo no entrenado. Ejecuta POST /model/train primero.",
        }
    return detector.status()


@app.post("/machines/publish", tags=["Ingesta"], status_code=202)
def publish_reading(reading: MachineReading):
    """Publica manualmente una lectura de temperatura vía MQTT.

    Añade ``ts`` (UTC) y publica en ``MQTT_TOPIC`` con QoS 1, esperando el PUBACK
    del broker (máximo ``MQTT_PUBLISH_TIMEOUT`` s) antes de responder.

    Nota: el mensaje NO va firmado con la hash-chain del simulador, así que el
    verificador de hash de Flink lo desviará a la DLQ (topic ``sensors_invalid``) y
    no llegará a InfluxDB. Es el comportamiento esperado: sirve para comprobar que
    la verificación de integridad rechaza mensajes no firmados.

    Args:
        reading: Cuerpo JSON con ``device_id``, ``temperature`` y ``unit``.

    Returns:
        ``{"status": "published", "topic", "payload", "note"}`` (HTTP 202).

    Raises:
        HTTPException: 422 si ``unit`` no es C/F/K; 503 si no hay conexión con el
            broker; 502 si el broker no confirma la publicación.
    """
    if reading.unit.upper() not in ("C", "F", "K"):
        raise HTTPException(status_code=422, detail="unit debe ser C, F o K")

    payload = {
        "device_id":   reading.device_id,
        "temperature": reading.temperature,
        "unit":        reading.unit.upper(),
        "ts":          datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"api-pub-{int(time.time() * 1000)}",
    )
    try:
        try:
            client.connect(MQTT_HOST, MQTT_PORT, keepalive=5)
        except Exception as e:
            raise HTTPException(status_code=503, detail=f"No se pudo conectar a MQTT: {e}")
        client.loop_start()
        try:
            info = client.publish(MQTT_TOPIC, json.dumps(payload), qos=1)
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                raise HTTPException(status_code=502, detail=f"Error MQTT rc={info.rc}")
            info.wait_for_publish(timeout=MQTT_PUBLISH_TIMEOUT)
            if not info.is_published():
                raise HTTPException(
                    status_code=502,
                    detail=f"El broker no confirmó (PUBACK) en {MQTT_PUBLISH_TIMEOUT:.0f}s")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Fallo publicando en MQTT: {e}")
    finally:
        try:
            client.loop_stop()
            client.disconnect()
        except Exception:
            pass

    MQTT_PUBLISHED.inc()
    return {
        "status": "published",
        "topic": MQTT_TOPIC,
        "payload": payload,
        "note": "Mensaje sin firma hash-chain: Flink lo enviará a la DLQ (sensors_invalid).",
    }
