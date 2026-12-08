"""Pestaña 🗄️ Lambda Query: InfluxDB (hot) + RustFS (cold) vía DuckDB.

Vista del dashboard Streamlit (src/05_ui/app.py), bajo demanda (botón). Une la
capa rápida (medias de 1 min en InfluxDB) con la capa histórica (NDJSON o Parquet
en RustFS) mediante una query federada ``UNION ALL`` de DuckDB, y muestra la
proporción hot/cold, una gráfica unificada, estadísticas por fuente/máquina y el
desglose por partición.

Datos: ``datasources.query_history``, ``query_cold_path``, ``query_cold_parquet``
y ``query_lambda_federated``. El Parquet requiere haber ejecutado el alias ``compact`` o el botón de compactación.
"""

import importlib.util
import time
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from settings import (
    ALERT_THRESHOLD,
)
from datasources import (
    query_history,
    query_cold_path,
    query_cold_parquet,
    query_lambda_federated,
    run_compaction,
    LAMBDA_ROW_LIMIT,
)


def _load_audit():
    """Carga ``src/03_storage/quality_audit.py`` por ruta (la carpeta empieza por dígito)."""
    ruta = Path(__file__).resolve().parents[2] / "03_storage" / "quality_audit.py"
    spec = importlib.util.spec_from_file_location("quality_audit", ruta)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _render_audit(gap_seconds: int) -> None:
    """Ejecuta la auditoría en proceso y muestra las cuatro tablas (tolerante a Parquet ausente)."""
    try:
        audit = _load_audit()
        with st.spinner("Auditando el Parquet..."):
            res = audit.run_audit(audit.source_glob("parquet"), gap_seconds)
    except duckdb.IOException:
        st.info("Aún no hay Parquet: compacta primero (botón «Compactar a Parquet ahora» o alias `compact`).")
        return
    except Exception as e:
        st.warning(f"No se pudo auditar el Parquet (¿RustFS arriba y Parquet compactado?): {e}")
        return
    titulos = {
        "huecos": f"Huecos mayores de {gap_seconds} s (top {audit.TOP_N})",
        "duplicados": "Duplicados residuales",
        "invalidos": "Temperatura fuera de rango o ts nulo",
        "resumen": "Resumen por dispositivo",
    }
    for clave, titulo in titulos.items():
        st.markdown(f"**{titulo}**")
        df = res[clave]
        if df.empty:
            st.success("Sin hallazgos.")
        else:
            st.dataframe(df, width='stretch', hide_index=True)


