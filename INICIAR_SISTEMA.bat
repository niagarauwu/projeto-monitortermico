@echo off
chcp 65001 >nul
title Monitor Termico - Servidor Local (http://localhost:8000)
cd /d "%~dp0"
echo Iniciando servidor em http://localhost:8000 ...
start "" "http://localhost:8000"
python -m uvicorn app:app --host 127.0.0.1 --port 8000 --no-access-log
pause
