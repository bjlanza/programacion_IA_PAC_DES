"""
list_datalake.py — Lista el contenido del bucket S3 (RustFS) sin necesitar la consola web.

Útil en Codespaces, donde el login de la consola puede fallar tras el proxy de puertos.

Uso (desde el workspace, con el pipeline levantado):
  python tests/list_datalake.py                 # 20 objetos más recientes + resumen por hora
  python tests/list_datalake.py --limit 50      # más objetos
  python tests/list_datalake.py --prefix clean/year=2026/   # filtrar por prefijo
  python tests/list_datalake.py --preview       # además muestra las primeras líneas del objeto más reciente

Variables: S3_ENDPOINT (rustfs:9000), S3_ACCESS_KEY, S3_SECRET_KEY, S3_BUCKET (datalake)
"""

import argparse
import os
import re
import sys
from collections import Counter

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ENDPOINT = os.getenv("S3_ENDPOINT", "rustfs:9000")
ACCESS = os.getenv("S3_ACCESS_KEY", "admin")
SECRET = os.getenv("S3_SECRET_KEY", "Ilerna_Programaci0n")
BUCKET = os.getenv("S3_BUCKET", "datalake")

PARTITION = re.compile(r"(year=\d+/month=\d+/day=\d+/hour=\d+)")


def human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


def main() -> int:
    ap = argparse.ArgumentParser(description="Lista el contenido del bucket S3 (RustFS)")
    ap.add_argument("--prefix", default="", help="prefijo a listar (por defecto, todo el bucket)")
    ap.add_argument("--limit", type=int, default=20, help="nº de objetos más recientes a mostrar")
    ap.add_argument("--preview", action="store_true", help="muestra las primeras líneas del objeto más reciente")
    ap.add_argument("--lines", type=int, default=3, help="líneas a mostrar con --preview")
    args = ap.parse_args()

    try:
        import boto3
        from botocore.config import Config
        from botocore.exceptions import ClientError
    except ImportError:
        print("Falta el cliente S3: pip install boto3")
        return 1

    client = boto3.client(
        "s3",
        endpoint_url=f"http://{ENDPOINT}",
        aws_access_key_id=ACCESS,
        aws_secret_access_key=SECRET,
        region_name="us-east-1",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )
    try:
        try:
            client.head_bucket(Bucket=BUCKET)
        except ClientError:
            existing = [b["Name"] for b in client.list_buckets()["Buckets"]]
            print(f"El bucket '{BUCKET}' no existe. Buckets disponibles: {existing or 'ninguno'}")
            print("¿Has ejecutado `source .devcontainer/init_pipeline.sh`?")
            return 1
        objs = []
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=BUCKET, Prefix=args.prefix):
            objs.extend(page.get("Contents", []))
    except Exception as e:
        print(f"No se pudo consultar {ENDPOINT}: {type(e).__name__}: {e}")
        return 1

    files = [o for o in objs if not o["Key"].endswith("/")]
    print(f"\nBucket '{BUCKET}' en {ENDPOINT}" + (f"  (prefijo '{args.prefix}')" if args.prefix else ""))
    if not files:
        print("  Sin objetos todavía. kafka_to_rustfs.py escribe cada 60 s: ¿están corriendo `bridge` y `sim`?")
        return 0

    files.sort(key=lambda o: o["LastModified"], reverse=True)
    total = sum(o["Size"] for o in files)
    print(f"  {len(files)} objeto(s), {human(total)} en total\n")

    print(f"  Últimos {min(args.limit, len(files))} objetos:")
    print(f"  {'Modificado (UTC)':<20} {'Tamaño':>9}  Objeto")
    for o in files[: args.limit]:
        print(f"  {o['LastModified'].strftime('%Y-%m-%d %H:%M:%S'):<20} {human(o['Size']):>9}  {o['Key']}")

    parts = Counter()
    for o in files:
        m = PARTITION.search(o["Key"])
        parts[m.group(1) if m else "(sin partición)"] += 1
    print("\n  Archivos por partición horaria:")
    for part, n in sorted(parts.items()):
        print(f"    {part}  →  {n}")

    if args.preview:
        newest = files[0]
        print(f"\n  Primeras {args.lines} líneas de {newest['Key']}:")
        resp = client.get_object(Bucket=BUCKET, Key=newest["Key"])
        data = resp["Body"].read(8192).decode("utf-8", errors="replace")
        for line in data.splitlines()[: args.lines]:
            print(f"    {line[:200]}")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
