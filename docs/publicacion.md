# Cómo se publica esta documentación

!!! note "Página para el profesorado"
    Explica cómo publicar esta web desde el repositorio del curso. Para estudiar no
    necesitas nada de esto: en el Codespace la documentación se abre con el alias `docs`.

Esta web se genera con [MkDocs Material](https://squidfunk.github.io/mkdocs-material/) a partir de:

- los ficheros `docs/*.md`,
- los *docstrings* del código (`src/`, `jobs/`) con mkdocstrings,
- los notebooks de `notebooks/`,
- la cabecera de comentarios de cada script `.sh`.

## Flujo de trabajo

1. Edita un *docstring* (estilo Google), un `.md` de `docs/` o la cabecera de un `.sh`.
2. Haz *push*. En **cualquier rama** (y en los *pull requests*) el workflow
   **Documentación (GitHub Pages)** (`.github/workflows/docs.yml`) solo genera la web con
   `mkdocs build --strict` para comprobar que no hay errores ni enlaces rotos.
3. En `main`, y solo si el repositorio tiene la variable `PUBLICAR_DOCS=true`, además la
   publica en GitHub Pages: `https://<usuario-u-organización>.github.io/<repositorio>/`.
   La URL, el enlace al repositorio y el botón "editar" se calculan a partir del
   repositorio donde se ejecuta, así que sirve igual en el repo personal, en el de empresa
   y en los forks.

El directorio `site/` es solo salida de la generación y no se sube a git.

## Previsualizar en el Codespace

```bash
docs        # alias de: mkdocs serve -a 0.0.0.0:8001  (puerto 8001, recarga automática)
```

Para comprobar que el build pasa como en CI: `mkdocs build --strict`.

## Configuración única en GitHub

!!! warning "Una vez en cada repositorio que deba publicar la web"
    La configuración de GitHub **no viaja** al sincronizar o hacer fork: hay que repetirla
    en cada repositorio (personal, de empresa...).

    1. Si el repositorio es un *fork*: pestaña **Actions** → activar los workflows.
    2. **Settings → Pages → Build and deployment → Source: GitHub Actions**.
    3. **Settings → Secrets and variables → Actions → Variables → New repository variable**:
       `PUBLICAR_DOCS` = `true`.
    4. Repositorio de una organización: comprobar que su política de Actions permite
       `actions/*` y `astral-sh/setup-uv`, y que el plan permite Pages (en repos privados
       requiere plan Team/Enterprise; con Enterprise la web puede ser privada).

    Sin la variable `PUBLICAR_DOCS` el workflow solo valida la web y **no falla**: así cualquier
    copia del repositorio sin publicación configurada no acumula errores.

## Escribir buenos docstrings

```python
def to_celsius(value: float, unit: str) -> float:
    """Convierte una temperatura a grados Celsius.

    Args:
        value: Temperatura en la unidad original.
        unit: Unidad de origen: ``C``, ``F`` o ``K``.

    Returns:
        Temperatura en grados Celsius.

    Raises:
        ValueError: Si la unidad no es válida.
    """
```