def render() -> None:
    """Dibuja la pestaña y, al pulsar el botón, ejecuta y representa la query federada Lambda."""
    st.subheader("🗄️ Arquitectura Lambda — Query Federada con DuckDB")
    st.markdown("""
    **Concepto:** Los datos fluyen por dos caminos paralelos:

    | Path | Tecnología | Latencia | Uso |
    |------|-----------|----------|-----|
    | **Hot** (tiempo real) | Flink → InfluxDB | segundos | Alertas, monitorización |
    | **Cold** (histórico) | `kafka_to_rustfs.py` → RustFS (NDJSON) | minutos | Análisis mensual, ML |

    **DuckDB** actúa como capa de consulta unificada: hace `UNION ALL` de ambas fuentes
    en memoria sin mover datos, gracias a la extensión `httpfs` para S3.
    """)
    st.caption(
        "Hot = medias de 1 min por máquina (InfluxDB, escritas por Flink). "
        "Cold = lecturas individuales (NDJSON en RustFS, escritas por kafka_to_rustfs.py). "
        f"Cada fuente se limita a sus últimas {LAMBDA_ROW_LIMIT:,} filas."
    )

    col1, col2, col3 = st.columns(3)
    with col1:
        hist_range_l = st.slider("Datos InfluxDB (min)", 5, 480, 60, key="lambda_range")
    with col2:
        formato = st.radio("Formato cold path", ["NDJSON", "Parquet"], horizontal=True, key="lambda_fmt")
    with col3:
        run_lambda = st.button("🔗 Ejecutar Query Federada")

    st.caption(
        "NDJSON = ficheros de texto que escribe el streaming (un fichero por minuto). "
        "Parquet = capa batch: columnar, comprimido y tipado; se genera con el alias `compact` o con el "
        "botón de abajo, así que está vacío hasta ejecutarlo. InfluxDB conserva solo los últimos días "
        "(INFLUX_RETENTION, 7d por defecto): el histórico largo vive en RustFS."
    )

    with st.expander("📦 Compactar a Parquet ahora", expanded=False):
        st.caption("Ejecuta `compact_to_parquet.py` (NDJSON clean/ → Parquet con deduplicación).")
        k1, k2, k3 = st.columns(3)
        with k1:
            solo_dia = st.checkbox("Solo un día", key="compact_use_day")
            dia = st.date_input("Día (--day)", value=date.today(), key="compact_day", disabled=not solo_dia)
        with k2:
            dry = st.checkbox("Solo simular (--dry-run)", key="compact_dry")
        with k3:
            run_compact = st.button("📦 Compactar a Parquet ahora", key="compact_run")
        if run_compact:
            with st.spinner("Compactando NDJSON → Parquet (hasta 5 min)..."):
                rc, salida = run_compaction(dia.strftime("%Y-%m-%d") if solo_dia else None, dry)
            st.code(salida or "(sin salida)", language="text")
            if rc == 0:
                st.success("Simulación completada." if dry else "Compactación completada.")
                if not dry:
                    query_cold_parquet.clear()
            elif rc == 1:
                st.error("La escritura falló (código 1). El Parquet anterior sigue intacto.")
            else:
                st.error(f"La compactación terminó con error (código {rc}).")

    with st.expander("Auditoría de calidad del Parquet", expanded=False):
        st.caption("Huecos, duplicados residuales, temperaturas fuera de rango y cobertura por dispositivo "
                   "(`quality_audit.py`, DuckDB sobre el Parquet de RustFS).")
        a1, a2 = st.columns(2)
        with a1:
            gap_s = st.number_input("Umbral de hueco (s)", min_value=1, max_value=86400, value=120,
                                    step=10, key="audit_gap")
        with a2:
            run_audit_btn = st.button("Ejecutar auditoría", key="audit_run")
        if run_audit_btn:
            _render_audit(int(gap_s))

    if run_lambda:
        with st.spinner("Consultando InfluxDB (hot path)..."):
            hot_df = query_history(hist_range_l)
            if not hot_df.empty:
                hot_df = hot_df.rename(columns={"avg_temp_c": "value"})

        with st.spinner(f"Consultando RustFS {formato} (cold path)..."):
            t0 = time.perf_counter()
            cold_df = query_cold_parquet() if formato == "Parquet" else query_cold_path()
            ms_sel = (time.perf_counter() - t0) * 1000
            # Resultado cacheado (ttl 120 s): el tiempo mide la lectura real solo en la primera llamada
            st.caption(f"Lectura cold path ({formato}): {ms_sel:,.0f} ms")
        if formato == "Parquet" and cold_df.empty:
            st.info("No hay Parquet en RustFS todavía. Pulsa «Compactar a Parquet ahora» (arriba) o "
                    "ejecuta `compact` en la terminal (compacta NDJSON → Parquet) y vuelve a lanzar la query.")

        hot_count  = len(hot_df)  if not hot_df.empty  else 0
        cold_count = len(cold_df) if not cold_df.empty else 0
        total      = hot_count + cold_count

        col_h, col_c, col_pct = st.columns(3)
        col_h.metric("🔴 Hot path (InfluxDB)", f"{hot_count:,} registros")
        col_c.metric("🔵 Cold path (RustFS)", f"{cold_count:,} registros")
        if total > 0:
            col_pct.metric(
                "Proporción hot/cold",
                f"{hot_count/total*100:.0f}% / {cold_count/total*100:.0f}%",
            )

        # Indicador visual de proporción
        if total > 0:
            fig_prop = go.Figure(go.Bar(
                x=[hot_count, cold_count],
                y=["Fuentes"],
                orientation="h",
                marker_color=["#EF553B", "#636EFA"],
                text=[f"InfluxDB {hot_count:,}", f"RustFS {cold_count:,}"],
                textposition="inside",
            ))
            fig_prop.update_layout(
                height=80, showlegend=False, template="plotly_white",
                margin=dict(l=0, r=0, t=0, b=0),
                xaxis=dict(showticklabels=False),
            )
            st.plotly_chart(fig_prop, width='stretch')

        if hot_count >= LAMBDA_ROW_LIMIT:
            st.caption(f"Hot: mostrando los últimos {LAMBDA_ROW_LIMIT:,} registros (límite alcanzado).")
        if cold_count >= LAMBDA_ROW_LIMIT:
            st.caption(f"Cold: mostrando los últimos {LAMBDA_ROW_LIMIT:,} registros (límite alcanzado).")

        if hot_count + cold_count == 0:
            st.warning("Sin datos en ninguna fuente. ¿Está el pipeline corriendo?")
        else:
            with st.spinner("DuckDB: unificando fuentes (UNION ALL)..."):
                unified = query_lambda_federated(hot_df, cold_df)

            st.success(f"✅ Query federada completada: {len(unified):,} registros totales")

            # ── Gráfica unificada ─────────────────────────────
            unified["ts_dt"] = pd.to_datetime(unified["ts"], errors="coerce", utc=True)

            # Colores por familia: rojos para hot, azules para cold
            _HOT_COLORS  = ["#FF2222", "#CC0000", "#FF6600", "#990000", "#FF8C69"]
            _COLD_COLORS = ["#636EFA", "#00B4D8", "#1F77B4", "#0077B6", "#48CAE4"]
            _devices = sorted(unified["device_id"].dropna().unique())
            _color_map = {}
            for i, dev in enumerate(_devices):
                _color_map[f"{dev} (hot)"]  = _HOT_COLORS[i % len(_HOT_COLORS)]
                _color_map[f"{dev} (cold)"] = _COLD_COLORS[i % len(_COLD_COLORS)]

            unified["trace_key"] = (
                unified["device_id"]
                + unified["source"].map({
                    "InfluxDB (hot)": " (hot)",
                    "RustFS (cold)":   " (cold)",
                }).fillna("")
            )

            fig = px.scatter(
                unified.dropna(subset=["ts_dt"]),
                x="ts_dt",
                y="value",
                color="trace_key",
                symbol="source",
                title=f"Vista unificada Lambda: Hot (InfluxDB) + Cold (RustFS {formato})",
                labels={"ts_dt": "Tiempo", "value": "Temperatura media (°C)", "trace_key": "Fuente, device_id"},
                template="plotly_white",
                color_discrete_map=_color_map,
                symbol_map={
                    "InfluxDB (hot)": "circle",
                    "RustFS (cold)":   "diamond",
                },
                opacity=0.7,
            )
            # Hot points más grandes para que no se pierdan entre los cold
            fig.for_each_trace(lambda t: t.update(marker_size=14) if "(hot)" in t.name else t.update(marker_size=6))
            fig.add_hline(y=ALERT_THRESHOLD, line_dash="dash", line_color="orange",
                          annotation_text=f"Umbral {ALERT_THRESHOLD}°C")
            fig.update_layout(height=400)
            st.plotly_chart(fig, width='stretch')

            # ── Estadísticas DuckDB en memoria ────────────────
            st.subheader("Estadísticas por fuente y máquina (DuckDB in-memory)")
            conn = duckdb.connect()
            conn.register("unified", unified)
            stats_df = conn.execute(f"""
                SELECT
                    source,
                    device_id,
                    COUNT(*)                    AS registros,
                    ROUND(AVG(value), 2)        AS media_c,
                    ROUND(MIN(value), 2)        AS min_c,
                    ROUND(MAX(value), 2)        AS max_c,
                    ROUND(STDDEV(value), 2)     AS desv_std,
                    SUM(CASE WHEN value > {ALERT_THRESHOLD} THEN 1 ELSE 0 END) AS sobre_umbral
                FROM unified
                WHERE value IS NOT NULL
                GROUP BY source, device_id
                ORDER BY source, device_id
            """).df()
            conn.close()
            st.dataframe(stats_df, width='stretch', hide_index=True)

            # ── Breakdown por partición (cold path) ───────────
            if not cold_df.empty and "hour" in cold_df.columns:
                st.subheader("Breakdown Cold Path — registros por partición")
                part_df = cold_df.groupby(
                    ["year", "month", "day", "hour"]
                ).size().reset_index(name="registros")
                part_df["particion"] = (
                    part_df["year"].astype(str) + "-"
                    + part_df["month"].astype(str).str.zfill(2) + "-"
                    + part_df["day"].astype(str).str.zfill(2) + " "
                    + part_df["hour"].astype(str).str.zfill(2) + "h"
                )
                fig_part = px.bar(
                    part_df.sort_values(["year", "month", "day", "hour"]),
                    x="particion",
                    y="registros",
                    title=f"Registros {formato} por partición hora (RustFS cold path)",
                    template="plotly_white",
                    color="registros",
                    color_continuous_scale="Blues",
                )
                fig_part.update_layout(height=300, xaxis_tickangle=-45)
                st.plotly_chart(fig_part, width='stretch')
