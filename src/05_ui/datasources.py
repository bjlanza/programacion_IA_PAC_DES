"""Acceso a datos del dashboard: InfluxDB (hot), RustFS/DuckDB (cold NDJSON/Parquet), Flink y Kafka.

Capa de acceso a datos de Streamlit; las vistas (views/) no consultan servicios
directamente sino a través de estas funciones. Muchas están cacheadas con
``st.cache_data`` (TTL = ``REFRESH_SEC`` en consultas de InfluxDB, 120 s en las
lecturas del data lake, 10 s en ``check_services``).

Fuentes:
  · InfluxDB (``machine_stats``, escrita por flink_analytics_job.py) → Flux.
  · RustFS (S3): ``clean/`` NDJSON y ``parquet/`` vía DuckDB + httpfs.
  · API REST de Flink (:8081) → jobs.
  · Kafka (Admin/Consumer) → offsets y mensajes de 'sensors_invalid' / 'sensors_verified'.

Variables de entorno: ver settings.py. No se ejecuta directamente; lo importa app.py.
"""

import warnings
import json
import subprocess
import sys
import time
from pathlib import Path
import duckdb
import pandas as pd
import requests
import streamlit as st
from influxdb_client.client.warnings import MissingPivotFunction
from confluent_kafka import Consumer, TopicPartition
from influxdb_client import InfluxDBClient

from settings import (
    INFLUX_URL,
    INFLUX_TOKEN,
    INFLUX_ORG,
    INFLUX_BUCKET,
    S3_ENDPOINT,
    S3_ACCESS_KEY,
    S3_SECRET_KEY,
    S3_BUCKET,
    ALERT_THRESHOLD,
    FASTAPI_URL,
    FLINK_URL,
    KAFKA_BROKER,
    REFRESH_SEC,
)

warnings.simplefilter("ignore", MissingPivotFunction)

REPO_ROOT = Path(__file__).resolve().parents[2]
"""Raíz del repositorio (dos niveles sobre src/05_ui)."""
COMPACT_SCRIPT = REPO_ROOT / "src" / "03_storage" / "compact_to_parquet.py"
"""Script CLI de compactación NDJSON -> Parquet."""

# Máximo de filas que devuelve cada fuente (hot / cold) en la query Lambda.
LAMBDA_ROW_LIMIT = 5000
"""Máximo de filas que se leen de cada fuente (hot y cold) en la query Lambda."""

# ── Helpers InfluxDB ──────────────────────────────────────────

@st.cache_resource
def get_influx():
    """Cliente InfluxDB compartido (``st.cache_resource``: una sola instancia por proceso).

    Returns:
        ``InfluxDBClient`` configurado con ``INFLUX_URL``/``INFLUX_TOKEN``/``INFLUX_ORG``.
    """
    return InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)


@st.cache_data(ttl=REFRESH_SEC, show_spinner=False)
def query_machine_status(range_min: int) -> pd.DataFrame:
    """Última lectura por máquina desde machine_stats (escritas por Flink).

    Args:
        range_min: Ventana hacia atrás, en minutos, donde buscar la última lectura.

    Returns:
        DataFrame con ``_time``, ``device_id``, ``avg_temp_c`` y ``alert``; vacío
        si no hay datos o falla InfluxDB (en ese caso muestra un ``st.warning``).
    """
    api = get_influx().query_api()
    query = f"""
    from(bucket: "{INFLUX_BUCKET}")
      |> range(start: -{range_min}m)
      |> filter(fn: (r) => r._measurement == "machine_stats")
      |> filter(fn: (r) => r._field == "avg_temp_c" or r._field == "alert")
      |> group(columns: ["device_id", "_field"])
      |> last()
      |> pivot(rowKey: ["_time", "device_id"], columnKey: ["_field"], valueColumn: "_value")
    """
    try:
        df = api.query_data_frame(query, org=INFLUX_ORG)
        if df.empty:
            return pd.DataFrame()
        df = df[["_time", "device_id", "avg_temp_c", "alert"]].dropna(subset=["avg_temp_c"])
        df["_time"] = pd.to_datetime(df["_time"], utc=True)
        return df
    except Exception as e:
        st.warning(f"InfluxDB: {e}")
        return pd.DataFrame()


