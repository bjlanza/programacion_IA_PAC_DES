# Tareas y preguntas básicas

Retos adicionales para afianzar lo esencial del pipeline. Complementan la [teoría](04_preguntas_teoria.md)
y los [ejercicios prácticos](05_ejercicios_practicos.md), sin repetirlos.

!!! info "Ficha del nivel"
    - **Nivel:** básico (el siguiente es el [intermedio](07_retos_intermedios.md) y después el [avanzado](08_retos_avanzados.md)).
    - **Requisitos:** Codespace arrancado y `source .devcontainer/init_pipeline.sh` ejecutado una vez; haber leído la [ficha técnica](02_ficha_tecnica.md).
    - **Tiempo estimado:** 3-4 horas en total (preguntas: 1 h; tareas: 2-3 h).
    - **Cómo entregar:** un único documento (PDF o Markdown) con capturas de pantalla, la salida de los comandos
      (texto, no solo foto) y explicaciones de 2-5 líneas con tus palabras. Indica siempre el comando que has usado.

!!! tip "Antes de empezar"
    Si algo no responde, consulta la [guía de depuración](03_debug_guide.md) y el [smoke test](00_smoke_test_checklist.md).
    Escribe `aliases` en el terminal para ver la lista de atajos disponibles.

---

## Preguntas

Responde con tus palabras y, cuando se pida, con evidencia del sistema en marcha.

### Servicios y puertos

1. **Puertos duales.** Mosquitto escucha en el puerto 1883 dentro de la red Docker y en el 11883 en el host. ¿Por qué hay dos números y cuál usa cada componente del pipeline?
2. **Quién habla con quién.** Dibuja (a mano o con texto) el camino de una lectura desde el simulador hasta Grafana nombrando cada servicio y cada topic por el que pasa.
3. **Contenedor o proceso.** De esta lista, indica qué corre como contenedor y qué como proceso Python en el workspace: Redpanda, `sim`, Flink JobManager, `bridge`, FastAPI, `rustfs-writer`.
4. **Consolas web.** ¿Qué puedes ver en la Redpanda Console, en la Flink UI y en la consola de RustFS que no puedas ver en Grafana?
5. **Alias frente a comando.** ¿Qué ventaja tiene usar `dc ps` o `dps` frente a `docker ps`? Pista: piensa en el nombre del proyecto compose.

### Datos y mensajes

6. **Esquema MQTT.** Enumera los campos que viajan en el mensaje del simulador (incluidos los de la cadena hash) y di para qué sirve cada uno.
7. **Tres unidades.** El simulador asigna una unidad fija a cada máquina (C, F o K). ¿Por qué no cambia la unidad de una máquina a lo largo del tiempo? ¿Qué problema aparecería si cambiara?
8. **Conversión a mano.** Convierte 154,4 °F y 338,15 K a grados Celsius y comprueba con los datos reales de `sensors_clean` que Flink obtiene lo mismo.
9. **Raw frente a clean.** Cita dos diferencias concretas entre un mensaje de `sensors_raw` y otro de `sensors_clean`.
10. **¿Qué es un DLQ?** Explica qué es una *dead-letter queue*, qué topic cumple ese papel aquí y qué tipos de mensaje acaban en él.
11. **Límite de 200 °C.** ¿Por qué el job de normalización descarta lecturas por encima de 200 °C después de convertirlas, y no antes?
12. **Fallos inyectados.** `--fault-rate` y `--anomaly-rate` suenan parecido. ¿En qué se diferencia un *fallo* (mensaje corrupto) de un *episodio de anomalía* (lectura válida pero rara)? ¿A dónde va cada uno?

### Almacenamiento y consulta

13. **Hot y cold.** ¿Qué datos viven en InfluxDB y cuáles en RustFS? ¿Con qué granularidad (por lectura o por minuto) en cada uno?
14. **NDJSON.** ¿Qué es el formato NDJSON y por qué es cómodo para escribir datos en streaming a ficheros?
15. **Particionado Hive.** En la ruta `year=.../month=.../day=.../hour=...`, ¿qué ventaja da a DuckDB que los datos estén organizados así?
16. **Umbral de alerta.** ¿Dónde está definido el umbral de 80 °C y qué componentes lo usan? (Busca en `.devcontainer/.env.example` y en el código.)

??? tip "Pista (pregunta 7)"
    Piensa en las ventanas de un minuto: si una máquina mezclara °C y °F, ¿qué significaría la media?

---

## Tareas

Cada tarea indica **objetivo**, **pasos**, **entregable** y **criterio de evaluación**.

### Tarea B1. Mapa de servicios

`dificultad: baja · tiempo: 20 min`

- **Objetivo:** reconocer los servicios del stack y sus puertos.
- **Pasos:**
    1. Ejecuta `dps` y `resources`.
    2. Abre en el navegador Redpanda Console, Flink UI, Grafana, Prometheus y la consola de RustFS (pestaña **Ports** del Codespace).
    3. Completa una tabla: servicio, puerto host, puerto contenedor, para qué sirve.
- **Entregable:** la tabla y la salida de `dps` y `resources`.
- **Criterio:** todos los servicios de la [ficha técnica](02_ficha_tecnica.md) aparecen con sus puertos correctos.

### Tarea B2. Simulador reproducible

`dificultad: baja · tiempo: 25 min`

- **Objetivo:** entender que una semilla fija produce datos repetibles.
- **Pasos:**
    1. Ejecuta dos veces `python src/01_ingestion/sensor_simulator.py --machines 2 --once --seed 42 --reset-chain` y guarda la salida.
    2. Repite con `--seed 43`.
    3. Compara: ¿qué coincide y qué cambia? Revisa el `--help` para entender cada opción.
