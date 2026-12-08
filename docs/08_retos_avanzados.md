# Tareas y preguntas avanzadas

Retos de diseño y de ingeniería: ampliar el pipeline, evaluarlo con rigor y defender decisiones.
Requieren haber practicado los niveles [básico](06_retos_basicos.md) e [intermedio](07_retos_intermedios.md).

!!! info "Ficha del nivel"
    - **Nivel:** avanzado.
    - **Requisitos:** soltura con Flink (Table API y DataStream), Kafka, DuckDB y `uv`; haber leído la [ficha técnica](02_ficha_tecnica.md) y las [preguntas de teoría](04_preguntas_teoria.md).
    - **Tiempo estimado:** 15-20 horas (preguntas: 3 h; tareas: 12-17 h). Elige las tareas que más te interesen si el tiempo es limitado.
    - **Autoestudio:** Son retos de autoestudio: no hay que entregar nada; úsalos para practicar y comprobar lo que sabes.

!!! warning "Trabaja con cuidado"
    Estas tareas tocan jobs, esquema y pruebas. Antes de probar cambios de esquema, ten claro cómo
    volver atrás (`pipeline-reset`: borra topics, checkpoints de Flink y la cadena de hashes; o, a mano, recrear topics y reiniciar la cadena con `--reset-chain`).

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
10. **Métricas de detección.** Con anomalías raras, ¿por qué la *accuracy* engaña? Compara precisión, *recall*, F1 y PR-AUC, y explica qué significa un "acierto" cuando el episodio dura varios minutos (valoración por evento frente a por punto).
11. **Fuga de información.** Al entrenar con una semilla y evaluar con otra, ¿qué evitas? ¿Qué pasa si entrenas y evalúas sobre ventanas solapadas de la misma serie?
12. **Modelo por máquina o global.** La API entrena un IsolationForest por máquina (si tiene al menos 30 muestras) y uno global de respaldo. ¿Qué ventajas e inconvenientes tiene cada opción, y qué le pasa a una máquina con pocos datos?
13. **Detectores.** Compara z-score deslizante, IsolationForest y un modelo de pronóstico con residuos. ¿Cuál detecta mejor `sensor_congelado` y por qué suele fallar con medias o varianzas?

### Operación y seguridad

14. **Compactación.** ¿Con qué frecuencia compactarías NDJSON a Parquet y por qué? Compara un `cron` simple con un orquestador (Airflow, Dagster) en idempotencia, reintentos, dependencias y observabilidad.
15. **Archivos pequeños.** ¿Qué problema generan miles de ficheros NDJSON de un minuto y cómo lo resuelve la capa batch? ¿Cuál es el tamaño de fichero objetivo en un datalake?
16. **Modelo de amenazas.** Con las credenciales de demostración incluidas en `.devcontainer/.env.example`, ¿qué amenazas son reales en el Codespace y cuáles en un despliegue real? Ordena los riesgos por impacto y probabilidad.
17. **Observabilidad.** ¿Qué diferencia hay entre una alerta basada en síntomas (lag alto) y una basada en causas (CPU alta)? ¿Cuál preferirías para paginar a una persona?
18. **Coste.** ¿Cómo estimarías el coste mensual de ejecutar este stack en un proveedor cloud y qué servicios gestionados sustituirían a cada contenedor?
19. **Retención corta en el hot path.** InfluxDB conserva solo 7 días (`INFLUX_RETENTION`) y el histórico largo vive en RustFS. ¿Por qué tiene sentido esa división (coste, rendimiento de las consultas, finalidad de cada capa)? ¿Qué cambia en la consulta federada de Lambda Query y qué riesgo aparece si además podas el NDJSON con `compact --prune-older-than` (qué garantiza la herramienta y qué debes comprobar tú antes de borrar)?

---

## Tareas

### Tarea A1. Job Flink de puntuación de anomalía por máquina

`dificultad: alta · tiempo: 4-5 h`

- **Objetivo:** añadir un nuevo job que calcule una puntuación por máquina en tiempo real.
- **Pasos:**
    1. Diseña un job (Table API o DataStream) que lea `sensors_clean` y calcule un *z-score* sobre una ventana deslizante por `device_id`.
    2. Publica el resultado en un topic nuevo (por ejemplo, `sensors_scored`) con `device_id`, `ts`, `temperature_c`, `score`.
    3. Crea el topic, registra el job en `PL_JOBS` de `.devcontainer/pipeline_lib.sh` (así lo lanzan `init_pipeline.sh`, `flink-restart` y `pipeline-resume`) y comprueba su estado (`flink-jobs`, `flink-status`).
    4. Documenta límites: arranque en frío, varianza cero (sensor congelado), mensajes tardíos.