@st.cache_data(ttl=REFRESH_SEC, show_spinner=False)
def query_history(range_minutes: int) -> pd.DataFrame:
    """Serie temporal de temperatura por máquina.

    Args:
        range_minutes: Ventana hacia atrás, en minutos.

    Returns:
        DataFrame ordenado por ``ts`` con ``ts``, ``device_id`` y ``avg_temp_c``;
        vacío si no hay datos o falla InfluxDB.
    """
    api = get_influx().query_api()
    query = f"""
    from(bucket: "{INFLUX_BUCKET}")
      |> range(start: -{range_minutes}m)
      |> filter(fn: (r) => r._measurement == "machine_stats")
      |> filter(fn: (r) => r._field == "avg_temp_c")
      |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
    """
    try:
        df = api.query_data_frame(query, org=INFLUX_ORG)
        if isinstance(df, list):
            if not df:
                return pd.DataFrame()
            df = pd.concat(df, ignore_index=True)
        if df.empty:
            return pd.DataFrame()
        df = df[["_time", "device_id", "avg_temp_c"]].rename(columns={"_time": "ts"})
        df["ts"] = pd.to_datetime(df["ts"], utc=True)
        return df.sort_values("ts")
    except Exception as e:
        st.warning(f"InfluxDB historial: {e}")
        return pd.DataFrame()


@st.cache_data(ttl=REFRESH_SEC, show_spinner=False)
def query_alerts(range_minutes: int) -> pd.DataFrame:
    """Registros con alerta activa.

    Si InfluxDB falla se lanza la excepción (st.cache_data no cachea errores)
    para que la vista distinga "sin alertas" de "consulta fallida".

    Args:
        range_minutes: Ventana hacia atrás, en minutos.

    Returns:
        DataFrame con ``ts``, ``device_id`` y ``avg_temp_c`` (> ``ALERT_THRESHOLD``),
        de más reciente a más antiguo; vacío si no hay alertas.

    Raises:
        Exception: Cualquier error de la consulta a InfluxDB se propaga.
    """
    api = get_influx().query_api()
    query = f"""
    from(bucket: "{INFLUX_BUCKET}")
      |> range(start: -{range_minutes}m)
      |> filter(fn: (r) => r._measurement == "machine_stats")
      |> filter(fn: (r) => r._field == "avg_temp_c")
      |> filter(fn: (r) => r._value > {ALERT_THRESHOLD})
      |> sort(columns: ["_time"], desc: true)
    """
    df = api.query_data_frame(query, org=INFLUX_ORG)
    if isinstance(df, list):
        if not df:
            return pd.DataFrame()
        df = pd.concat(df, ignore_index=True)
    if df.empty:
        return pd.DataFrame()
    df = df[["_time", "device_id", "_value"]].rename(
        columns={"_time": "ts", "_value": "avg_temp_c"}
    )
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    return df


# ── DuckDB helpers ────────────────────────────────────────────

def _init_duckdb_s3(conn: duckdb.DuckDBPyConnection):
    """Configura DuckDB con credenciales RustFS (S3-compatible).

    Args:
        conn: Conexión DuckDB sobre la que se carga ``httpfs`` y se fijan los ajustes S3.
    """
    conn.execute("INSTALL httpfs; LOAD httpfs;")
    conn.execute(f"""
        SET s3_endpoint          = '{S3_ENDPOINT}';
        SET s3_access_key_id     = '{S3_ACCESS_KEY}';
        SET s3_secret_access_key = '{S3_SECRET_KEY}';
        SET s3_use_ssl           = false;
        SET s3_url_style         = 'path';
    """)