- **Entregable:** las cuatro salidas (o sus fragmentos relevantes) y una explicación breve.
- **Criterio:** identifica correctamente qué parte depende de la semilla y qué parte (marcas de tiempo, hashes) no tiene por qué coincidir y por qué.

??? tip "Pista"
    Los hashes dependen del mensaje anterior. Con `--reset-chain` la cadena empieza de cero.

### Tarea B3. Escuchar MQTT en directo

`dificultad: baja · tiempo: 20 min`

- **Objetivo:** ver el mensaje crudo antes de que el pipeline lo toque.
- **Pasos:** instala el cliente con `mqtt-install` (una sola vez), lanza `mqtt-sub` en un terminal y `sim` en otro durante un minuto.
- **Entregable:** captura de 5 mensajes y una tabla con el tipo y el significado de cada campo.
- **Criterio:** cada campo está explicado y se distingue qué es dato del sensor y qué es metadato de integridad.

### Tarea B4. Topics, mensajes y DLQ

`dificultad: baja · tiempo: 30 min`

- **Objetivo:** seguir un mensaje por los topics y localizar rechazos.
- **Pasos:**
    1. Con `sim` en marcha, abre la Redpanda Console y localiza el mismo `device_id` en `sensors_raw` y `sensors_clean`.
    2. Lanza el simulador un rato con `--fault-rate 0.4` y busca mensajes en `sensors_invalid`.
    3. Anota el campo `reason` de tres mensajes distintos.
- **Entregable:** capturas de ambos topics y de tres entradas del DLQ.
- **Criterio:** explica por qué se rechazó cada mensaje y qué parte del pipeline lo hizo.

### Tarea B5. Conversión de unidades con pandas

`dificultad: baja-media · tiempo: 40 min`

- **Objetivo:** reproducir en un notebook la normalización de Flink.
- **Pasos:** abre `nb`, crea un notebook nuevo en `notebooks/` (no lo subas al repositorio si no te lo piden), consume 50 mensajes de `sensors_raw` con `confluent_kafka` (o léelos de los ficheros NDJSON), aplica tu propia conversión a Celsius y compara con `temperature_c` de `sensors_clean`.
- **Entregable:** el código y una tabla con la diferencia máxima observada.
- **Criterio:** diferencias inferiores al redondeo; se explica cualquier discrepancia.

### Tarea B6. Mirar el datalake

`dificultad: baja · tiempo: 25 min`

- **Objetivo:** localizar ficheros y entender el particionado.
- **Pasos:** `rustfs-status`, `s3 ls s3://datalake/ --recursive` y abre `s3web start` para verlo en el navegador. Cuenta ficheros y tamaño por hora.
- **Entregable:** salida de los comandos y captura de `s3web`.
- **Criterio:** se identifica cada nivel de la ruta y qué proceso escribe los ficheros.

### Tarea B7. Primeras consultas SQL con DuckDB

`dificultad: media · tiempo: 45 min`

- **Objetivo:** consultar el cold path con SQL.
- **Pasos:** en Python (consola o notebook) usa `duckdb` con `read_json` y `hive_partitioning=true` sobre el NDJSON del datalake (el ejercicio 5.2 de [ejercicios prácticos](05_ejercicios_practicos.md) explica la conexión a S3). Escribe tres consultas: (a) lecturas por máquina, (b) temperatura máxima por máquina, (c) las cinco lecturas más altas de la última hora.
- **Entregable:** las tres consultas y sus resultados.
- **Criterio:** las consultas funcionan, usan `GROUP BY`/`ORDER BY` correctamente y los resultados se interpretan.

??? tip "Pista"
    `s3_endpoint`, `s3_url_style='path'` y `s3_use_ssl=false` son los ajustes de DuckDB que suelen faltar con RustFS.

### Tarea B8. Leer logs y diagnosticar

`dificultad: baja-media · tiempo: 30 min`

- **Objetivo:** adquirir el hábito de leer logs antes de preguntar.
- **Pasos:** ejecuta `flink-status`, `flink-logs`, `rustfs-log` y `dc logs grafana`. Apaga el puente (`Ctrl+C` en `bridge`) un minuto y observa qué cambia en la Redpanda Console, en Grafana y en los logs. Vuelve a lanzarlo.
- **Entregable:** descripción de la secuencia observada con tres líneas de log relevantes.
- **Criterio:** relaciona correctamente causa y síntomas en los distintos servicios.

### Tarea B9. Recorrer el dashboard

`dificultad: baja · tiempo: 30 min`

- **Objetivo:** conocer la web Streamlit y el dashboard de Grafana.
- **Pasos:** lanza `ui` y `api`, abre cada pestaña de Streamlit y el dashboard "Salud del pipeline" de Grafana. Para cada una, anota qué fuente de datos usa y qué pregunta responde.
- **Entregable:** una tabla de pestaña/panel, fuente de datos y utilidad, con dos capturas.
- **Criterio:** las fuentes de datos están bien identificadas (InfluxDB, RustFS, Prometheus, API).

---

## Rúbrica general

| Criterio | Insuficiente | Suficiente | Excelente |
|---|---|---|---|
| Corrección técnica | Respuestas erróneas o sin evidencia | Correctas en lo esencial, con alguna imprecisión | Precisas y contrastadas con el sistema real |
| Evidencias | Sin capturas ni salidas de comandos | Capturas o salidas de la mayoría de tareas | Evidencias completas, legibles y con el comando usado |
| Comprensión | Copia comandos sin explicar | Explica qué hace cada paso | Relaciona los resultados con la arquitectura |
| Presentación | Desordenado | Ordenado y legible | Claro, conciso y bien estructurado |

Siguiente nivel: [Tareas y preguntas intermedias](07_retos_intermedios.md).