- **Lo has conseguido si…** el job funciona de forma continua, ves resultados en el topic, tolera varianza cero sin dividir por cero y puedes justificar el tamaño de ventana.

??? tip "Pista"
    El job de analítica ya usa `WATERMARK` y ventanas; parte de su estructura. Para ventanas deslizantes mira `HOP` en Flink SQL o `OVER` con rango.

### Tarea A2. Exactly-once frente a at-least-once (diseño y experimento)

`dificultad: alta · tiempo: 3 h`

- **Objetivo:** razonar sobre garantías con evidencia.
- **Pasos:** provoca un fallo controlado (`flink-restart` o `pipeline-resume`) con el pipeline en marcha. Mide duplicados en InfluxDB y en el cold path. Propón dos diseños (idempotente y transaccional) para eliminarlos y compara coste, latencia y complejidad.
- **Lo has conseguido si…** tus mediciones respaldan el diseño y sabes señalar los puntos del flujo donde se rompe la garantía.

### Tarea A3. Evolución de esquema: campo `humidity` de extremo a extremo

`dificultad: alta · tiempo: 5-6 h`

- **Objetivo:** añadir un campo opcional sin romper el sistema.
- **Pasos:** (1) añade `humidity` al simulador, (2) decide si entra en el cálculo del hash y cómo mantienes la verificación de mensajes antiguos, (3) actualiza `validators.py`, el puente, los jobs de normalización y analítica, el sink (cold path y Parquet) y la visualización, (4) amplía los tests y comprueba con `pipeline-verify` y `pipeline-verify-db`.
- **Lo has conseguido si…** los mensajes antiguos y nuevos conviven, ves crecer `sensors_verified` y los tests cubren ambos formatos.

### Tarea A4. Detector de anomalías evaluado con ground truth

`dificultad: alta · tiempo: 5 h`

- **Objetivo:** entrenar y evaluar un detector con rigor.
- **Pasos:**
    1. Genera dos conjuntos con semillas distintas y guarda el log del simulador (líneas `EPISODIO inicio/fin`) como etiquetas.
    2. Construye un fichero de etiquetas (máquina, inicio, fin, tipo) a partir del log.
    3. Entrena (por ejemplo, IsolationForest o un residuo de pronóstico) con una semilla y evalúa con otra.
    4. Calcula precisión, *recall* y F1 por punto y por evento, y desglosa por tipo de episodio.
- **Lo has conseguido si…** separas bien entrenamiento y prueba, calculas métricas por evento y sabes analizar qué anomalías se escapan. Revisa también el modelo de la API (`src/api/anomaly_model.py`) como referencia.

### Tarea A5. Particiones y programación de la compactación

`dificultad: media-alta · tiempo: 3 h`

- **Objetivo:** diseñar la operación de la capa batch.
- **Pasos:** analiza `compact_to_parquet.py` (idempotencia, opciones `--day` y `--dry-run`). Propón una planificación (cron o DAG de Airflow descrito en pseudocódigo o YAML en tus notas) con reintentos, ventana de seguridad para datos tardíos y alertas. Mide cuántos ficheros y bytes genera un día con `s3 ls ... --summarize`.
- **Lo has conseguido si…** puedes defender que la planificación es idempotente, qué pasa ante fallos y con qué números lo respaldas.

### Tarea A6. Regla de alertado en Prometheus

`dificultad: media-alta · tiempo: 3 h`

- **Objetivo:** definir una alerta de síntoma sobre el pipeline.
- **Pasos:** diseña una regla (por ejemplo, lag de consumidor sostenido más de 5 minutos, o ausencia de mensajes en `sensors_raw`). Escribe el YAML de reglas, la expresión PromQL y la referencia desde `.devcontainer/prometheus/prometheus.yml` (`rule_files`). Reinicia Prometheus (`dc restart prometheus`), provoca la condición apagando `bridge` o los jobs y comprueba que se dispara en la pestaña *Alerts*.
- **Lo has conseguido si…** la alerta aparece en *firing* cuando provocas el fallo y no salta en funcionamiento normal.

### Tarea A7. Análisis de recursos y coste en el Codespace

`dificultad: media · tiempo: 3 h`

