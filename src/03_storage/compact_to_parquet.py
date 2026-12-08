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

Es idempotente: cada ejecución reemplaza las particiones de día seleccionadas,
así que repetirla nunca duplica filas. Además deduplica (SELECT DISTINCT) los
duplicados de los sinks AT_LEAST_ONCE y escribe de forma segura: primero a
``_staging/parquet/<run>/`` (fuera de ``parquet/``), verifica y solo entonces sustituye el Parquet previo.

Posición en el pipeline:
  Cold path / batch layer: RustFS ``datalake/clean/`` (NDJSON, escrito por
  kafka_to_rustfs.py) → DuckDB (httpfs) → RustFS ``datalake/parquet/``.

Uso (alias ``compact`` en el devcontainer):
  python src/03_storage/compact_to_parquet.py                  # todos los días
  python src/03_storage/compact_to_parquet.py --day 2026-03-15 # un solo día
  python src/03_storage/compact_to_parquet.py --dry-run        # no escribe nada
  python src/03_storage/compact_to_parquet.py --prune-older-than 30  # tras compactar, borra NDJSON de >30 días

Poda opcional (``--prune-older-than DAYS``, desactivada por defecto): solo tras una
compactación CORRECTA borra los NDJSON de ``clean/`` cuyo día (year/month/day de la
clave) tenga más de DAYS días Y ya tenga Parquet en ``parquet/``. Nunca borra un día
sin compactar. Con ``--dry-run`` solo muestra qué borraría.

Variables de entorno: S3_ENDPOINT (rustfs:9000), S3_ACCESS_KEY, S3_SECRET_KEY,
S3_BUCKET (datalake), S3_PATH (clean, prefijo de entrada) y PARQUET_PATH
(parquet, prefijo de salida). Mismos valores por defecto que kafka_to_rustfs.py.

