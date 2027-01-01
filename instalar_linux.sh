#!/usr/bin/env bash
# Instala o necessario para rodar o Migrador no Linux (Debian/Ubuntu/Mint/Zorin).
set -e
cd "$(dirname "$0")"

echo ">> Instalando Python, Tk (janela) e venv..."
sudo apt update
sudo apt install -y python3 python3-venv python3-tk xdg-utils

echo ">> Criando ambiente isolado (.venv) e instalando bibliotecas..."
python3 -m venv .venv
. .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

chmod +x abrir_migrador.sh
echo ">> Pronto. Para abrir:  ./abrir_migrador.sh"