@st.cache_data(ttl=120, show_spinner="Cargando datos históricos desde RustFS...")
def query_cold_path() -> pd.DataFrame:
    """Lee NDJSON desde RustFS cold path (kafka_to_rustfs.py).

    Los ficheros están en: datalake/clean/year=YYYY/month=MM/day=DD/hour=HH/*.json
    Escritos por kafka_to_rustfs.py con schema de sensors_clean:
      device_id, temperature_c, unit_original, ts, ...

    Returns:
        DataFrame con ``device_id``, ``value`` (°C), ``ts``, ``year``/``month``/
        ``day``/``hour`` y ``source="rustfs-json"`` (máx. ``LAMBDA_ROW_LIMIT``
        filas, más recientes primero). Vacío si no hay datos o falla la lectura.
    """
    conn = duckdb.connect()
    try:
        _init_duckdb_s3(conn)
        df = conn.execute(f"""
            SELECT device_id,
                   CAST(temperature_c AS DOUBLE) AS value,
                   TRY_CAST(ts AS TIMESTAMPTZ) AS ts,
                   CAST(year  AS VARCHAR) AS year,
                   CAST(month AS VARCHAR) AS month,
                   CAST(day   AS VARCHAR) AS day,
                   CAST(hour  AS VARCHAR) AS hour
            FROM read_json(
                's3://{S3_BUCKET}/clean/**/*.json',
                hive_partitioning = true,
                columns = {{
                    device_id:     'VARCHAR',
                    temperature_c: 'DOUBLE',
                    ts:            'VARCHAR'
                }}
            )
            WHERE temperature_c IS NOT NULL
              AND device_id IS NOT NULL
            ORDER BY TRY_CAST(ts AS TIMESTAMPTZ) DESC NULLS LAST
            LIMIT {LAMBDA_ROW_LIMIT}
        """).df()
        if not df.empty:
            df["ts"] = pd.to_datetime(df["ts"], utc=True, errors="coerce")
            df["source"] = "rustfs-json"
        return df
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


@st.cache_data(ttl=120, show_spinner="Cargando datos históricos (Parquet) desde RustFS...")
def query_cold_parquet() -> pd.DataFrame:
    """Lee el cold path compactado a Parquet (compact_to_parquet.py).

    Ficheros en: datalake/parquet/year=YYYY/month=MM/day=DD/data_N.parquet
    Mismas columnas de salida que query_cold_path(); vacío si aún no se ha
    ejecutado `compact`.

    Returns:
        DataFrame con las mismas columnas que :func:`query_cold_path` pero con
        ``source="rustfs-parquet"``. Vacío si no hay datos o falla la lectura.
    """
    conn = duckdb.connect()
    try:
        _init_duckdb_s3(conn)
        df = conn.execute(f"""
            SELECT device_id,
                   CAST(temperature_c AS DOUBLE) AS value,
                   ts,
                   CAST(year  AS VARCHAR) AS year,
                   CAST(month AS VARCHAR) AS month,
                   CAST(day   AS VARCHAR) AS day,
                   CAST(hour  AS VARCHAR) AS hour
            FROM read_parquet(
                's3://{S3_BUCKET}/parquet/**/*.parquet',
                hive_partitioning = true,
                hive_types = {{'year': 'VARCHAR', 'month': 'VARCHAR', 'day': 'VARCHAR'}}
            )
            WHERE temperature_c IS NOT NULL
              AND device_id IS NOT NULL
            ORDER BY ts DESC NULLS LAST
            LIMIT {LAMBDA_ROW_LIMIT}
        """).df()
        if not df.empty:
            df["ts"] = pd.to_datetime(df["ts"], utc=True, errors="coerce")
            df["source"] = "rustfs-parquet"
        return df
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def _normalizar_ts(df: pd.DataFrame) -> pd.DataFrame:
    """Copia del DataFrame con `ts` como datetime UTC real (no texto).

    Args:
        df: DataFrame con una columna ``ts``.

    Returns:
        Copia con ``ts`` convertido (los valores no interpretables pasan a ``NaT``).
    """
    df = df.copy()
    df["ts"] = pd.to_datetime(df["ts"], utc=True, errors="coerce")
    return df


