# Tareas y preguntas avanzadas

Retos de diseño y de ingeniería: ampliar el pipeline, evaluarlo con rigor y defender decisiones.
Requieren haber superado los niveles [básico](06_retos_basicos.md) e [intermedio](07_retos_intermedios.md).

!!! info "Ficha del nivel"
    - **Nivel:** avanzado.
    - **Requisitos:** soltura con Flink (Table API y DataStream), Kafka, DuckDB, `git` y `uv`; haber leído la [ficha técnica](02_ficha_tecnica.md) y las [preguntas de teoría](04_preguntas_teoria.md).
    - **Tiempo estimado:** 15-20 horas (preguntas: 3 h; tareas: 12-17 h). Elige las tareas con tu tutor si el tiempo es limitado.
    - **Cómo entregar:** un informe técnico (Markdown o PDF) con diseño, decisiones y alternativas descartadas,
      el `git diff` o el enlace a la rama, resultados medidos y una sección de limitaciones. Los resultados numéricos
      deben ser reproducibles: indica semillas, comandos y versiones.

!!! warning "Trabaja en una rama"
    Estas tareas tocan jobs, esquema y CI. No cambies `main`. Antes de probar cambios de esquema, ten claro cómo
    volver atrás (`reset-pipeline` si está disponible, o recrear topics y reiniciar la cadena con `--reset-chain`).

---

## Preguntas

### Garantías y diseño de streaming

1. **Exactly-once.** Explica qué hace falta para exactly-once de extremo a extremo con Kafka y Flink (checkpoints, sinks transaccionales o idempotentes). ¿Cuál de los sinks actuales (InfluxDB por HTTP, NDJSON en RustFS) lo permite y cuál no?
2. **Idempotencia frente a transacciones.** Para escribir en InfluxDB, ¿por qué un *upsert* por clave natural `(device_id, window_start)` es más sencillo que un sink transaccional? ¿Qué pasa si cambia el tamaño de la ventana?
3. **Backpressure.** Describe cómo se manifiesta y cómo se propaga en Flink cuando InfluxDB responde lento. ¿Qué métricas observarías?
4. **Particiones.** El topic `sensors_raw` se particiona por `device_id`. ¿Qué garantías de orden da y cuál es el efecto de añadir particiones a un topic con datos?
5. **Escalado de estado.** Si pasaras de 5 a 50.000 máquinas, ¿qué parte del diseño actual dejaría de funcionar primero (estado, ventanas, escritura en InfluxDB, NDJSON pequeño)?
6. **Retención.** ¿Qué política de retención aplicarías a cada topic y por qué (`sensors_raw`, `sensors_clean`, `sensors_invalid`, `sensors_verified`)?

### Datos, esquema y modelos

7. **Evolución de esquema.** Añadir un campo `humidity` opcional, ¿qué componentes lo tolerarían sin cambios y cuáles romperían? ¿Cómo afecta al cálculo del hash y a la verificación de mensajes antiguos?
8. **Compatibilidad.** Distingue cambios *backward*, *forward* y *full compatible* con ejemplos del esquema de este proyecto.
9. **Ground truth.** El simulador no marca los episodios en el payload, solo en su log. ¿Por qué es una buena práctica para evaluar un detector? ¿Qué sesgos tiene este "ground truth" sintético frente a datos reales?
10. **Métricas de detección.** Con anomalías raras, ¿por qué la *accuracy* engaña? Compara precisión, *recall*, F1 y PR-AUC, y explica qué significa un "acierto" cuando el episodio dura varios minutos (evaluación por evento frente a por punto).
11. **Fuga de información.** Al entrenar con una semilla y evaluar con otra, ¿qué evitas? ¿Qué pasa si entrenas y evalúas sobre ventanas solapadas de la misma serie?
12. **Detectores.** Compara z-score deslizante, IsolationForest y un modelo de pronóstico con residuos. ¿Cuál detecta mejor `sensor_congelado` y por qué suele fallar con medias o varianzas?

### Operación y seguridad

13. **Compactación.** ¿Con qué frecuencia compactarías NDJSON a Parquet y por qué? Compara un `cron` simple con un orquestador (Airflow, Dagster) en idempotencia, reintentos, dependencias y observabilidad.
14. **Archivos pequeños.** ¿Qué problema generan miles de ficheros NDJSON de un minuto y cómo lo resuelve la capa batch? ¿Cuál es el tamaño de fichero objetivo en un datalake?
15. **Modelo de amenazas.** Con las credenciales de demostración publicadas en git, ¿qué amenazas son reales en el Codespace y cuáles en un despliegue real? Ordena los riesgos por impacto y probabilidad.
16. **Observabilidad.** ¿Qué diferencia hay entre una alerta basada en síntomas (lag alto) y una basada en causas (CPU alta)? ¿Cuál preferirías para paginar a una persona?
17. **Coste.** ¿Cómo estimarías el coste mensual de ejecutar este stack en un proveedor cloud y qué servicios gestionados sustituirían a cada contenedor?

