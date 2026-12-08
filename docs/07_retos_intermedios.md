# Tareas y preguntas intermedias

Retos que exigen modificar el sistema, medirlo y justificar decisiones. Parten del nivel
[básico](06_retos_basicos.md) y preparan el [avanzado](08_retos_avanzados.md).

!!! info "Ficha del nivel"
    - **Nivel:** intermedio.
    - **Requisitos:** haber completado los retos básicos; saber lanzar y relanzar jobs Flink (`flink-restart`, `flink-jobs`); nociones de SQL y de terminal Linux.
    - **Tiempo estimado:** 8-10 horas (preguntas: 2 h; tareas: 6-8 h).
    - **Autoestudio:** Son retos de autoestudio: no hay que entregar nada; úsalos para practicar y comprobar lo que sabes.

!!! warning "Cuida el entorno"
    Muchas tareas cambian configuración o jobs. Anota siempre cómo dejar el sistema como estaba y comprueba
    con `pipeline-verify` al terminar. Los alias `pipeline-resume`, `pipeline-status` y `pipeline-reset` (parada y reanudación del
    Codespace) están en tu `aliases`; `pipeline-reset` es destructivo (pide escribir `SI`).

---

## Preguntas

### Streaming y Flink

1. **Event time y watermark.** El job de analítica usa watermark de 10 s y ventanas de 1 minuto. ¿Qué ocurre con un mensaje que llega 25 s tarde? ¿Y con uno que llega 5 s tarde?
2. **Ventanas.** Compara ventana *tumbling*, *hopping* (deslizante) y de *sesión*. ¿Cuál usarías para "media móvil cada 10 s de los últimos 5 min" y qué coste de estado tiene?
3. **Estado por clave.** El verificador de hash guarda el último hash por `device_id`. ¿Dónde vive ese estado y qué le pasa si el TaskManager se reinicia sin checkpoint?
4. **Checkpoints.** ¿Qué guarda un checkpoint de Flink y qué garantía de entrega da junto con los offsets de Kafka? ¿Qué ocurre con los mensajes procesados entre el último checkpoint y un fallo?
5. **At-least-once en la práctica.** Si tras reanudar el Codespace aparecen lecturas repetidas en el cold path, ¿en qué componente se producen los duplicados y cómo los detectarías con SQL?
6. **Paralelismo.** ¿Qué limita el paralelismo útil de `sensors_raw` cuando el topic tiene pocas particiones? ¿Cómo influye la clave `device_id`?
7. **Consumer lag.** Define *consumer lag* y explica por qué un lag creciente es una señal más útil que "el job está RUNNING".

### Datos y arquitectura

8. **Idempotencia.** El puente publica con `enable.idempotence=True`. ¿Qué duplicados evita y cuáles no (por ejemplo, un reintento del simulador)?
9. **Cadena hash.** Si alguien modifica la temperatura de un mensaje ya almacenado, ¿qué mensajes detecta el verificador y cuáles no? ¿Cambia algo si altera el último mensaje de la cadena?
10. **Qué NO protege el hash.** Indica dos ataques que la cadena SHA-256 sin clave no impide (pista: quien conoce el algoritmo puede recalcularla).
11. **NDJSON frente a Parquet.** Compara tamaño, velocidad de lectura de una sola columna, soporte de esquema y facilidad para añadir datos. ¿Por qué se compacta y no se escribe Parquet directamente desde el consumidor?
12. **Lambda y consistencia.** En la consulta federada, ¿cómo evitas contar dos veces los mismos minutos que están en InfluxDB y en el datalake?
13. **Cardinalidad.** ¿Por qué no es buena idea usar `ts` o un identificador de mensaje como *tag* en InfluxDB?

### Observabilidad y calidad

14. **Contadores y gauges.** Clasifica en Prometheus: bytes escritos, mensajes en un topic, memoria usada, lag de un grupo. ¿Qué función PromQL usarías con cada uno (`rate`, `increase`, valor directo)?
15. **Alerta frente a log.** ¿En qué se diferencia detectar un episodio de `sobrecalentamiento` mirando el log del simulador de detectarlo con una regla sobre `avg_temp_c`? ¿Qué le falta a la regla?
16. **Tests.** ¿Por qué `validators.py` y `hash_chain.py` están en `src/processing` como funciones puras y no dentro de los jobs de Flink?
17. **Dependencias.** ¿Qué diferencia hay entre `pyproject.toml` y `uv.lock`, y por qué se versionan ambos?

---

## Tareas

### Tarea I1. Cambiar el umbral de alerta por configuración

`dificultad: media · tiempo: 45 min`

- **Objetivo:** entender cómo se propaga una variable de entorno por el stack.
- **Pasos:**
    1. Localiza dónde se lee `ALERT_THRESHOLD` (job de analítica, API y Streamlit) y en qué proceso corre cada uno.
    2. Cambia el valor en `.devcontainer/.env` (fichero local de configuración del Codespace) a 75 y averigua qué procesos debes reiniciar (API, Streamlit, job Flink) para que el cambio surta efecto.
    3. Demuestra el efecto: ¿qué máquinas pasan a alerta con 75 y no con 80?
