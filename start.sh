#!/bin/bash
# start.sh — Preparación local del Agente de ventas WhatsApp
# Uso: bash start.sh
#
# Qué hace:
#   1. Verifica que tengas Python 3.11 o superior
#   2. Crea un entorno virtual en .venv (si no existe)
#   3. Instala las dependencias de requirements.txt (+ pytest y pytest-asyncio
#      con versiones fijas, para las pruebas)
#
# Funciona en macOS/Linux y en Windows con Git Bash (detecta si el entorno
# virtual usa .venv/bin/python o .venv/Scripts/python.exe).
#   4. Copia .env.example a .env (si aún no tienes .env)
#   5. Te recuerda qué editar antes de arrancar

set -e
cd "$(dirname "$0")"

echo ""
echo "==========================================================="
echo "   Agente de ventas WhatsApp — preparación local"
echo "==========================================================="
echo ""

# ── 1. Python ────────────────────────────────────────────────
echo "  [1/4] Verificando Python..."
# En Windows (Git Bash) muchas veces solo existe "python" o el lanzador "py"
if [ -z "$PYTHON_BIN" ]; then
    for candidato in python3 python py; do
        if command -v "$candidato" &> /dev/null && "$candidato" -c 'import sys' &> /dev/null; then
            PYTHON_BIN="$candidato"
            break
        fi
    done
fi
PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" &> /dev/null; then
    echo "  ERROR: no se encontró $PYTHON_BIN. Instálalo desde https://python.org/downloads"
    exit 1
fi
if ! "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
    echo "  ERROR: necesitas Python 3.11 o superior (tienes $("$PYTHON_BIN" --version))."
    echo "  Si tienes otra versión instalada: PYTHON_BIN=python3.11 bash start.sh"
    exit 1
fi
echo "  OK — $("$PYTHON_BIN" --version)"

# ── 2. Entorno virtual ───────────────────────────────────────
echo "  [2/4] Preparando entorno virtual (.venv)..."
if [ ! -d ".venv" ]; then
    "$PYTHON_BIN" -m venv .venv
fi
# Ruta del Python del entorno virtual: bin/ en macOS/Linux, Scripts/ en Windows
if [ -x ".venv/bin/python" ]; then
    VENV_PY=".venv/bin/python"
elif [ -f ".venv/Scripts/python.exe" ]; then
    VENV_PY=".venv/Scripts/python.exe"
else
    echo "  ERROR: no se encontró el Python de .venv (ni .venv/bin/python ni .venv/Scripts/python.exe)."
    echo "  Borra la carpeta .venv y vuelve a correr: bash start.sh"
    exit 1
fi
VENV_DIR="$(dirname "$VENV_PY")"
echo "  OK — .venv listo ($VENV_PY)"

# ── 3. Dependencias ──────────────────────────────────────────
echo "  [3/4] Instalando dependencias (puede tardar un par de minutos)..."
"$VENV_PY" -m pip install --quiet --upgrade pip
# Versiones fijas de las herramientas de prueba (las mismas con que se probó el proyecto)
"$VENV_PY" -m pip install --quiet -r requirements.txt "pytest==9.2.0" "pytest-asyncio==1.5.0"
echo "  OK — dependencias instaladas"

# ── 4. Archivo .env y carpetas ───────────────────────────────
echo "  [4/4] Revisando configuración..."
mkdir -p knowledge data
if [ ! -f ".env" ]; then
    cp .env.example .env
    echo "  Creado .env a partir de .env.example"
else
    echo "  Ya existe .env (no se toca)"
fi

echo ""
echo "==========================================================="
echo "  Listo. Antes de arrancar, edita:"
echo ""
echo "    .env                   → ANTHROPIC_API_KEY, datos de Evolution API, etc."
echo "    config/business.yaml   → nombre del negocio, moneda, zona horaria, imágenes…"
echo "    config/prompts.yaml    → guion de ventas, catálogo y precios"
echo "    knowledge/             → fotos que el agente puede enviar"
echo ""
echo "  Pruebas:      $VENV_PY -m pytest -q"
echo "  Arrancar:     $VENV_DIR/uvicorn agent.main:app --reload --port 8000"
echo "  Con Docker:   docker compose up -d --build"
echo "==========================================================="
echo ""
