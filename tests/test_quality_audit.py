"""Tests de quality_audit.py con Parquet local (carpetas Hive en tmp_path)."""

import importlib.util
import os

import duckdb
import pytest

_RUTA = os.path.join(os.path.dirname(__file__), "..", "src", "03_storage", "quality_audit.py")
_spec = importlib.util.spec_from_file_location("quality_audit", _RUTA)
qa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(qa)


@pytest.fixture()
def glob(tmp_path):
    """Parquet local con: hueco de 5 min en M1, duplicado exacto en M2, 999 °C y ts nulo en M3."""
    carpeta = tmp_path / "year=2026" / "month=03" / "day=15"
    carpeta.mkdir(parents=True)
    conn = duckdb.connect()
    conn.execute("SET TimeZone = 'UTC'")
    conn.execute(f"""
        COPY (
            SELECT * FROM (VALUES
                ('M1', 20.0, TIMESTAMPTZ '2026-03-15 10:00:00+00'),
                ('M1', 20.5, TIMESTAMPTZ '2026-03-15 10:01:00+00'),
                ('M1', 21.0, TIMESTAMPTZ '2026-03-15 10:06:00+00'),
                ('M2', 22.0, TIMESTAMPTZ '2026-03-15 10:00:00+00'),
                ('M2', 22.0, TIMESTAMPTZ '2026-03-15 10:00:00+00'),
                ('M2', 22.5, TIMESTAMPTZ '2026-03-15 10:01:00+00'),
                ('M3', 20.0, TIMESTAMPTZ '2026-03-15 10:00:00+00'),
                ('M3', 999.0, TIMESTAMPTZ '2026-03-15 10:01:00+00'),
                ('M3', 21.0, NULL::TIMESTAMPTZ)
            ) t(device_id, temperature_c, ts)
        ) TO '{(carpeta / "data_0.parquet").as_posix()}' (FORMAT PARQUET)
    """)
    conn.close()
    return (tmp_path / "**" / "*.parquet").as_posix()


def test_huecos_detecta_solo_el_de_cinco_minutos(glob):
    res = qa.run_audit(glob, gap_seconds=120)
    h = res["huecos"]
    assert len(h) == 1
    assert h.iloc[0]["device_id"] == "M1"
    assert h.iloc[0]["duracion_s"] == 300.0


def test_umbral_alto_no_encuentra_huecos(glob):
    assert qa.run_audit(glob, gap_seconds=600)["huecos"].empty


def test_duplicados_residuales(glob):
    d = qa.run_audit(glob)["duplicados"].iloc[0]
    assert d["filas"] == 9
    assert d["dup_device_ts"] == 1
    assert d["dup_device_ts_temp"] == 1


def test_invalidos_fuera_de_rango_y_ts_nulo(glob):
    inv = qa.run_audit(glob)["invalidos"]
    assert sorted(inv["problema"]) == ["fuera_de_rango", "ts_nulo"]
    fuera = inv[inv["problema"] == "fuera_de_rango"].iloc[0]
    assert fuera["device_id"] == "M3" and fuera["temperature_c"] == 999.0
    assert inv[inv["problema"] == "ts_nulo"].iloc[0]["device_id"] == "M3"


def test_resumen_y_cobertura(glob):
    r = qa.run_audit(glob)["resumen"].set_index("device_id")
    assert r.loc["M1", "filas"] == 3
    assert r.loc["M1", "minutos_con_datos"] == 3
    assert r.loc["M1", "minutos_rango"] == 7
    assert r.loc["M1", "cobertura_pct"] == pytest.approx(42.9)
    assert r.loc["M2", "cobertura_pct"] == 100.0
    assert r.loc["M3", "filas"] == 2  # la fila con ts nulo no cuenta


def test_limites_y_glob():
    assert qa.temp_limits_c() == (-50.0, 200.0)
    assert qa.source_glob("parquet", "2026-03-05").endswith("/year=2026/month=03/day=05/**/*.parquet")
    with pytest.raises(ValueError):
        qa.source_glob("otro")
    with pytest.raises(ValueError):
        qa.source_glob("parquet", "15/03/2026")


def test_sin_ficheros_lanza_error_duckdb(tmp_path):
    with pytest.raises(duckdb.Error):
        qa.run_audit((tmp_path / "**" / "*.parquet").as_posix())
