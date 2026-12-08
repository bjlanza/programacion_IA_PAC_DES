# Referencia del código

Esta sección se genera automáticamente a partir de los *docstrings* del código fuente
(estilo Google) con [mkdocstrings](https://mkdocstrings.github.io/). Para mejorar una
página, edita el docstring en el código y haz *push* a `main`
(ver [Cómo se publica esta documentación](../publicacion.md)).

| Etapa | Módulos |
|-------|---------|
| [Ingesta](ingesta.md) | `sensor_simulator`, `mqtt_to_redpanda_bridge` |
| [Procesamiento (Flink)](procesamiento.md) | `hash_chain`, `transformations`, `validators` y los jobs de `jobs/` |
| [Almacenamiento](almacenamiento.md) | `kafka_to_rustfs`, `compact_to_parquet` |
| [API](api.md) | `main`, `anomaly_model` |
| [Web Streamlit](web.md) | `datasources`, `settings`, `style`, `app` y las vistas |
| [Scripts](scripts.md) | Cabecera de cada `.sh` |