---

## Tareas

### Tarea A1. Job Flink de puntuación de anomalía por máquina

`dificultad: alta · tiempo: 4-5 h`

- **Objetivo:** añadir un nuevo job que calcule una puntuación por máquina en tiempo real.
- **Pasos:**
    1. Diseña un job (Table API o DataStream) que lea `sensors_clean` y calcule un *z-score* sobre una ventana deslizante por `device_id`.
    2. Publica el resultado en un topic nuevo (por ejemplo, `sensors_scored`) con `device_id`, `ts`, `temperature_c`, `score`.
    3. Crea el topic, registra el job para que lo lance el script de inicio (`flink-restart`) y comprueba su estado (`flink-jobs`, `flink-status`).
    4. Documenta límites: arranque en frío, varianza cero (sensor congelado), mensajes tardíos.
- **Entregable:** código del job, captura de Flink UI, muestra del topic y diseño con alternativas.
- **Criterio:** funciona de forma continua, tolera varianza cero sin dividir por cero y se justifica el tamaño de ventana.

??? tip "Pista"
    El job de analítica ya usa `WATERMARK` y ventanas; parte de su estructura. Para ventanas deslizantes mira `HOP` en Flink SQL o `OVER` con rango.

### Tarea A2. Exactly-once frente a at-least-once (diseño y experimento)

`dificultad: alta · tiempo: 3 h`

- **Objetivo:** razonar sobre garantías con evidencia.
- **Pasos:** provoca un fallo controlado (`flink-restart` o `reanudar`) con el pipeline en marcha. Mide duplicados en InfluxDB y en el cold path. Propón dos diseños (idempotente y transaccional) para eliminarlos y compara coste, latencia y complejidad.
- **Entregable:** medición, tabla comparativa y recomendación argumentada.
- **Criterio:** las mediciones respaldan el diseño y se identifican los puntos del flujo donde se rompe la garantía.

### Tarea A3. Evolución de esquema: campo `humidity` de extremo a extremo

`dificultad: alta · tiempo: 5-6 h`

- **Objetivo:** añadir un campo opcional sin romper el sistema.
- **Pasos:** en una rama, (1) añade `humidity` al simulador, (2) decide si entra en el cálculo del hash y cómo mantienes la verificación de mensajes antiguos, (3) actualiza `validators.py`, el puente, los jobs de normalización y analítica, el sink (cold path y Parquet) y la visualización, (4) amplía los tests y comprueba con `verify` y `verify-db`.
- **Entregable:** `git diff` completo, plan de migración con orden de despliegue y resultado de las pruebas.
- **Criterio:** los mensajes antiguos y nuevos conviven, la cadena sigue verificándose y los tests cubren ambos formatos.

### Tarea A4. Detector de anomalías evaluado con ground truth

`dificultad: alta · tiempo: 5 h`

- **Objetivo:** entrenar y evaluar un detector con rigor.
- **Pasos:**
    1. Genera dos conjuntos con semillas distintas y guarda el log del simulador (líneas `EPISODIO inicio/fin`) como etiquetas.
    2. Construye un fichero de etiquetas (máquina, inicio, fin, tipo) a partir del log.
    3. Entrena (por ejemplo, IsolationForest o un residuo de pronóstico) con una semilla y evalúa con otra.
    4. Calcula precisión, *recall* y F1 por punto y por evento, y desglosa por tipo de episodio.
- **Entregable:** notebook o script, tabla de métricas y análisis de errores (qué tipos se escapan y por qué).
- **Criterio:** separación correcta entrenamiento/evaluación, métricas por evento y análisis crítico. Revisa también el modelo de la API (`src/api/anomaly_model.py`) como referencia.

### Tarea A5. Particiones y programación de la compactación

`dificultad: media-alta · tiempo: 3 h`

- **Objetivo:** diseñar la operación de la capa batch.
- **Pasos:** analiza `compact_to_parquet.py` (idempotencia, opciones `--day` y `--dry-run`). Propón una planificación (cron o DAG de Airflow descrito en pseudocódigo o YAML en tu informe) con reintentos, ventana de seguridad para datos tardíos y alertas. Mide cuántos ficheros y bytes genera un día con `s3 ls ... --summarize`.
- **Entregable:** diseño, estimación de volumen a 10 y 1.000 máquinas y plan de pruebas.
- **Criterio:** la planificación es idempotente, contempla fallos y está respaldada por números.

### Tarea A6. Regla de alertado en Prometheus

`dificultad: media-alta · tiempo: 3 h`