Código de salida: 0 si todo va bien o no hay nada que compactar; 1 si falla la
escritura (el Parquet anterior queda intacto); 2 si ``--day`` no tiene formato
YYYY-MM-DD o ``--prune-older-than`` es negativo.
"""

import argparse
import os
import re
import sys
import uuid
from datetime import date, datetime, timedelta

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
STAGING_DIR   = "_staging"
"""Subcarpeta de ``PARQUET_PATH`` donde se escribe primero cada ejecución."""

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


def _select_sql(source: str, day: str | None = None) -> str:
    """SELECT DISTINCT común a la compactación y al recuento posterior.

    El DISTINCT elimina duplicados exactos (mismo dispositivo, temperatura, ts y
    partición). Los hay porque los sinks de Flink son AT_LEAST_ONCE y porque el
    escritor puede reenviar un lote tras reanudar desde un checkpoint.
    """
    return f"""
            SELECT DISTINCT
                   device_id,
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
    """


def build_compact_sql(source: str, target: str, day: str | None = None) -> str:
    """SQL de la compactación. `source` y `target` pueden ser rutas S3 o locales.

    Lee el NDJSON con particionado Hive, elimina duplicados exactos (``SELECT
    DISTINCT``) y escribe Parquet (zstd) particionado por year/month/day, con
    ficheros ``data_<i>.parquet``.

    Args:
        source: Ruta base de entrada.
        target: Ruta base de salida.
        day: Día ``YYYY-MM-DD`` opcional para compactar solo esa partición.

    Returns:
        Sentencia ``COPY (...) TO ...`` de DuckDB.
    """
    return f"""
        COPY ({_select_sql(source, day)}) TO '{target}' (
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
        Número de filas leídas (con duplicados).
    """
    return conn.execute(f"""
        SELECT COUNT(*) FROM read_json(
            '{source_glob(source, day)}',
            columns = {{device_id: 'VARCHAR', temperature_c: 'DOUBLE', ts: 'VARCHAR'}}
        )
    """).fetchone()[0]


def count_distinct_rows(conn, source: str, day: str | None = None) -> int:
    """Cuenta las filas únicas que escribirá la compactación (tras el DISTINCT).

    Args:
        conn: Conexión DuckDB.
        source: Ruta base de entrada.
        day: Día ``YYYY-MM-DD`` opcional.

    Returns:
        Número de filas distintas.
    """
    return conn.execute(f"SELECT COUNT(*) FROM ({_select_sql(source, day)})").fetchone()[0]


def staging_to_final_key(key: str, staging_prefix: str, dst_prefix: str) -> str:
    """Convierte la clave de un objeto en staging en su clave definitiva.

    Args:
        key: Clave en staging, p. ej. ``parquet/_staging/r1/year=2026/month=03/day=15/data_0.parquet``.
        staging_prefix: Prefijo de la ejecución, p. ej. ``parquet/_staging/r1``.
        dst_prefix: Prefijo final, p. ej. ``parquet``.

    Returns:
        Clave final, p. ej. ``parquet/year=2026/month=03/day=15/data_0.parquet``.

    Raises:
        ValueError: Si ``key`` no está bajo ``staging_prefix``.
    """
    inicio = staging_prefix.rstrip("/") + "/"
    if not key.startswith(inicio):
        raise ValueError(f"{key!r} no está bajo {inicio!r}")
    return f"{dst_prefix.rstrip('/')}/{key[len(inicio):]}"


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


def _delete_keys(client, keys: list[str]) -> None:
    """Borra objetos de ``S3_BUCKET`` por lotes de 1000."""
    for i in range(0, len(keys), 1000):
        client.delete_objects(
            Bucket=S3_BUCKET,
            Delete={"Objects": [{"Key": k} for k in keys[i:i + 1000]]},
        )


def _delete_partitions(client, day: str | None) -> int:
    """Borra el Parquet previo de las particiones a recompactar (idempotencia).

    Nunca toca ``<DST_PREFIX>/_staging/`` (ejecuciones en curso).
    """
    prefix = f"{DST_PREFIX}/"
    if day:
        d = datetime.strptime(day, "%Y-%m-%d")
        prefix += f"year={d:%Y}/month={d:%m}/day={d:%d}/"
    staging = f"{DST_PREFIX}/{STAGING_DIR}/"
    keys = [o["Key"] for o in _list_objects(client, prefix) if not o["Key"].startswith(staging)]
    _delete_keys(client, keys)
    return len(keys)


def _publish_staging(client, staging_prefix: str, staged: list[str], day: str | None) -> int:
    """Sustituye el Parquet final por el de staging (copy + delete) y limpia staging.

    Args:
        client: Cliente boto3.
        staging_prefix: Prefijo de la ejecución en staging.
        staged: Claves ``.parquet`` ya verificadas en staging.
        day: Día afectado o ``None`` para todos.

    Returns:
        Número de objetos previos reemplazados.
    """
    borrados = _delete_partitions(client, day)
    for key in staged:
        client.copy_object(
            Bucket=S3_BUCKET,
            Key=staging_to_final_key(key, staging_prefix, DST_PREFIX),
            CopySource={"Bucket": S3_BUCKET, "Key": key},
        )
    _cleanup_staging(client, staging_prefix)
    return borrados


def _cleanup_staging(client, staging_prefix: str) -> None:
    """Borra todo lo que haya bajo el prefijo de staging de esta ejecución."""
    _delete_keys(client, [o["Key"] for o in _list_objects(client, staging_prefix + "/")])


_DAY_RE = re.compile(r"year=(\d{4})/month=(\d{2})/day=(\d{2})/")


def key_day(key: str) -> date | None:
    """Día de la partición Hive (year/month/day) de una clave, o ``None`` si no la tiene."""
    m = _DAY_RE.search(key)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def keys_to_prune(keys: list[str], today: date, days: int, compacted_days: set[date]) -> list[str]:
    """Claves NDJSON a borrar: día anterior a ``today - days`` Y ya compactado.

    Función pura. Nunca incluye claves sin partición de día reconocible ni de un
    día que no esté en ``compacted_days``.

    Args:
        keys: Claves de ``clean/`` (solo se consideran las ``.json``).
        today: Fecha de referencia (hoy).
        days: Antigüedad mínima en días (el día debe ser estrictamente anterior a ``today - days``).
        compacted_days: Días que ya tienen Parquet en ``parquet/``.

    Returns:
        Claves a borrar, en el orden de entrada.
    """
    limite = today - timedelta(days=days)
    out = []
    for k in keys:
        d = key_day(k)
        if k.endswith(".json") and d is not None and d < limite and d in compacted_days:
            out.append(k)
    return out


def _fmt(n: int) -> str:
    """Formatea un tamaño en bytes como KiB o MiB."""
    return f"{n / 1024:,.1f} KiB" if n < 1024 * 1024 else f"{n / 1024 / 1024:,.2f} MiB"


def _prune(client, days: int, dry_run: bool) -> int:
    """Borra (o lista, con ``dry_run``) los NDJSON antiguos cuyo día ya está en Parquet.

    Args:
        client: Cliente boto3.
        days: Antigüedad mínima en días.
        dry_run: Si es ``True`` solo imprime lo que borraría.

    Returns:
        Número de objetos borrados (o que se borrarían).
    """
    staging_root = f"{DST_PREFIX}/{STAGING_DIR}/"
    compactados = {key_day(o["Key"]) for o in _list_objects(client, f"{DST_PREFIX}/")
                   if o["Key"].endswith(".parquet") and not o["Key"].startswith(staging_root)}
    compactados.discard(None)
    claves = [o["Key"] for o in _list_objects(client, f"{SRC_PREFIX}/")]
    borrar = keys_to_prune(claves, date.today(), days, compactados)
    dias = sorted({key_day(k) for k in borrar})
    accion = "[dry-run] Se borrarían" if dry_run else "Borrados"
    print(f"Poda   : {accion} {len(borrar)} NDJSON de {len(dias)} días con más de {days} días y ya compactados"
          + (f" ({dias[0]} .. {dias[-1]})" if dias else ""))
    if dry_run:
        for k in borrar[:20]:
            print(f"         - {k}")
        if len(borrar) > 20:
            print(f"         ... y {len(borrar) - 20} más")
    else:
        _delete_keys(client, borrar)
    return len(borrar)


def main() -> int:
    """Punto de entrada CLI: compacta ``clean/`` (NDJSON) a ``parquet/`` e informa del ahorro.

    Opciones: ``--day YYYY-MM-DD`` y ``--dry-run``. Escribe en staging, verifica
    y después reemplaza el Parquet previo de las particiones afectadas.

    Returns:
        Código de salida: 0 correcto / nada que hacer, 1 si falla la escritura, 2 si ``--day`` es inválido.
    """
    ap = argparse.ArgumentParser(description="Compacta NDJSON (clean/) a Parquet (parquet/)")
    ap.add_argument("--day", help="Solo ese día (YYYY-MM-DD). Por defecto, todos.")
    ap.add_argument("--dry-run", action="store_true", help="Muestra qué se haría sin escribir")
    ap.add_argument("--prune-older-than", type=int, default=None, metavar="DAYS",
                    help="Tras compactar con éxito, borra los NDJSON de clean/ con más de DAYS días "
                         "cuyo día ya tenga Parquet (por defecto desactivado)")
    args = ap.parse_args()

    if args.day:
        try:
            datetime.strptime(args.day, "%Y-%m-%d")
        except ValueError:
            print("--day debe tener formato YYYY-MM-DD")
            return 2

    if args.prune_older_than is not None and args.prune_older_than < 0:
        print("--prune-older-than debe ser >= 0")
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
    unicas = count_distinct_rows(conn, source, args.day)
    before = sum(o["Size"] for o in src_objs)
    print(f"Origen : {len(src_objs)} ficheros NDJSON, {rows:,} filas, {_fmt(before)}")
    print(f"Dedup  : {rows:,} -> {unicas:,} filas ({rows - unicas:,} duplicados eliminados)")

    if args.dry_run:
        print(f"[dry-run] Se escribiría Parquet (zstd) en {target}/year=/month=/day=/. Sin cambios.")
        if args.prune_older_than is not None:
            _prune(client, args.prune_older_than, dry_run=True)
        return 0

    # Escritura segura: primero a staging, se verifica y solo entonces se
    # reemplaza el Parquet anterior. Si algo falla, lo antiguo sigue intacto.
    # Staging FUERA de parquet/: así las lecturas de parquet/**/*.parquet (UI,
    # notebooks) nunca ven ficheros a medio publicar.
    staging_prefix = f"{STAGING_DIR}/{DST_PREFIX}/{uuid.uuid4().hex[:12]}"
    try:
        conn.execute(build_compact_sql(source, f"s3://{S3_BUCKET}/{staging_prefix}", args.day))
        staged = [o["Key"] for o in _list_objects(client, staging_prefix + "/")
                  if o["Key"].endswith(".parquet")]
        if unicas and not staged:
            raise RuntimeError("La compactación no ha generado ficheros Parquet")
        escritas = conn.execute(
            f"SELECT COUNT(*) FROM read_parquet('s3://{S3_BUCKET}/{staging_prefix}/**/*.parquet')"
        ).fetchone()[0] if staged else 0
        if escritas != unicas:
            raise RuntimeError(f"Verificación fallida: {escritas:,} filas en staging, esperadas {unicas:,}")
        borrados = _publish_staging(client, staging_prefix, staged, args.day)
    except Exception as e:
        _cleanup_staging(client, staging_prefix)
        print(f"ERROR: {e}. Se descarta staging; el Parquet anterior queda intacto.")
        return 1

    dst_prefix = f"{DST_PREFIX}/"
    if args.day:
        dst_prefix += f"year={d:%Y}/month={d:%m}/day={d:%d}/"
    staging_root = f"{DST_PREFIX}/{STAGING_DIR}/"
    dst_objs = [o for o in _list_objects(client, dst_prefix)
                if o["Key"].endswith(".parquet") and not o["Key"].startswith(staging_root)]
    after = sum(o["Size"] for o in dst_objs)
    print(f"Destino: {len(dst_objs)} ficheros Parquet, {_fmt(after)} (reemplazados {borrados} objetos previos)")
    if after:
        print(f"Compresión: {before / after:.1f}x menos espacio ({_fmt(before)} -> {_fmt(after)})")
    if args.prune_older_than is not None:
        _prune(client, args.prune_older_than, dry_run=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