- **Objetivo:** medir y dimensionar.
- **Pasos:** con el pipeline en régimen, ejecuta `stack-resources`, `flink-tm-health` y consulta los límites de memoria de `docker-compose.yml`. Mide durante 15 minutos el consumo de cada contenedor. Identifica los tres mayores consumidores, propón límites razonables y estima qué tamaño de máquina (núcleos/RAM) hace falta para 5, 50 y 500 máquinas simuladas.
- **Lo has conseguido si…** tienes mediciones reales, distingues reserva de uso y sabes razonar la extrapolación.

### Tarea A8. Revisión de seguridad

`dificultad: media-alta · tiempo: 3 h`

- **Objetivo:** auditar credenciales, puertos y superficie de exposición.
- **Pasos:** inventaría credenciales en `.devcontainer/.env.example` y los puertos expuestos (`dps`, pestaña **Ports**). Para cada servicio indica riesgo, mitigación inmediata y mitigación en producción (secretos gestionados, TLS, autenticación en MQTT y Redpanda, red interna, rotación). Comprueba qué puertos deberían quedar privados.
- **Lo has conseguido si…** puedes explicar por qué priorizas unos riesgos sobre otros, sin exponer secretos reales.

### Tarea A9. Documentar un módulo y previsualizarlo con `docs`

`dificultad: media · tiempo: 2 h`

- **Objetivo:** mejorar la documentación generada desde el código.
- **Pasos:** elige un módulo con docstrings incompletos (o el nuevo job de A1 o el validador de I8), documenta todas las funciones con estilo Google (`Args`, `Returns`, `Raises`, ejemplos) y comprueba que aparece en la [referencia del código](referencia/index.md) con el alias `docs` (puerto 8001); la vista previa recarga al guardar el fichero.
- **Lo has conseguido si…** la página de referencia se ve completa en el navegador (puerto 8001) y tus docstrings explican el "por qué", no solo el "qué".

### Tarea A10. Batería de pruebas de invariantes con pytest

`dificultad: media-alta · tiempo: 3 h`

- **Objetivo:** proteger el comportamiento clave del pipeline con pruebas automáticas que se ejecutan en tu terminal.
- **Pasos:** crea en `tests/` un fichero nuevo (por ejemplo, `test_invariantes.py`) con pruebas que no necesiten servicios: (1) una cadena hash generada con `src/processing/hash_chain.py` verifica y deja de hacerlo si alteras un mensaje intermedio, (2) el simulador respeta rangos físicos plausibles de temperatura en una ejecución con semilla fija, (3) la misma semilla produce la misma secuencia. Usa `pytest.mark.parametrize` para varias semillas y ejecuta `uv run pytest tests/test_invariantes.py -q`; después lanza toda la suite junto a los tests existentes.
- **Lo has conseguido si…** las pruebas pasan en verde, fallan cuando rompes a propósito el código que protegen y distingues claramente las pruebas puras de las que requieren el stack (Kafka, InfluxDB, RustFS).

??? tip "Pista"
    Mira `test_processing.py`, `test_simulator_realism.py` y `test_hash_chain_e2e.py` como modelo de estilo. Marca o separa por nombre las pruebas que dependen del stack para poder ejecutar solo las puras.

---

## Autoevaluación

Tras este nivel deberías ser capaz de:

- [ ] Diseñar un job de detección en streaming y justificar el tamaño de ventana y el tratamiento de casos límite.
- [ ] Medir latencia o garantías de entrega y señalar dónde se rompen.
- [ ] Evolucionar el esquema de los mensajes manteniendo la compatibilidad con los antiguos.
- [ ] Evaluar un detector de anomalías con métricas por evento (precisión, *recall*, F1) y explicar por qué la *accuracy* engaña.
- [ ] Escribir una regla de alerta en Prometheus y razonar su umbral y su `for:`.
- [ ] Estimar recursos y volumen al escalar de 10 a 1.000 máquinas.
- [ ] Priorizar riesgos de seguridad y operación sin exponer secretos.
- [ ] Justificar la retención corta del hot path frente al histórico largo del cold path y razonar las consecuencias de podar el NDJSON compactado.
- [ ] Escribir pruebas automáticas que verifiquen invariantes del simulador y de la cadena hash, y separar las que necesitan el stack.

Si quieres repasar, vuelve a los niveles [básico](06_retos_basicos.md) e [intermedio](07_retos_intermedios.md).
