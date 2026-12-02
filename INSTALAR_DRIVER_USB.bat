@echo off
chcp 65001 >nul
title Instalador Driver USB CP2102

net session >nul 2>&1
if %errorLevel% neq 0 (
    echo Solicitando permissao de Administrador...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

pnputil.exe /add-driver "%~dp0drivers\cp210x_ms\silabser.inf" /install
echo.
echo Driver instalado. A porta COM sera reconhecida automaticamente pelo sistema.
pause
