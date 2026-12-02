import ctypes
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import serial.tools.list_ports

BASE_DIR = Path(__file__).resolve().parent
SERVER_URL = "http://127.0.0.1:8000"
CHECK_NOW_URL = f"{SERVER_URL}/api/check-now"
STATUS_URL = f"{SERVER_URL}/api/status"
CREATE_NO_WINDOW = 0x08000000


def trava_instancia_unica() -> object:
    kernel32 = ctypes.windll.kernel32
    mutex = kernel32.CreateMutexW(None, False, "Local\\MonitorTermicoArduinoUSBWatcher_v1")
    if kernel32.GetLastError() == 183:
        sys.exit(0)
    return mutex


def porta_usb_conectada() -> bool:
    for p in serial.tools.list_ports.comports():
        hwid = (p.hwid or "").upper()
        desc = (p.description or "").upper()
        bluetooth = "BTHENUM" in hwid or "BLUETOOTH" in desc
        usb = ("USB" in hwid) or (p.vid is not None)
        if usb and not bluetooth:
            return True
    return False


def servidor_ativo() -> bool:
    try:
        with urllib.request.urlopen(STATUS_URL, timeout=0.6) as resp:
            return resp.status == 200
    except Exception:
        return False


def iniciar_servidor() -> None:
    if not servidor_ativo():
        python_exe = Path(sys.executable)
        pythonw = python_exe.with_name("pythonw.exe")
        runner = str(pythonw if pythonw.exists() else python_exe)
        subprocess.Popen(
            [
                runner,
                "-m",
                "uvicorn",
                "app:app",
                "--host",
                "127.0.0.1",
                "--port",
                "8000",
                "--no-access-log",
            ],
            cwd=str(BASE_DIR),
            creationflags=CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(30):
            if servidor_ativo():
                break
            time.sleep(0.2)

    try:
        req = urllib.request.Request(CHECK_NOW_URL, method="POST", data=b"{}")
        urllib.request.urlopen(req, timeout=1.5).read()
    except Exception:
        pass


def abrir_painel() -> None:
    try:
        os.startfile("http://localhost:8000")
    except Exception:
        subprocess.Popen(
            ["cmd.exe", "/c", "start", "", "http://localhost:8000"],
            creationflags=CREATE_NO_WINDOW,
        )


def main() -> None:
    _mutex = trava_instancia_unica()

    conectado_agora = porta_usb_conectada()
    ativo_no_boot = servidor_ativo()

    if conectado_agora and not ativo_no_boot:
        iniciar_servidor()
        abrir_painel()

    estava_conectado = conectado_agora
    leituras_ausentes = 0
    ultimo_disparo = 0.0

    while True:
        presente = porta_usb_conectada()

        if presente:
            leituras_ausentes = 0
            if not estava_conectado:
                estava_conectado = True
                agora = time.time()
                if agora - ultimo_disparo >= 3.0:
                    ultimo_disparo = agora
                    iniciar_servidor()
                    abrir_painel()
        else:
            if estava_conectado:
                leituras_ausentes += 1
                if leituras_ausentes >= 2:
                    estava_conectado = False

        time.sleep(0.3)


if __name__ == "__main__":
    main()
