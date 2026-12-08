"""
test_compaction.py — Prueba la compactación NDJSON -> Parquet sin S3.

Usa rutas locales (tmp_path) con el mismo SQL que compact_to_parquet.py.

    python -m pytest tests/test_compaction.py -v
"""
import importlib.util
import json
import os

import duckdb
import pytest

_RUTA = os.path.join(os.path.dirname(__file__), "..", "src", "03_storage", "compact_to_parquet.py")
_spec = importlib.util.spec_from_file_location("compact_to_parquet", _RUTA)
compact = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(compact)

# (día, hora, nº de filas)
PARTICIONES = [("15", "21", 3), ("15", "22", 2), ("16", "08", 4)]


@pytest.fixture
def lago(tmp_path):
    """Crea clean/year=2026/month=03/day=DD/hour=HH/*.json y devuelve (origen, destino)."""
    origen = tmp_path / "clean"
    for dia, hora, n in PARTICIONES:
        d = origen / "year=2026" / "month=03" / f"day={dia}" / f"hour={hora}"
        d.mkdir(parents=True)
        lineas = [
            json.dumps({"device_id": f"M{i}", "temperature_c": 20.5 + i,
                        "ts": f"2026-03-{dia}T{hora}:00:0{i}Z", "extra": "ignorado"})
            for i in range(n)
        ]
        (d / "a.json").write_text("\n".join(lineas), encoding="utf-8")
    return origen.as_posix(), (tmp_path / "parquet").as_posix()


def _leer(destino):
    return duckdb.connect().sql(
        f"SELECT * FROM read_parquet('{destino}/**/*.parquet', hive_partitioning = true,"
        " hive_types = {'year': 'VARCHAR', 'month': 'VARCHAR', 'day': 'VARCHAR'})"
    )


def test_conserva_filas_y_tipos(lago):
    origen, destino = lago
    conn = duckdb.connect()
    conn.execute("SET TimeZone = 'UTC'")
    conn.execute(compact.build_compact_sql(origen, destino))
    assert compact.count_source_rows(conn, origen) == sum(p[2] for p in PARTICIONES)

    rel = _leer(destino)
    tipos = {c: str(t) for c, t in zip(rel.columns, rel.types)}
    assert tipos["device_id"] == "VARCHAR"
    assert tipos["temperature_c"] == "DOUBLE"
    assert "TIME ZONE" in tipos["ts"]
    assert len(rel.fetchall()) == sum(p[2] for p in PARTICIONES)


def test_crea_particiones_por_dia(lago, tmp_path):
    origen, destino = lago
    duckdb.connect().execute(compact.build_compact_sql(origen, destino))
    dias = sorted(p.name for p in (tmp_path / "parquet" / "year=2026" / "month=03").iterdir())
    assert dias == ["day=15", "day=16"]


def test_un_solo_dia(lago, tmp_path):
    origen, destino = lago
    duckdb.connect().execute(compact.build_compact_sql(origen, destino, day="2026-03-16"))
    assert len(_leer(destino).fetchall()) == 4
    assert not (tmp_path / "parquet" / "year=2026" / "month=03" / "day=15").exists()


def test_idempotente(lago):
    origen, destino = lago
    conn = duckdb.connect()
    sql = compact.build_compact_sql(origen, destino)
    conn.execute(sql)
    conn.execute(sql)
    assert len(_leer(destino).fetchall()) == sum(p[2] for p in PARTICIONES)


def test_dia_invalido():
    with pytest.raises(ValueError):
        compact.source_glob("clean", "15-03-2026")
