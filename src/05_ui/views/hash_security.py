"""Pestaña 🔐 Hash Chain: integridad SHA256 por dispositivo.

Vista del dashboard Streamlit (src/05_ui/app.py). Muestra cuántos mensajes
verificó el job Flink de hash-chain ('sensors_verified'), cuántos fueron a la
DLQ ('sensors_invalid'), una estimación de integridad y gráficos de los motivos
de rechazo y de los dispositivos afectados.

Datos: ``datasources.get_verified_count``, ``get_dlq_total`` y ``get_dlq_messages``
(Kafka/Redpanda). Se refresca automáticamente.
"""

import pandas as pd
import plotly.express as px
import streamlit as st
from datasources import (
    get_dlq_messages,
    get_dlq_total,
    get_verified_count,
)


# Mensajes de la DLQ que se leen y muestran (los más recientes)
DLQ_MAX_MENSAJES = 100
"""Número máximo de mensajes recientes de la DLQ que se leen y muestran."""


def render() -> None:
    """Dibuja la pestaña: métricas de integridad, últimos rechazos de la DLQ y explicación del algoritmo."""
    st.subheader("🔐 Integridad de Mensajes — Hash Chain SHA256")
    st.markdown("""
    Cada sensor firma sus mensajes con una cadena SHA256: cada hash incluye el hash anterior,
    formando una cadena inmutable. **Flink** verifica esta cadena en tiempo real.

    | Topic | Significado |
    |-------|-------------|
    | `sensors_verified` | Mensajes con cadena íntegra ✅ |
    | `sensors_invalid`  | Mensajes con hash roto o JSON inválido ❌ (DLQ) |
    """)

    if st.button("🔄 Actualizar", key="refresh_hash"):
        st.rerun()

    # ── Métricas de alto nivel ────────────────────────────────
    verified_total = get_verified_count()
    dlq_total = get_dlq_total()
    dlq_msgs = get_dlq_messages(DLQ_MAX_MENSAJES)

    m1, m2, m3 = st.columns(3)
    m1.metric("Mensajes verificados (offset)", verified_total if verified_total >= 0 else "—")
    m2.metric("Mensajes en DLQ (sensors_invalid)", dlq_total if dlq_total >= 0 else "—")
    if verified_total >= 0 and dlq_total >= 0 and verified_total + dlq_total > 0:
        integrity = verified_total / (verified_total + dlq_total) * 100
        m3.metric("Integridad estimada", f"{integrity:.1f}%")
    elif verified_total > 0:
        m3.metric("Integridad", "—")
    else:
        m3.metric("Integridad", "—")

    st.divider()

    # ── Mensajes DLQ ─────────────────────────────────────────
    st.markdown("### Últimos mensajes rechazados (DLQ)")
    if dlq_total > DLQ_MAX_MENSAJES:
        st.caption(f"Mostrando los últimos {DLQ_MAX_MENSAJES} de {dlq_total} mensajes rechazados.")
    if dlq_total < 0:
        st.warning("No se pudo consultar Kafka (DLQ).")
    elif not dlq_msgs:
        st.success("✅ DLQ vacío — ningún mensaje ha sido rechazado.")
    else:
        dlq_rows = []
        for m in dlq_msgs:
            dlq_rows.append({
                "device_id": m.get("device_id", m.get("raw", "?")[:20]),
                "reason":    m.get("reason", "—"),
                "ts":        m.get("ts", "—"),
                "hash":      m.get("hash", "—")[:16] + "…" if m.get("hash") else "—",
            })
        st.dataframe(pd.DataFrame(dlq_rows), width='stretch', hide_index=True)

        # Gráfico de razones de rechazo
        if dlq_rows:
            reason_df = pd.DataFrame(dlq_rows)
            reason_counts = reason_df["reason"].value_counts().reset_index()
            reason_counts.columns = ["motivo", "count"]
            fig = px.bar(
                reason_counts,
                x="count",
                y="motivo",
                orientation="h",
                title="Motivos de rechazo en DLQ",
                template="plotly_white",
                color="count",
                color_continuous_scale="Reds",
            )
            st.plotly_chart(fig, width='stretch')

        # Distribución por máquina
        device_counts = pd.DataFrame(dlq_rows)["device_id"].value_counts().reset_index()
        device_counts.columns = ["device_id", "rechazados"]
        fig2 = px.bar(
            device_counts,
            x="device_id",
            y="rechazados",
            title="Mensajes rechazados por máquina",
            template="plotly_white",
            color="rechazados",
            color_continuous_scale="OrRd",
        )
        st.plotly_chart(fig2, width='stretch')

    st.divider()

    # ── Algoritmo explicado ───────────────────────────────────
    with st.expander("ℹ️ Cómo funciona el Hash Chain"):
        st.markdown("""
        ```
        Mensaje N:
          content = mensaje sin {hash, prev_hash, _ingested_at, _mqtt_topic, _mqtt_qos}
                    (p. ej. device_id, temperature_c, unit, ts)
          hash    = SHA256(json(content, sort_keys=True) + prev_hash)
          prev_hash = hash del mensaje N-1 (o "0"*64 para el primero)

        Flink verifica:
          1. ¿prev_hash declarado == último hash válido en estado Flink?
          2. ¿hash declarado == SHA256(content + prev_hash)?
          Si alguna falla → sensors_invalid con reason="hash_chain_broken"
        ```
        **Garantía:** Si alguien modifica un mensaje en tránsito, el hash cambia
        y Flink lo detecta. Los mensajes válidos van a `sensors_verified`.
        """)
