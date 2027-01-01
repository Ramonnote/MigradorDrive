#!/usr/bin/env bash
# Abre o Migrador OneDrive -> Google Drive no Linux.
cd "$(dirname "$0")"
if [ -d .venv ]; then
  . .venv/bin/activate
fi
exec python3 migrador.py