def query_lambda_federated(hot_df: pd.DataFrame, cold_df: pd.DataFrame) -> pd.DataFrame:
    """Query federada Lambda Architecture con DuckDB en memoria.

    Combina:
      · hot_df  → medias de 1 min recientes de InfluxDB (hot path, baja latencia)
      · cold_df → lecturas individuales NDJSON de RustFS (cold path, escritas por
                  kafka_to_rustfs.py)

    Ambos `ts` se normalizan a TIMESTAMPTZ (UTC) antes del UNION ALL, de modo que
    el orden es cronológico real y no alfabético. El límite se aplica a cada
    fuente por separado (LAMBDA_ROW_LIMIT) para que ninguna deje a la otra sin filas.

    Args:
        hot_df: DataFrame del hot path con columnas ``device_id``, ``value``, ``ts``.
        cold_df: DataFrame del cold path con las mismas columnas.

    Returns:
        DataFrame unificado con ``device_id``, ``value``, ``ts`` y ``source``
        ("InfluxDB (hot)" o "RustFS (cold)"), ordenado por ``ts`` descendente.
        Vacío si ambas entradas están vacías.
    """
    if hot_df.empty and cold_df.empty:
        return pd.DataFrame()

    conn = duckdb.connect()
    try:
        conn.execute("SET TimeZone = 'UTC'")
        partes = []
        if not hot_df.empty:
            conn.register("hot_data", _normalizar_ts(hot_df[["device_id", "value", "ts"]]))
            partes.append(f"""(SELECT device_id, value, ts, 'InfluxDB (hot)' AS source
                FROM hot_data WHERE ts IS NOT NULL ORDER BY ts DESC LIMIT {LAMBDA_ROW_LIMIT})""")
        if not cold_df.empty:
            conn.register("cold_data", _normalizar_ts(cold_df[["device_id", "value", "ts"]]))
            partes.append(f"""(SELECT device_id, value, ts, 'RustFS (cold)' AS source
                FROM cold_data WHERE ts IS NOT NULL ORDER BY ts DESC LIMIT {LAMBDA_ROW_LIMIT})""")

        query = " UNION ALL ".join(partes) + " ORDER BY ts DESC"
        return conn.execute(query).df()
    finally:
        conn.close()


# ── Helpers Pipeline Health ───────────────────────────────────

def get_flink_jobs() -> list:
    """Consulta la API REST de Flink y devuelve lista de jobs con estado.

    Returns:
        Lista de dicts con ``id`` (abreviado), ``nombre``, ``estado``, ``inicio``
        (hora UTC) y ``duracion``. Lista vacía si Flink no responde.
    """
    try:
        jobs_resp = requests.get(f"{FLINK_URL}/jobs", timeout=3).json().get("jobs", [])
        result = []
        for j in jobs_resp:
            try:
                detail = requests.get(f"{FLINK_URL}/jobs/{j['id']}", timeout=3).json()
                result.append({
                    "id":       j["id"][:8] + "…",
                    "nombre":   detail.get("name", "—"),
                    "estado":   detail.get("state", j.get("status", "?")),
                    "inicio":   pd.to_datetime(detail.get("start-time", 0), unit="ms", utc=True).strftime("%H:%M:%S") if detail.get("start-time") else "—",
                    "duracion": f"{int(detail.get('duration', 0) / 1000 / 60)} min" if detail.get("duration") else "—",
                })
            except Exception:
                result.append({"id": j["id"][:8] + "…", "nombre": "—", "estado": j.get("status", "?"), "inicio": "—", "duracion": "—"})
        return result
    except Exception:
        return []


def get_kafka_offsets(topics: list) -> dict:
    """Consulta con Kafka Admin si cada topic existe y cuántas particiones tiene.

    Args:
        topics: Nombres de topics a comprobar.

    Returns:
        ``{topic: {"particiones": int | "?", "estado": "OK" | "no existe" | "sin conexión"}}``.
    """
    result = {}
    try:
        from confluent_kafka.admin import AdminClient
        admin = AdminClient({"bootstrap.servers": KAFKA_BROKER, "socket.timeout.ms": 3000})
        meta = admin.list_topics(timeout=3)
        for topic in topics:
            if topic in meta.topics:
                partitions = meta.topics[topic].partitions
                result[topic] = {"particiones": len(partitions), "estado": "OK"}
            else:
                result[topic] = {"particiones": 0, "estado": "no existe"}
    except Exception:
        for topic in topics:
            result[topic] = {"particiones": "?", "estado": "sin conexión"}
    return result


