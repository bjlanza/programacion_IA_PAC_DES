"""
quality_audit.py — Auditoría de calidad de la capa batch (Parquet) del pipeline

Comprueba el Parquet que genera ``compact_to_parquet.py`` (o, con ``--source clean``,
el NDJSON de ``clean/``) y detecta cuatro tipos de problemas:

  1. Huecos: por ``device_id``, intervalos entre lecturas consecutivas mayores que
     ``--gap-seconds`` (por defecto 120 s), calculados con ``LAG`` sobre ``ts``.
  2. Duplicados residuales: filas repetidas por (device_id, ts) y por
     (device_id, ts, temperature_c). La compactación aplica ``SELECT DISTINCT``,
     así que lo normal es que el segundo recuento sea 0.
  3. Valores inválidos: ``temperature_c`` fuera del rango físico de
     ``processing.validators.TEMP_LIMITS['C']`` (-50…200 °C) y ``ts`` nulo.
  4. Resumen por dispositivo: filas, primer/último ``ts`` y cobertura
     (minutos con datos / minutos del intervalo).

Los constructores de SQL son funciones puras (texto); ``run_audit`` los ejecuta con
DuckDB. Todas las funciones reciben un patrón glob (S3 o local), de modo que se
pueden probar con ficheros locales.

Uso (el alias ``audit`` es una sugerencia; no existe aún):
  python src/03_storage/quality_audit.py                          # todo el Parquet
  python src/03_storage/quality_audit.py --day 2026-03-15         # un día
  python src/03_storage/quality_audit.py --gap-seconds 300        # umbral de hueco
  python src/03_storage/quality_audit.py --source clean           # audita el NDJSON

Variables de entorno: S3_ENDPOINT, S3_ACCESS_KEY, S3_SECRET_KEY, S3_BUCKET,
S3_PATH (clean) y PARQUET_PATH (parquet); mismos valores por defecto que
``compact_to_parquet.py``.

Código de salida: 0 siempre que la auditoría se ejecute (aunque encuentre
problemas); 1 si no se puede leer el origen; 2 si ``--day`` o ``--gap-seconds``
no son válidos.
"""

import argparse
import importlib.util
import os
import sys
from datetime import datetime
from pathlib import Path

import duckdb
import pandas as pd

S3_ENDPOINT   = os.getenv("S3_ENDPOINT",   "rustfs:9000")
S3_ACCESS_KEY = os.getenv("S3_ACCESS_KEY", "admin")
S3_SECRET_KEY = os.getenv("S3_SECRET_KEY", "Ilerna_Programaci0n")
S3_BUCKET     = os.getenv("S3_BUCKET",     "datalake")
SRC_PREFIX    = os.getenv("S3_PATH",       "clean")
DST_PREFIX    = os.getenv("PARQUET_PATH",  "parquet")

GAP_THRESHOLD_S = 120
"""Umbral por defecto (segundos) a partir del cual un intervalo se considera hueco."""
TOP_N = 20
"""Máximo de filas que devuelven las comprobaciones de huecos e inválidos."""
_FALLBACK_LIMITS_C = (-50.0, 200.0)


def temp_limits_c() -> tuple[float, float]:
    """Rango válido de ``temperature_c`` (°C) tomado de ``processing/validators.py``.

    Se carga el módulo por ruta para no depender del ``sys.path``; si no se puede,
    se usa (-50, 200).

    Returns:
        Tupla ``(mínimo, máximo)`` en °C.
    """
    ruta = Path(__file__).resolve().parents[1] / "processing" / "validators.py"
    try:
        spec = importlib.util.spec_from_file_location("_validators_audit", ruta)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        lo, hi = mod.TEMP_LIMITS["C"]
        return float(lo), float(hi)
    except Exception:
        return _FALLBACK_LIMITS_C


def source_glob(source: str = "parquet", day: str | None = None) -> str:
    """Patrón glob de los ficheros a auditar en RustFS.

    Args:
        source: ``"parquet"`` (capa batch) o ``"clean"`` (NDJSON).
        day: Día ``YYYY-MM-DD`` para limitar a esa partición; ``None`` = todo.

    Returns:
        Patrón ``s3://...`` listo para ``relation_sql``.

    Raises:
        ValueError: Si ``source`` no es válido o ``day`` no tiene formato ``YYYY-MM-DD``.
    """
    if source not in ("parquet", "clean"):
        raise ValueError("source debe ser 'parquet' o 'clean'")
    prefix, ext = (DST_PREFIX, "parquet") if source == "parquet" else (SRC_PREFIX, "json")
    base = f"s3://{S3_BUCKET}/{prefix}"
    if day:
        d = datetime.strptime(day, "%Y-%m-%d")
        return f"{base}/year={d:%Y}/month={d:%m}/day={d:%d}/**/*.{ext}"
    return f"{base}/**/*.{ext}"