- **Lo has conseguido si…** el cambio se refleja igual en los tres componentes y puedes restaurar el valor original (`pipeline-verify` sigue en verde).

??? tip "Pista"
    Los jobs de Flink se lanzan dentro del contenedor del JobManager, que ve el entorno del compose, no el de tu terminal.

### Tarea I2. Un panel nuevo en Grafana

`dificultad: media · tiempo: 60 min`

- **Objetivo:** construir un panel útil sobre Prometheus o InfluxDB.
- **Pasos:** en el dashboard "Salud del pipeline" (o en uno nuevo) añade un panel que muestre, por ejemplo, la tasa de mensajes por segundo en `sensors_raw` o la temperatura media por máquina. Ponle título, unidades y umbrales de color. Guarda el JSON del panel.
- **Lo has conseguido si…** el panel responde a una pregunta operativa concreta, con unidades y leyendas correctas. Consulta [Grafana endpoints](05_grafana_endpoints.md) para las fuentes disponibles.

### Tarea I3. NDJSON frente a Parquet con DuckDB

`dificultad: media · tiempo: 60 min`

- **Objetivo:** medir la diferencia entre ambos formatos del mismo día.
- **Pasos:**
    1. Ejecuta `compact --dry-run` y después `compact` para el día actual.
    2. Comprueba con `s3 ls s3://datalake/parquet/ --recursive` lo generado.
    3. Escribe una consulta DuckDB que compare, para el mismo día, el número de filas y la media por máquina leyendo NDJSON y leyendo Parquet.
    4. Mide el tiempo y los bytes leídos de cada una.
- **Lo has conseguido si…** los recuentos de ambas rutas coinciden o sabes explicar la diferencia (por ejemplo, ficheros todavía sin compactar).

### Tarea I4. Cazar un episodio del simulador

`dificultad: media · tiempo: 60 min`

- **Objetivo:** correlacionar el log del simulador con los datos.
- **Pasos:**
    1. Lanza `sim` guardando su salida (`sim 2>&1 | tee /tmp/sim.log`) con una tasa alta de anomalías: `python src/01_ingestion/sensor_simulator.py --machines 5 --fault-rate 0 --anomaly-rate 0.05 --seed 7 2>&1 | tee /tmp/sim.log`.
    2. Busca las líneas `EPISODIO inicio` y `EPISODIO fin` (`grep EPISODIO /tmp/sim.log`).
    3. Para un episodio concreto, localiza en Grafana o Streamlit la ventana de tiempo correspondiente y describe qué se ve según el tipo (`sobrecalentamiento`, `sensor_congelado`, `picos`, `oscilacion`).
- **Lo has conseguido si…** la hora, la máquina y el tipo del episodio del log coinciden con lo que ves en la gráfica.

### Tarea I5. Nueva ventana en Flink SQL

`dificultad: media-alta · tiempo: 90 min`

- **Objetivo:** modificar el job de analítica y redesplegarlo.
- **Pasos:**
    1. Copia el job de analítica a otro fichero en `jobs/` (por ejemplo, con ventana de 5 minutos o ventana deslizante `HOP`) y deja que escriba a un `measurement` distinto.
    2. Lanza el job con `flink-run -py /opt/flink/jobs/<tu_job>.py -d` (`flink-restart` y `pipeline-resume` solo gestionan los 3 jobs del proyecto, definidos en `PL_JOBS` de `.devcontainer/pipeline_lib.sh`; tu job nuevo no se relanza solo salvo que lo añadas ahí).
    3. Comprueba con `flink-jobs` y en Flink UI que está RUNNING, y compara en InfluxDB ambas agregaciones.
- **Lo has conseguido si…** el job corre sin errores en Flink UI, ves el nuevo `measurement` con datos coherentes y el job original sigue funcionando.

??? tip "Pista"
    El job se monta desde `jobs/` en el contenedor; si no ves tu fichero, revisa los volúmenes en `docker-compose.yml`.

### Tarea I6. Consultas PromQL

`dificultad: media · tiempo: 60 min`

- **Objetivo:** extraer indicadores de Redpanda y Flink con PromQL.
- **Pasos:** con `prom-targets` comprueba que los *targets* están `up` (`fastapi`, `bridge` y `writer` solo mientras esos procesos corran). En la UI de Prometheus (puerto 19090) escribe consultas para: (a) mensajes por segundo producidos en `sensors_raw`, (b) lag por grupo de consumidores, (c) uso de memoria *heap* del TaskManager, (d) checkpoints completados. Explica cada métrica.
- **Lo has conseguido si…** tus consultas usan `rate`/`increase` donde corresponde y sabes explicar las etiquetas que filtras.

??? tip "Pista"
    En la pestaña *Graph* de Prometheus, el autocompletado muestra las métricas disponibles; busca por `redpanda_` y `flink_`.

### Tarea I7. Experimento de manipulación de la cadena hash