def _topic_watermarks(topic: str, group_id: str) -> dict:
    """{partición: (low, high)} de un topic. Lanza excepción si Kafka falla.

    Args:
        topic: Nombre del topic.
        group_id: ``group.id`` del consumidor auxiliar (no hace commit).

    Returns:
        Diccionario partición → (offset mínimo, offset máximo); ``{}`` si el topic no existe.
    """
    from confluent_kafka.admin import AdminClient
    admin = AdminClient({"bootstrap.servers": KAFKA_BROKER, "socket.timeout.ms": 3000})
    meta = admin.list_topics(timeout=3)
    if topic not in meta.topics:
        return {}
    c = Consumer({
        "bootstrap.servers":  KAFKA_BROKER,
        "group.id":           group_id,
        "auto.offset.reset":  "latest",
        "enable.auto.commit": False,
        "socket.timeout.ms":  3000,
    })
    try:
        return {
            p: c.get_watermark_offsets(TopicPartition(topic, p), timeout=3)
            for p in meta.topics[topic].partitions
        }
    finally:
        c.close()


def _topic_total(topic: str, group_id: str) -> int:
    """Total de mensajes del topic sumando todas las particiones (-1 si falla).

    Args:
        topic: Nombre del topic.
        group_id: ``group.id`` del consumidor auxiliar.
    """
    try:
        return sum(high - low for low, high in _topic_watermarks(topic, group_id).values())
    except Exception:
        return -1


def get_dlq_total() -> int:
    """Total de mensajes en sensors_invalid (DLQ), todas las particiones (-1 si falla)."""
    return _topic_total("sensors_invalid", "streamlit-dlq-offset-checker")


def get_dlq_messages(max_msgs: int = 20) -> list:
    """Lee los ÚLTIMOS N mensajes del topic sensors_invalid (DLQ).

    Lee como máximo ``max_msgs`` por partición durante un máximo de 3 s y
    descarta los mensajes que no sean JSON.

    Args:
        max_msgs: Número máximo de mensajes a devolver.

    Returns:
        Lista de dicts (JSON decodificado), vacía si el topic no existe o Kafka falla.
    """
    msgs = []
    try:
        marcas = _topic_watermarks("sensors_invalid", "streamlit-dlq-offset-checker")
        if not marcas:
            return msgs
        c = Consumer({
            "bootstrap.servers":  KAFKA_BROKER,
            "group.id":           "streamlit-dlq-viewer",
            "auto.offset.reset":  "earliest",
            "enable.auto.commit": False,
            "socket.timeout.ms":  3000,
            "session.timeout.ms": 6000,
        })
        try:
            # Cada partición se lee desde (high - N); se pide N como máximo por partición
            asignar = {
                p: max(low, high - max_msgs)
                for p, (low, high) in marcas.items() if high > low
            }
            if not asignar:
                return msgs
            c.assign([TopicPartition("sensors_invalid", p, off) for p, off in asignar.items()])
            pendientes = {p: marcas[p][1] - off for p, off in asignar.items()}
            deadline = time.time() + 3
            while any(v > 0 for v in pendientes.values()) and time.time() < deadline:
                msg = c.poll(0.5)
                if msg is None or msg.error():
                    continue
                pendientes[msg.partition()] -= 1
                try:
                    msgs.append(json.loads(msg.value().decode("utf-8")))
                except Exception:
                    pass
        finally:
            c.close()
    except Exception:
        pass
    return msgs[-max_msgs:]


def get_verified_count() -> int:
    """Total de mensajes en sensors_verified (suma de todas las particiones; -1 si falla)."""
    return _topic_total("sensors_verified", "streamlit-offset-checker")


@st.cache_data(ttl=10, show_spinner=False)
def check_services() -> dict:
    """Estado (True/False) de FastAPI, Flink, Kafka e InfluxDB. Cacheado 10 s.

    Returns:
        ``{"FastAPI": bool, "Flink": bool, "Kafka": bool, "InfluxDB": bool}``.
    """
    status = {}
    for name, url in {
        "FastAPI":  FASTAPI_URL + "/health",
        "Flink":    FLINK_URL + "/overview",
        "InfluxDB": INFLUX_URL + "/health",
    }.items():
        try:
            status[name] = requests.get(url, timeout=2).ok
        except Exception:
            status[name] = False
    try:
        from confluent_kafka.admin import AdminClient
        AdminClient({"bootstrap.servers": KAFKA_BROKER, "socket.timeout.ms": 2000}).list_topics(timeout=2)
        status["Kafka"] = True
    except Exception:
        status["Kafka"] = False
    return {k: status[k] for k in ("FastAPI", "Flink", "Kafka", "InfluxDB")}


# ── Compactación a Parquet (botón de Lambda Query) ────────────