def relation_sql(glob: str) -> str:
    """Subconsulta normalizada (device_id, temperature_c, ts) sobre un glob.

    Args:
        glob: Patrón de ficheros; ``.json`` se lee como NDJSON, el resto como Parquet.

    Returns:
        Expresión SQL entre paréntesis, usable en ``FROM``.
    """
    if glob.endswith(".json"):
        origen = (f"read_json('{glob}', columns = {{device_id: 'VARCHAR', "
                  f"temperature_c: 'DOUBLE', ts: 'VARCHAR'}})")
    else:
        origen = f"read_parquet('{glob}')"
    return (f"(SELECT device_id, temperature_c, TRY_CAST(ts AS TIMESTAMPTZ) AS ts "
            f"FROM {origen})")


def build_gaps_sql(glob: str, gap_seconds: int = GAP_THRESHOLD_S, top: int = TOP_N) -> str:
    """SQL de huecos: intervalos entre lecturas consecutivas > ``gap_seconds``.

    Args:
        glob: Patrón de ficheros.
        gap_seconds: Umbral en segundos (estricto).
        top: Número máximo de huecos, de mayor a menor duración.

    Returns:
        Consulta con columnas device_id, inicio, fin, duracion_s.
    """
    return f"""
        WITH s AS (
            SELECT device_id, ts,
                   LAG(ts) OVER (PARTITION BY device_id ORDER BY ts) AS prev_ts
            FROM {relation_sql(glob)}
            WHERE ts IS NOT NULL
        )
        SELECT device_id,
               prev_ts AS inicio,
               ts      AS fin,
               ROUND(epoch(ts) - epoch(prev_ts), 1) AS duracion_s
        FROM s
        WHERE prev_ts IS NOT NULL AND epoch(ts) - epoch(prev_ts) > {float(gap_seconds)}
        ORDER BY duracion_s DESC, device_id, inicio
        LIMIT {int(top)}
    """


def build_duplicates_sql(glob: str) -> str:
    """SQL de duplicados residuales por (device_id, ts) y por (device_id, ts, temperature_c).

    Cuenta las filas *sobrantes* (total - combinaciones únicas), no las implicadas.

    Args:
        glob: Patrón de ficheros.

    Returns:
        Consulta de una fila con filas, dup_device_ts y dup_device_ts_temp.
    """
    return f"""
        SELECT COUNT(*) AS filas,
               COUNT(*) - COUNT(DISTINCT (device_id, ts)) AS dup_device_ts,
               COUNT(*) - COUNT(DISTINCT (device_id, ts, temperature_c)) AS dup_device_ts_temp
        FROM {relation_sql(glob)}
    """


def build_invalid_sql(glob: str, limits: tuple[float, float] | None = None, top: int = TOP_N) -> str:
    """SQL de filas con ``temperature_c`` fuera de rango o ``ts`` nulo.

    Args:
        glob: Patrón de ficheros.
        limits: ``(mín, máx)`` en °C; por defecto los de ``validators.TEMP_LIMITS``.
        top: Número máximo de filas devueltas.

    Returns:
        Consulta con columnas problema, device_id, ts, temperature_c y total_problema
        (recuento global de ese problema, no limitado por ``top``).
    """
    lo, hi = limits or temp_limits_c()
    return f"""
        WITH r AS (
            SELECT device_id, ts, temperature_c,
                   CASE WHEN ts IS NULL THEN 'ts_nulo'
                        WHEN temperature_c < {lo} OR temperature_c > {hi} THEN 'fuera_de_rango'
                   END AS problema
            FROM {relation_sql(glob)}
        )
        SELECT problema, device_id, ts, temperature_c,
               COUNT(*) OVER (PARTITION BY problema) AS total_problema
        FROM r
        WHERE problema IS NOT NULL
        ORDER BY problema, ts, device_id
        LIMIT {int(top)}
    """


