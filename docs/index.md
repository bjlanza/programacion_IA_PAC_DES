# ILERNA Smart-Industry — Programación IA PAC DES

<div class="ilerna-hero" markdown>
Sistema de telemetría IoT con procesamiento en tiempo real para monitorización de la
temperatura de máquinas industriales: **MQTT → Redpanda → Flink → InfluxDB / RustFS →
FastAPI + Streamlit + Grafana**, con cadena hash SHA-256 para garantizar la integridad
de los datos. Proyecto docente del *Curso de Especialización en Inteligencia Artificial y Big Data*.
</div>

## Enlaces rápidos

- [Práctica](01_practica.md): enunciado y hitos.
- [Ficha técnica](02_ficha_tecnica.md): decisiones y componentes.
- [Guía de depuración](03_debug_guide.md) y [Smoke test](00_smoke_test_checklist.md).
- [Teoría](04_preguntas_teoria.md) y [Ejercicios prácticos](05_ejercicios_practicos.md).
- Retos adicionales: [básicos](06_retos_basicos.md), [intermedios](07_retos_intermedios.md) y [avanzados](08_retos_avanzados.md).
- [Endpoints para Grafana](05_grafana_endpoints.md): qué consultan los dashboards.
- [Notebooks](notebooks/01_exploracion_datos.ipynb) de análisis.
- [Referencia del código](referencia/index.md), generada desde los docstrings.
- [Cómo se publica esta documentación](publicacion.md): GitHub Pages y alias `docs`.
- [Repositorio en GitHub](https://github.com/bjlanza/programacion_IA_PAC_DES).

## Arquitectura del pipeline

```text
[sensor_simulator.py]
        │  MQTT (sensors/telemetry)  QoS 1
        ▼
[Mosquitto]  :11883
        │
        ▼
[mqtt_to_redpanda_bridge.py]              ← Hito 1
  · Valida schema (device_id, temperature, unit, ts)
  · Valida unit ∈ {C, F, K}
  · Enriquece con _mqtt_topic, _ingested_at
  · Publica con enable.idempotence=True, key=device_id
        │  Kafka  sensors_raw
        ▼
[Redpanda]  :19092
        │
        ├──▶ [flink_hash_verifier_job.py]      ← Seguridad
        │      · DataStream API + KeyedProcessFunction
        │      · Verifica SHA256 hash-chain por device_id
        │      · OK  → sensors_verified
        │      · KO  → sensors_invalid (DLQ)
        │      ⚠️  Debe estar RUNNING antes de que arranque el simulador
        │
        └──▶ [flink_normalization_job.py]      ← Hito 2
               · Table API + UDF ScalarFunction to_celsius
               · F→C: (F-32)×5/9  |  K→C: K-273.15
               · StatementSet: válidos → sensors_clean, inválidos → sensors_invalid
                       │  Kafka  sensors_clean
                       │  {device_id, temperature_c, unit_original, ts, _ingested_at}
                       ▼
              [flink_analytics_job.py]         ← Hito 3
               · Table API + Tumble Window 1 min / device_id
               · Watermark 10s (tolera mensajes desordenados)
               · Calcula: avg_temp_c, max_temp_c, count, alert (avg>80°C)
               · Escribe en InfluxDB vía Line Protocol (urllib, no SDK)
                       │
                       ├──▶ [InfluxDB]  :18086  bucket=sensores (retención INFLUX_RETENTION, 7d por defecto)
                       │     measurement: machine_stats
                       │     tags: device_id
                       │     fields: avg_temp_c, max_temp_c, count, alert
                       │         │
                       │         ├──▶ [FastAPI]    :8000        ← Hito 4
                       │         │     GET  /machines/status
                       │         │     GET  /machines/{id}
                       │         │     GET  /alerts            (historial en InfluxDB)
                       │         │     POST /alerts/grafana    (webhook de Grafana)
                       │         │     GET  /alerts/notifications
                       │         │     POST /model/train
                       │         │     GET  /machines/{id}/predict
                       │         │     GET  /stats
                       │         │
                       │         └──▶ [Streamlit]  :8501        ← Hito 4
                       │               Tiempo Real · Historial
                       │               Alertas · Lambda Query
                       │               IA Anomalías (IsolationForest)
                       │               Pipeline Health (servicios, jobs, lag y notificaciones de Grafana)
                       │
                       └──▶ [kafka_to_rustfs.py]   ← Cold path (Python, no Flink)
                              · Consume sensors_clean (confluent_kafka)
                              · Ventana 60s → NDJSON particionado Hive
                              · s3://datalake/clean/year=.../month=.../day=.../hour=.../
                              · Arranca automáticamente con init_pipeline.sh
                              · DuckDB lee con read_json + hive_partitioning=true
                                      │
                                      ▼
                              [S3: RustFS]  :19000/:19001  bucket=datalake
                                      │   alias `compact` (capa batch)
                                      ▼
                              s3://datalake/parquet/year=.../month=.../day=.../  (Parquet)

[Grafana]  alertas provisionadas (config/grafana/provisioning/alerting/)
        └──▶ webhook POST http://workspace:8000/alerts/grafana ──▶ [FastAPI] ──▶ UI: Pipeline Health
```

El hot path (InfluxDB) conserva solo los últimos 7 días (`INFLUX_RETENTION`); el histórico largo vive en RustFS
(NDJSON y Parquet).

## Abrir el Codespace

1. En el repositorio de GitHub (botón de arriba a la derecha) pulsa **Code → Codespaces → Create codespace**.
2. Espera a que arranque la infraestructura (Docker Compose) y ejecuta `source .devcontainer/init_pipeline.sh` la primera vez.
   Si paras y reanudas el Codespace, el pipeline se reanuda solo (comprueba con `pipeline-status`; si hace falta, `pipeline-resume`).
3. Lanza las webs con los alias `api`, `ui`, `nb` y `docs` (esta documentación, en local en el puerto 8001).

!!! tip "Puertos y servicios"
    La tabla completa de servicios, puertos y credenciales está en la
    [Ficha técnica](02_ficha_tecnica.md) y en el README del repositorio.