`dificultad: media-alta · tiempo: 75 min`

- **Objetivo:** provocar y detectar una alteración.
- **Pasos:** usando las funciones de `src/processing/hash_chain.py` (`compute_hash`, `verify_chain`) y un fichero NDJSON del datalake, (1) verifica una cadena real, (2) altera la temperatura de un mensaje intermedio, (3) comprueba qué mensajes dejan de verificarse, (4) recalcula los hashes posteriores y razona por qué entonces la cadena vuelve a ser válida. Después revisa la pestaña "Hash Chain" de Streamlit.
- **Lo has conseguido si…** detectas el primer mensaje roto y sabes explicar por qué recalcular la cadena evitaría la detección.

### Tarea I8. Tests con pytest para un validador nuevo

`dificultad: media · tiempo: 75 min`

- **Objetivo:** escribir código y pruebas a la vez.
- **Pasos:** añade a `src/processing/validators.py` una regla nueva (por ejemplo, `device_id` con formato `machine-NNN`, o rango válido de temperatura por unidad) con docstring estilo Google. Crea sus tests en `tests/` siguiendo el estilo de `test_processing.py` y ejecútalos con `uv run pytest tests/test_processing.py -q`.
- **Lo has conseguido si…** tienes al menos un caso válido, uno inválido y un caso límite, y pytest sigue en verde con los tests existentes.

### Tarea I9. Añadir una dependencia con uv

`dificultad: baja-media · tiempo: 30 min`

- **Objetivo:** gestionar el entorno de forma reproducible.
- **Pasos:** elige una librería útil (por ejemplo, `tabulate` o `rich`), añádela con `uv add`, úsala en un script pequeño, y observa qué cambia en `pyproject.toml` y `uv.lock`. Después ejecuta `uv sync --frozen`. Revierte el cambio.
- **Lo has conseguido si…** sabes explicar la diferencia entre dependencias de ejecución y de grupo (`dev`, `docs`).

### Tarea I10. Duplicados tras reanudar (at-least-once)

`dificultad: media-alta · tiempo: 90 min`

- **Objetivo:** observar y cuantificar duplicados.
- **Pasos:** con el pipeline recibiendo datos, detén y reanuda el Codespace (alias `pipeline-resume`; para simular solo la parte de Flink, usa `flink-restart`). Consulta el cold path con DuckDB buscando pares `(device_id, ts)` repetidos y mira el estado con `pipeline-status` o `flink-status`. Cuantifica cuántos duplicados hay y en qué tramo temporal.
- **Lo has conseguido si…** tu consulta localiza los duplicados y la deduplicación propuesta no elimina lecturas legítimas.

### Tarea I11. Provocar una alerta de Grafana y seguirla hasta la UI

`dificultad: media · tiempo: 45 min`

- **Objetivo:** recorrer el ciclo completo detección → notificación → visualización.
- **Pasos:**
    1. Con el pipeline en marcha, arranca la API (`api`), el dashboard (`ui`) y `sim-demo` (la máquina `machine-004` supera 80 °C de forma recurrente).
    2. En Grafana (:13000) abre **Alerting → Alert rules → ILERNA Smart-Industry** y observa la regla *Máquina sobrecalentada* pasar de *Normal* a *Pending* y a *Firing* (tarda unos minutos: evalúa cada minuto y exige `for: 1m`).
    3. Comprueba la notificación en `curl -s 'http://localhost:8000/alerts/notifications?status=firing' | python3 -m json.tool` y en la pestaña **Pipeline Health → Notificaciones de Grafana** del dashboard.
    4. Detén `sim-demo` (o espera a que baje la temperatura) y observa cómo la regla vuelve a *Normal* y llega una notificación `resolved`.
- **Lo has conseguido si…** ves la misma alerta en Grafana, en `/alerts/notifications` y en la tabla de la UI, con estado `firing` y después `resolved`, y sabes explicar por qué la API pierde las notificaciones si la reinicias.

---

## Autoevaluación

Tras este nivel deberías ser capaz de:

- [ ] Cambiar un umbral o parámetro de forma coherente en jobs, API y UI, y volver al estado original.
- [ ] Crear un panel de Grafana que responda a una pregunta operativa, con unidades y leyendas.
- [ ] Comparar el cold path (Parquet con DuckDB) con el hot path (InfluxDB) y explicar las diferencias.
- [ ] Escribir un job Flink nuevo y comprobar que no rompe el original.
- [ ] Usar `rate` e `increase` en PromQL y explicar cuándo conviene cada uno.
- [ ] Explicar cómo detecta la cadena hash una manipulación y sus límites.
- [ ] Añadir tests con casos válidos, inválidos y límite, y ejecutarlos con pytest.
- [ ] Detectar y proponer cómo tratar lecturas duplicadas tras reanudar el Codespace.
- [ ] Provocar una alerta de Grafana y seguirla (Pending, Firing, Resolved) hasta la tabla de notificaciones de la UI.

Siguiente nivel: [Tareas y preguntas avanzadas](08_retos_avanzados.md).