def build_summary_sql(glob: str) -> str:
    """SQL del resumen por dispositivo con cobertura por minutos.

    Cobertura % = minutos distintos con al menos una lectura / minutos entre la
    primera y la última lectura (ambos incluidos).

    Args:
        glob: Patrón de ficheros.

    Returns:
        Consulta con device_id, filas, primer_ts, ultimo_ts, minutos_con_datos,
        minutos_rango y cobertura_pct.
    """
    return f"""
        SELECT device_id,
               COUNT(*) AS filas,
               MIN(ts)  AS primer_ts,
               MAX(ts)  AS ultimo_ts,
               COUNT(DISTINCT date_trunc('minute', ts)) AS minutos_con_datos,
               date_diff('minute', date_trunc('minute', MIN(ts)), date_trunc('minute', MAX(ts))) + 1
                   AS minutos_rango,
               ROUND(100.0 * COUNT(DISTINCT date_trunc('minute', ts)) /
                     (date_diff('minute', date_trunc('minute', MIN(ts)),
                                date_trunc('minute', MAX(ts))) + 1), 1) AS cobertura_pct
        FROM {relation_sql(glob)}
        WHERE ts IS NOT NULL
        GROUP BY device_id
        ORDER BY device_id
    """


def connect(glob: str = "") -> duckdb.DuckDBPyConnection:
    """Conexión DuckDB en UTC; con httpfs apuntando a RustFS si ``glob`` es S3.

    Args:
        glob: Patrón que se va a leer (solo ``s3://`` activa httpfs).

    Returns:
        Conexión DuckDB.
    """
    conn = duckdb.connect()
    conn.execute("SET TimeZone = 'UTC'")
    if glob.startswith("s3://"):
        conn.execute("INSTALL httpfs; LOAD httpfs;")
        conn.execute(f"""
            SET s3_endpoint          = '{S3_ENDPOINT}';
            SET s3_access_key_id     = '{S3_ACCESS_KEY}';
            SET s3_secret_access_key = '{S3_SECRET_KEY}';
            SET s3_use_ssl           = false;
            SET s3_url_style         = 'path';
        """)
    return conn


def run_audit(glob: str, gap_seconds: int = GAP_THRESHOLD_S, top: int = TOP_N,
              conn: duckdb.DuckDBPyConnection | None = None) -> dict[str, pd.DataFrame]:
    """Ejecuta las cuatro comprobaciones sobre ``glob``.

    Args:
        glob: Patrón de ficheros (S3 o local).
        gap_seconds: Umbral de hueco en segundos.
        top: Máximo de filas en huecos e inválidos.
        conn: Conexión DuckDB opcional; si no se da, se crea y se cierra aquí.

    Returns:
        Diccionario con DataFrames ``huecos``, ``duplicados``, ``invalidos`` y ``resumen``.

    Raises:
        duckdb.Error: Si no hay ficheros o no se puede leer el origen.
    """
    propia = conn is None
    c = conn or connect(glob)
    try:
        return {
            "huecos": c.execute(build_gaps_sql(glob, gap_seconds, top)).df(),
            "duplicados": c.execute(build_duplicates_sql(glob)).df(),
            "invalidos": c.execute(build_invalid_sql(glob, None, top)).df(),
            "resumen": c.execute(build_summary_sql(glob)).df(),
        }
    finally:
        if propia:
            c.close()


_TITULOS = {
    "huecos": "1. Huecos entre lecturas consecutivas",
    "duplicados": "2. Duplicados residuales",
    "invalidos": "3. Temperatura fuera de rango / ts nulo",
    "resumen": "4. Resumen por dispositivo",
}


def main() -> int:
    """Punto de entrada CLI: imprime las cuatro tablas de la auditoría.

    Returns:
        0 si la auditoría se ejecuta; 1 si falla la lectura; 2 si los argumentos son inválidos.
    """
    ap = argparse.ArgumentParser(description="Auditoría de calidad del Parquet (huecos, duplicados, rangos)")
    ap.add_argument("--day", help="Solo ese día (YYYY-MM-DD). Por defecto, todos.")
    ap.add_argument("--gap-seconds", type=int, default=GAP_THRESHOLD_S,
                    help=f"Umbral de hueco en segundos (por defecto {GAP_THRESHOLD_S})")
    ap.add_argument("--source", choices=["parquet", "clean"], default="parquet",
                    help="Origen: parquet (capa batch) o clean (NDJSON)")
    args = ap.parse_args()

    if args.gap_seconds <= 0:
        print("--gap-seconds debe ser > 0")
        return 2
    try:
        glob = source_glob(args.source, args.day)
    except ValueError:
        print("--day debe tener formato YYYY-MM-DD")
        return 2

    print(f"Auditoría de {glob} (umbral de hueco: {args.gap_seconds} s)")
    try:
        res = run_audit(glob, args.gap_seconds)
    except duckdb.Error as e:
        print(f"No se pudo leer el origen (¿compactado ya?): {e}")
        return 1

    for clave, titulo in _TITULOS.items():
        df = res[clave]
        print(f"\n== {titulo} ==")
        print(df.to_string(index=False) if not df.empty else "(sin hallazgos)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
