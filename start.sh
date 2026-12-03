#!/usr/bin/env bash
set -eu

reload=false
if [ "$#" -gt 0 ]; then
    case "$1" in
        -h|--help)
            if [ "$#" -eq 1 ]; then
                echo "Usage: bash start.sh [--reload]"
                echo "Starts the Discord bot using the project .venv, if present."
                echo "Use --reload to restart after bot source or configuration changes."
                exit 0
            fi
            ;;
        --reload)
            if [ "$#" -eq 1 ]; then
                reload=true
            else
                echo "Usage: bash start.sh [--reload]" >&2
                exit 2
            fi
            ;;
        *)
            echo "Usage: bash start.sh [--reload]" >&2
            exit 2
            ;;
    esac
fi

cd -- "$(dirname -- "$0")"

if [ -x .venv/bin/python ]; then
    python=.venv/bin/python
elif [ -x .venv/Scripts/python.exe ]; then
    python=.venv/Scripts/python.exe
elif command -v python3 >/dev/null 2>&1; then
    python=python3
elif command -v python >/dev/null 2>&1; then
    python=python
else
    echo "Python not found. Install Python 3.12 or newer and the project dependencies." >&2
    exit 1
fi

if [ "$reload" = true ]; then
    exec "$python" -u dev_reload.py
fi
exec "$python" -m wisest_wizard