- **Objetivo:** definir una alerta de síntoma sobre el pipeline.
- **Pasos:** en tu rama, diseña una regla (por ejemplo, lag de consumidor sostenido más de 5 minutos, o ausencia de mensajes en `sensors_raw`). Escribe el YAML de reglas, la expresión PromQL y la referencia desde `.devcontainer/prometheus/prometheus.yml` (`rule_files`). Reinicia Prometheus (`dc restart prometheus`), provoca la condición apagando `bridge` o los jobs y comprueba que se dispara en la pestaña *Alerts*.
- **Entregable:** reglas, `git diff`, captura de la alerta en estado *firing* y razonamiento sobre umbral y `for:`.
- **Criterio:** la alerta se dispara cuando debe y no genera falsos positivos en funcionamiento normal.

### Tarea A7. Análisis de recursos y coste en el Codespace

`dificultad: media · tiempo: 3 h`

- **Objetivo:** medir y dimensionar.
- **Pasos:** con el pipeline en régimen, ejecuta `resources`, `tm-health` y consulta los límites de memoria de `docker-compose.yml`. Mide durante 15 minutos el consumo de cada contenedor. Identifica los tres mayores consumidores, propón límites razonables y estima qué tamaño de máquina (núcleos/RAM) hace falta para 5, 50 y 500 máquinas simuladas.
- **Entregable:** tablas de medición, propuesta de límites y justificación del tamaño.
- **Criterio:** hay mediciones reales, se distinguen reserva y uso y se razona la extrapolación.

### Tarea A8. Revisión de seguridad

`dificultad: media-alta · tiempo: 3 h`

- **Objetivo:** auditar credenciales, puertos y superficie de exposición.
- **Pasos:** inventaría credenciales en `.devcontainer/.env.example` y los puertos expuestos (`dps`, pestaña **Ports**). Para cada servicio indica riesgo, mitigación inmediata y mitigación en producción (secretos gestionados, TLS, autenticación en MQTT y Redpanda, red interna, rotación). Comprueba qué puertos deberían quedar privados.
- **Entregable:** matriz de riesgos, y propuesta priorizada de cambios (sin aplicarlos en `main`).
- **Criterio:** riesgos priorizados con criterio, sin exponer secretos reales en el informe.

### Tarea A9. Documentar un módulo para la referencia de MkDocs

`dificultad: media · tiempo: 2 h`

- **Objetivo:** mejorar la documentación generada desde el código.
- **Pasos:** elige un módulo con docstrings incompletos (o el nuevo job de A1 o el validador de I8), documenta todas las funciones con estilo Google (`Args`, `Returns`, `Raises`, ejemplos) y comprueba que aparece en la [referencia del código](referencia/index.md) con `docs` (puerto 8001) o con `mkdocs build --strict`.
- **Entregable:** `git diff` y captura de la página generada.
- **Criterio:** la compilación estricta no emite avisos y los docstrings explican el "por qué", no solo el "qué".

### Tarea A10. Integración continua con pytest

`dificultad: media-alta · tiempo: 3 h`

- **Objetivo:** que cada cambio ejecute las pruebas automáticamente.
- **Pasos:** revisa `.github/workflows/docs.yml` como modelo y diseña un job de GitHub Actions que instale el entorno con `uv sync --frozen`, ejecute los tests que no necesitan servicios (`test_processing.py`, `test_simulator_realism.py`, `test_hash_chain_e2e.py`, `test_compaction.py` si procede) y falle si algún test falla. Valora caché de uv, matriz de versiones de Python y cobertura.
- **Entregable:** YAML propuesto (en tu informe o rama), ejecución verde en tu fork y justificación de qué tests se excluyen y por qué.
- **Criterio:** el flujo es reproducible, rápido y separa pruebas unitarias de pruebas que requieren el stack.

??? tip "Pista"
    Los tests que necesitan Kafka, InfluxDB o RustFS corren contra el stack; distínguelos de los que son puros antes de decidir qué ejecutar en CI.

---

## Rúbrica general

| Criterio | Insuficiente | Suficiente | Excelente |
|---|---|---|---|
| Diseño | Sin alternativas ni límites | Una solución razonada | Alternativas comparadas con criterios y límites explícitos |
| Implementación | No funciona o no es reproducible | Funciona en el caso principal | Funciona, reproducible, con tests y reversible |
| Rigor experimental | Sin mediciones | Mediciones puntuales | Semillas, comandos y métricas reproducibles |
| Operación y seguridad | Ignora fallos y riesgos | Contempla los fallos principales | Plan de fallos, observabilidad y riesgos priorizados |
| Comunicación | Informe confuso | Informe claro | Informe conciso, con diagramas y conclusiones accionables |

Vuelve a los niveles anteriores: [básico](06_retos_basicos.md) e [intermedio](07_retos_intermedios.md).
