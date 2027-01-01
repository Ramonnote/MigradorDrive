# Instala o necessario para rodar o Migrador no Windows (cria .venv na pasta do projeto).
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { throw "Python nao encontrado no PATH. Instale em https://www.python.org/downloads/ marcando 'Add python.exe to PATH'." }

Write-Host ">> Criando ambiente isolado (.venv)..."
if (-not (Test-Path .venv)) { python -m venv .venv }
& .\.venv\Scripts\python.exe -m pip install --upgrade pip
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt

Write-Host ">> Pronto. Para abrir: .\Abrir_Migrador.bat"
