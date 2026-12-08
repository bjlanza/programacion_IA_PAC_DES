#!/usr/bin/env sh
# ─────────────────────────────────────────────
# init_env.sh — crea o completa .devcontainer/.env a partir de .env.example
#
# Qué hace: si .env no existe lo copia de .env.example. Si ya existe, añade al
#           final las variables nuevas de .env.example que falten, SIN tocar los
#           valores que ya tengas (útil tras sincronizar el repositorio).
# Uso:      lo ejecuta devcontainer.json (initializeCommand) antes de arrancar
#           los contenedores. A mano: sh .devcontainer/init_env.sh
# ─────────────────────────────────────────────
set -eu

cd "$(dirname "$0")"
EXAMPLE=".env.example"
TARGET=".env"

if [ ! -f "$TARGET" ]; then
  cp "$EXAMPLE" "$TARGET"
  echo "init_env: creado .devcontainer/.env desde .env.example"
  exit 0
fi

# Si .env no termina en salto de línea, añadirlo antes de agregar variables
if [ -s "$TARGET" ] && [ -n "$(tail -c 1 "$TARGET")" ]; then
  echo >> "$TARGET"
fi

added=""
while IFS= read -r line || [ -n "$line" ]; do
  line=$(printf '%s' "$line" | tr -d '\r')
  case "$line" in
    ''|'#'*) continue ;;
  esac
  key=${line%%=*}
  if ! grep -q "^${key}=" "$TARGET"; then
    if [ -z "$added" ]; then
      printf '\n# Añadidas automáticamente desde .env.example (%s)\n' "$(date +%F)" >> "$TARGET"
    fi
    printf '%s\n' "$line" >> "$TARGET"
    added="$added $key"
  fi
done < "$EXAMPLE"

if [ -n "$added" ]; then
  echo "init_env: variables nuevas añadidas a .devcontainer/.env:$added"
else
  echo "init_env: .devcontainer/.env ya está completo"
fi
