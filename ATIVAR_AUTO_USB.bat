@echo off
chcp 65001 >nul
set "PYTHONW="
for /f "delims=" %%i in ('where pythonw.exe 2^>nul') do if not defined PYTHONW set "PYTHONW=%%i"
if not defined PYTHONW (
    echo pythonw.exe nao encontrado no PATH.
    pause
    exit /b 1
)
set "WATCHER=%~dp0usb_watcher.pyw"
reg add "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v "MonitorTermicoArduinoUSB" /t REG_SZ /d "\"%PYTHONW%\" \"%WATCHER%\"" /f >nul
start "" "%PYTHONW%" "%WATCHER%"
echo Inicializacao automatica ao conectar o USB ativada.
pause
