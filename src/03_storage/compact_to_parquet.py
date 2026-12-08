"""
compact_to_parquet.py — Capa batch de la arquitectura Lambda: NDJSON -> Parquet

El cold path en streaming (kafka_to_rustfs.py) escribe un fichero NDJSON pequeño
cada 60 s. Es lo más sencillo y robusto para ingerir, pero para analizar es
ineficiente: muchos ficheros diminutos, texto sin tipos y sin compresión.

Este script es el paso BATCH: lee los NDJSON ya escritos y los reescribe como
Parquet, particionado por día:

  s3://datalake/clean/year=2026/month=03/day=15/hour=21/<ts>.json   (entrada)
  s3://datalake/parquet/year=2026/month=03/day=15/data_0.parquet    (salida)

Por qué Parquet:
  · Columnar: una consulta que solo necesita `temperature_c` no lee el resto.
  · Comprimido (zstd): ocupa una fracción del NDJSON equivalente.
  · Schema tipado: DOUBLE y TIMESTAMPTZ en el fichero, sin re-parsear texto.
  · Predicate pushdown: las estadísticas por row group permiten saltarse datos
    que no cumplen el WHERE; con las particiones year/month/day se saltan
    directorios enteros.

Es idempotente: cada ejecución borra y reescribe las particiones de día
seleccionadas, así que repetirla nunca duplica filas.

Posición en el pipeline:
  Cold path / batch layer: RustFS ``datalake/clean/`` (NDJSON, escrito por
  kafka_to_rustfs.py) → DuckDB (httpfs) → RustFS ``datalake/parquet/``.

Uso (alias ``compact`` en el devcontainer):
  python src/03_storage/compact_to_parquet.py                  # todos los días
  python src/03_storage/compact_to_parquet.py --day 2026-03-15 # un solo día
  python src/03_storage/compact_to_parquet.py --dry-run        # no escribe nada

Variables de entorno: S3_ENDPOINT (rustfs:9000), S3_ACCESS_KEY, S3_SECRET_KEY,
S3_BUCKET (datalake), S3_PATH (clean, prefijo de entrada) y PARQUET_PATH
(parquet, prefijo de salida). Mismos valores por defecto que kafka_to_rustfs.py.

Código de salida: 0 si todo va bien o no hay nada que compactar; 2 si ``--day``
no tiene formato YYYY-MM-DD.
"""

import argparse
import os
import sys
from datetime import datetime

import boto3
import duckdb
from botocore.config import Config

S3_ENDPOINT   = os.getenv("S3_ENDPOINT",   "rustfs:9000")
S3_ACCESS_KEY = os.getenv("S3_ACCESS_KEY", "admin")
S3_SECRET_KEY = os.getenv("S3_SECRET_KEY", "Ilerna_Programaci0n")
S3_BUCKET     = os.getenv("S3_BUCKET",     "datalake")
SRC_PREFIX    = os.getenv("S3_PATH",       "clean")
"""Prefijo del bucket con el NDJSON de entrada (``S3_PATH``)."""
DST_PREFIX    = os.getenv("PARQUET_PATH",  "parquet")
"""Prefijo del bucket donde se escribe el Parquet (``PARQUET_PATH``)."""

# Las columnas de partición se leen como texto para conservar el cero inicial
# del mes y del día (month=03) y que el directorio de salida sea idéntico.
HIVE_TYPES = "{'year': 'VARCHAR', 'month': 'VARCHAR', 'day': 'VARCHAR', 'hour': 'VARCHAR'}"


def source_glob(source: str, day: str | None = None) -> str:
    """Patrón de ficheros NDJSON de entrada (todo el origen o un día concreto).

    Args:
        source: Ruta base (``s3://bucket/clean`` o una ruta local).
        day: Día ``YYYY-MM-DD`` para limitar a esa partición; ``None`` = todo.

    Returns:
        Patrón glob listo para ``read_json`` de DuckDB.

    Raises:
        ValueError: Si ``day`` no tiene formato ``YYYY-MM-DD``.
    """
    if day:
        d = datetime.strptime(day, "%Y-%m-%d")
        return f"{source}/year={d:%Y}/month={d:%m}/day={d:%d}/**/*.json"
    return f"{source}/**/*.json"


def build_compact_sql(source: str, target: str, day: str | None = None) -> str:
    """SQL de la compactación. `source` y `target` pueden ser rutas S3 o locales.

    Lee el NDJSON con particionado Hive y escribe Parquet (zstd) particionado
    por year/month/day, con ficheros ``data_<i>.parquet``.

    Args:
        source: Ruta base de entrada.
        target: Ruta base de salida.
        day: Día ``YYYY-MM-DD`` opcional para compactar solo esa partición.

    Returns:
        Sentencia ``COPY (...) TO ...`` de DuckDB.
    """
    return f"""
        COPY (
            SELECT device_id,
                   temperature_c,
                   TRY_CAST(ts AS TIMESTAMPTZ) AS ts,
                   year, month, day, hour
            FROM read_json(
                '{source_glob(source, day)}',
                hive_partitioning = true,
                hive_types = {HIVE_TYPES},
                columns = {{
                    device_id:     'VARCHAR',
                    temperature_c: 'DOUBLE',
                    ts:            'VARCHAR'
                }}
            )
        ) TO '{target}' (
            FORMAT PARQUET,
            COMPRESSION zstd,
            PARTITION_BY (year, month, day),
            FILENAME_PATTERN 'data_{{i}}',
            OVERWRITE_OR_IGNORE true
        )
    """


