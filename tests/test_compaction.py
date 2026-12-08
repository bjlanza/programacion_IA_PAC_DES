"""
test_compaction.py — Prueba la compactación NDJSON -> Parquet sin S3.

Usa rutas locales (tmp_path) con el mismo SQL que compact_to_parquet.py.

    python -m pytest tests/test_compaction.py -v
"""
import importlib.util
import json
import os
from datetime import date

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


def test_distinct_en_el_sql(lago):
    origen, destino = lago
    assert "SELECT DISTINCT" in compact.build_compact_sql(origen, destino)


def test_elimina_duplicados(lago, tmp_path):
    origen, destino = lago
    d = tmp_path / "clean" / "year=2026" / "month=03" / "day=15" / "hour=21"
    # Réplica exacta del fichero a.json (como tras un reenvío AT_LEAST_ONCE)
    (d / "b.json").write_text((d / "a.json").read_text(encoding="utf-8"), encoding="utf-8")
    conn = duckdb.connect()
    conn.execute("SET TimeZone = 'UTC'")
    total = sum(p[2] for p in PARTICIONES)
    assert compact.count_source_rows(conn, origen) == total + 3
    assert compact.count_distinct_rows(conn, origen) == total
    conn.execute(compact.build_compact_sql(origen, destino))
    assert len(_leer(destino).fetchall()) == total


def test_staging_a_clave_final():
    k = "parquet/_staging/r1/year=2026/month=03/day=15/data_0.parquet"
    assert (compact.staging_to_final_key(k, "parquet/_staging/r1", "parquet")
            == "parquet/year=2026/month=03/day=15/data_0.parquet")
    assert (compact.staging_to_final_key(k, "parquet/_staging/r1/", "parquet/")
            == "parquet/year=2026/month=03/day=15/data_0.parquet")


def test_staging_clave_ajena():
    with pytest.raises(ValueError):
        compact.staging_to_final_key("parquet/year=2026/x.parquet", "parquet/_staging/r1", "parquet")


# ── Poda de NDJSON antiguos (--prune-older-than) ─────────────

def _clave(y, m, d, nombre="a.json"):
    return f"clean/year={y}/month={m:02d}/day={d:02d}/hour=10/{nombre}"


def test_poda_solo_antiguos_y_compactados():
    hoy = date(2026, 3, 20)
    keys = [_clave(2026, 3, 1), _clave(2026, 3, 2), _clave(2026, 3, 15), _clave(2026, 3, 1, "b.json")]
    compactados = {date(2026, 3, 1), date(2026, 3, 15)}
    # Mar-02 es antiguo pero no está compactado: se conserva. Mar-15 es reciente (5 días).
    assert compact.keys_to_prune(keys, hoy, 10, compactados) == [keys[0], keys[3]]


def test_poda_limite_estricto():
    hoy = date(2026, 3, 20)
    k = _clave(2026, 3, 10)  # exactamente 10 días: no es "más antiguo" que 10
    assert compact.keys_to_prune([k], hoy, 10, {date(2026, 3, 10)}) == []
    assert compact.keys_to_prune([k], hoy, 9, {date(2026, 3, 10)}) == [k]


def test_poda_ignora_claves_sin_particion_o_no_json():
    hoy = date(2026, 3, 20)
    keys = ["clean/suelto.json", "clean/year=2026/month=13/day=40/x.json", _clave(2026, 1, 1, "x.tmp")]
    assert compact.keys_to_prune(keys, hoy, 1, {date(2026, 1, 1)}) == []


def test_poda_sin_compactados_no_borra_nada():
    assert compact.keys_to_prune([_clave(2020, 1, 1)], date(2026, 3, 20), 0, set()) == []
