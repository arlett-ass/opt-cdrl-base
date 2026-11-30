#!/usr/bin/env bash
set -euo pipefail

cd "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
source scripts/load_env.sh
load_env_file .env

if [[ "${DYNAMODB_LOCAL:-true}" != true ]]; then
    echo 'ERROR M12: el ensayo requiere DYNAMODB_LOCAL=true.' >&2
    exit 1
fi
export DYNAMODB_LOCAL=true

PYTHON_BIN="${PYTHON:-}"
if [[ -z "$PYTHON_BIN" ]]; then
    if [[ -x .venv/bin/python ]]; then PYTHON_BIN=.venv/bin/python
    elif [[ -f .venv/Scripts/python.exe ]]; then PYTHON_BIN=.venv/Scripts/python.exe
    elif command -v python3 >/dev/null 2>&1; then PYTHON_BIN=python3
    else PYTHON_BIN=python
    fi
fi
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    echo 'ERROR M12: no se encontró Python. Activa el entorno con las dependencias del proyecto.' >&2
    exit 1
fi
if ! services="$(docker compose ps --status running --services)"; then
    echo 'ERROR M12: no se pudo consultar Docker Compose. Ejecuta make setup.' >&2
    exit 1
fi
for service in postgres dynamodb; do
    if ! grep -qx "$service" <<< "$services"; then
        echo "ERROR M12: $service no está activo en Compose. Ejecuta make setup." >&2
        exit 1
    fi
done

exec "$PYTHON_BIN" -m scripts.m12_release