def count_source_rows(conn, source: str, day: str | None = None) -> int:
    """Cuenta las filas del NDJSON de origen (para comparar antes/después).

    Args:
        conn: Conexión DuckDB (con acceso S3 si ``source`` es S3).
        source: Ruta base de entrada.
        day: Día ``YYYY-MM-DD`` opcional.

    Returns:
        Número de filas leídas.
    """
    return conn.execute(f"""
        SELECT COUNT(*) FROM read_json(
            '{source_glob(source, day)}',
            columns = {{device_id: 'VARCHAR', temperature_c: 'DOUBLE', ts: 'VARCHAR'}}
        )
    """).fetchone()[0]


def _connect_s3() -> duckdb.DuckDBPyConnection:
    """DuckDB con httpfs apuntando a RustFS (path-style, sin SSL)."""
    conn = duckdb.connect()
    conn.execute("INSTALL httpfs; LOAD httpfs;")
    conn.execute(f"""
        SET s3_endpoint          = '{S3_ENDPOINT}';
        SET s3_access_key_id     = '{S3_ACCESS_KEY}';
        SET s3_secret_access_key = '{S3_SECRET_KEY}';
        SET s3_use_ssl           = false;
        SET s3_url_style         = 'path';
    """)
    conn.execute("SET TimeZone = 'UTC'")
    return conn


def _boto_client():
    """Cliente boto3 S3 hacia RustFS (path-style, firma v4)."""
    return boto3.client(
        "s3",
        endpoint_url=f"http://{S3_ENDPOINT}",
        aws_access_key_id=S3_ACCESS_KEY,
        aws_secret_access_key=S3_SECRET_KEY,
        region_name="us-east-1",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def _list_objects(client, prefix: str) -> list[dict]:
    """Lista todos los objetos de ``S3_BUCKET`` bajo ``prefix`` (con paginación)."""
    objs = []
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=S3_BUCKET, Prefix=prefix):
        objs.extend(page.get("Contents", []))
    return objs


def _delete_partitions(client, day: str | None) -> int:
    """Borra el Parquet previo de las particiones a recompactar (idempotencia)."""
    prefix = f"{DST_PREFIX}/"
    if day:
        d = datetime.strptime(day, "%Y-%m-%d")
        prefix += f"year={d:%Y}/month={d:%m}/day={d:%d}/"
    keys = [o["Key"] for o in _list_objects(client, prefix)]
    for i in range(0, len(keys), 1000):
        client.delete_objects(
            Bucket=S3_BUCKET,
            Delete={"Objects": [{"Key": k} for k in keys[i:i + 1000]]},
        )
    return len(keys)


def _fmt(n: int) -> str:
    """Formatea un tamaño en bytes como KiB o MiB."""
    return f"{n / 1024:,.1f} KiB" if n < 1024 * 1024 else f"{n / 1024 / 1024:,.2f} MiB"


def main() -> int:
    """Punto de entrada CLI: compacta ``clean/`` (NDJSON) a ``parquet/`` e informa del ahorro.

    Opciones: ``--day YYYY-MM-DD`` y ``--dry-run``. Antes de escribir borra el
    Parquet previo de las particiones afectadas (idempotente).

    Returns:
        Código de salida: 0 correcto / nada que hacer, 2 si ``--day`` es inválido.
    """
    ap = argparse.ArgumentParser(description="Compacta NDJSON (clean/) a Parquet (parquet/)")
    ap.add_argument("--day", help="Solo ese día (YYYY-MM-DD). Por defecto, todos.")
    ap.add_argument("--dry-run", action="store_true", help="Muestra qué se haría sin escribir")
    args = ap.parse_args()

    if args.day:
        try:
            datetime.strptime(args.day, "%Y-%m-%d")
        except ValueError:
            print("--day debe tener formato YYYY-MM-DD")
            return 2

    client = _boto_client()
    src_prefix = f"{SRC_PREFIX}/"
    if args.day:
        d = datetime.strptime(args.day, "%Y-%m-%d")
        src_prefix += f"year={d:%Y}/month={d:%m}/day={d:%d}/"
    src_objs = [o for o in _list_objects(client, src_prefix) if o["Key"].endswith(".json")]
    if not src_objs:
        print(f"No hay ficheros NDJSON en s3://{S3_BUCKET}/{src_prefix}. Nada que compactar.")
        return 0

    conn = _connect_s3()
    source = f"s3://{S3_BUCKET}/{SRC_PREFIX}"
    target = f"s3://{S3_BUCKET}/{DST_PREFIX}"
    rows = count_source_rows(conn, source, args.day)
    before = sum(o["Size"] for o in src_objs)
    print(f"Origen : {len(src_objs)} ficheros NDJSON, {rows:,} filas, {_fmt(before)}")

    if args.dry_run:
        print(f"[dry-run] Se escribiría Parquet (zstd) en {target}/year=/month=/day=/. Sin cambios.")
        return 0

    borrados = _delete_partitions(client, args.day)
    conn.execute(build_compact_sql(source, target, args.day))

    dst_prefix = f"{DST_PREFIX}/"
    if args.day:
        dst_prefix += f"year={d:%Y}/month={d:%m}/day={d:%d}/"
    dst_objs = [o for o in _list_objects(client, dst_prefix) if o["Key"].endswith(".parquet")]
    after = sum(o["Size"] for o in dst_objs)
    print(f"Destino: {len(dst_objs)} ficheros Parquet, {_fmt(after)} (reemplazados {borrados} objetos previos)")
    if after:
        print(f"Compresión: {before / after:.1f}x menos espacio ({_fmt(before)} -> {_fmt(after)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