def run_compaction(day: str | None = None, dry_run: bool = False, timeout: int = 300) -> tuple[int, str]:
    """Ejecuta ``compact_to_parquet.py`` como subproceso.

    Args:
        day: Día ``YYYY-MM-DD`` a compactar, o ``None`` para todos.
        dry_run: Si es ``True`` añade ``--dry-run`` (no escribe).
        timeout: Segundos máximos de ejecución.

    Returns:
        ``(código_de_salida, salida)``. 0 correcto, 1 escritura fallida (el
        Parquet anterior sigue intacto), 2 ``--day`` inválido, -1 si no se pudo
        lanzar o se agotó el tiempo (``salida`` explica el motivo).
    """
    cmd = [sys.executable, str(COMPACT_SCRIPT)]
    if day:
        cmd += ["--day", day]
    if dry_run:
        cmd.append("--dry-run")
    try:
        r = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True,
                           timeout=timeout, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return -1, f"Tiempo de espera agotado ({timeout} s)."
    except Exception as e:
        return -1, f"No se pudo ejecutar la compactación: {e}"
    return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()


# ── Offsets, lag y servicios extra (Pipeline Health) ──────────

LAG_GROUPS = ("py-rustfs-writer", "flink-normalization", "flink-analytics", "flink-hash-verifier")
"""Consumer groups cuyo lag se muestra (escritor RustFS y jobs Flink)."""


@st.cache_data(ttl=10, show_spinner=False)
def get_topic_stats(topics: tuple, groups: tuple = LAG_GROUPS) -> dict:
    """Mensajes por topic y lag por consumer group. Cacheado 10 s; nunca lanza.

    Lag = high watermark - offset confirmado del grupo (suma de particiones).
    Solo se informan los grupos con offsets confirmados en el topic.

    Args:
        topics: Nombres de topics.
        groups: ``group.id`` a consultar.

    Returns:
        ``{topic: {"mensajes": int | None, "lag": {grupo: int}}}``; ``mensajes``
        es ``None`` si Kafka no responde.
    """
    out = {t: {"mensajes": None, "lag": {}} for t in topics}
    for t in topics:
        try:
            marcas = _topic_watermarks(t, "streamlit-offset-checker")
        except Exception:
            continue
        out[t]["mensajes"] = sum(h - lo for lo, h in marcas.values()) if marcas else 0
        if not marcas:
            continue
        for g in groups:
            c = None
            try:
                c = Consumer({
                    "bootstrap.servers": KAFKA_BROKER, "group.id": g,
                    "enable.auto.commit": False, "socket.timeout.ms": 3000,
                })
                comm = c.committed([TopicPartition(t, p) for p in marcas], timeout=3)
                validos = [tp for tp in comm if tp.offset >= 0]
                if validos:
                    out[t]["lag"][g] = sum(max(marcas[tp.partition][1] - tp.offset, 0) for tp in validos)
            except Exception:
                pass
            finally:
                if c is not None:
                    try:
                        c.close()
                    except Exception:
                        pass
    return out


@st.cache_data(ttl=10, show_spinner=False)
def check_http_service(url: str) -> tuple[bool, str]:
    """GET con timeout corto. Cacheado 10 s; nunca lanza.

    Args:
        url: URL completa a consultar.

    Returns:
        ``(ok, detalle)`` con ``"OK"``, ``"HTTP <código>"`` o ``"Sin respuesta"``.
    """
    try:
        r = requests.get(url, timeout=3)
        return r.ok, "OK" if r.ok else f"HTTP {r.status_code}"
    except Exception:
        return False, "Sin respuesta"


@st.cache_data(ttl=10, show_spinner=False)
def get_grafana_notifications(limit: int = 50) -> list | None:
    """Notificaciones de Grafana recibidas por la API (``GET /alerts/notifications``).

    Cacheado 10 s; nunca lanza.

    Args:
        limit: Máximo de notificaciones a pedir (1-200).

    Returns:
        Lista de alertas (la más reciente primero) tal como las devuelve la API,
        o ``None`` si la API no está disponible.
    """
    try:
        r = requests.get(f"{FASTAPI_URL}/alerts/notifications", params={"limit": limit}, timeout=3)
        r.raise_for_status()
        return r.json().get("alerts", [])
    except Exception:
        return None
