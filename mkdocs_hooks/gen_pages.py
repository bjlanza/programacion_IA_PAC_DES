"""Genera páginas de la documentación que no viven en docs/.

- ``referencia/scripts.md``: cabecera de comentarios de cada script ``.sh`` (se mantiene
  sincronizada con los scripts: basta con editar su cabecera).
- ``notebooks/*.ipynb``: copia de los notebooks (viven fuera de docs/) para que
  mkdocs-jupyter los renderice. Funciona igual en Linux (CI) y en Windows.
"""

from pathlib import Path

import mkdocs_gen_files

ROOT = Path(__file__).resolve().parent.parent
REPO = "https://github.com/bjlanza/programacion_IA_PAC_DES/blob/main"
SCRIPT_DIRS = [".devcontainer", "tests", "jobs"]


def cabecera(path: Path) -> str:
    """Primer bloque contiguo de comentarios tras el shebang (sin prefijo ``# ``)."""
    lineas = []
    for linea in path.read_text(encoding="utf-8").splitlines()[1:]:
        if not linea.startswith("#") or linea.startswith("# ──"):
            break
        lineas.append(linea[2:] if linea.startswith("# ") else linea[1:])
    return "\n".join(lineas).strip()


partes = [
    "# Scripts\n",
    "Cabecera de cada script `.sh` del proyecto, generada automáticamente desde el propio "
    "script. Para cambiar el texto, edita los comentarios iniciales del script.\n",
]
for carpeta in SCRIPT_DIRS:
    scripts = sorted((ROOT / carpeta).glob("*.sh"))
    if not scripts:
        continue
    partes.append(f"\n## `{carpeta}/`\n")
    for sh in scripts:
        rel = f"{carpeta}/{sh.name}"
        texto = cabecera(sh) or "(sin cabecera)"
        partes.append(f"### `{sh.name}`\n\n[Ver en GitHub]({REPO}/{rel})\n\n```text\n{texto}\n```\n")

with mkdocs_gen_files.open("referencia/scripts.md", "w", encoding="utf-8") as f:
    f.write("\n".join(partes))

for nb in sorted((ROOT / "notebooks").glob("*.ipynb")):
    with mkdocs_gen_files.open(f"notebooks/{nb.name}", "wb") as f:
        f.write(nb.read_bytes())
