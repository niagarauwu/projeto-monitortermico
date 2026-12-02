import asyncio
import json
import re
import subprocess
import threading
import time
import unicodedata
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import serial
import serial.tools.list_ports
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DRIVER_INF_PATH = BASE_DIR / "drivers" / "cp210x_ms" / "silabser.inf"
DRIVER_BAT_PATH = BASE_DIR / "INSTALAR_DRIVER_USB.bat"

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
ESP_IDF_LINE_RE = re.compile(r"^[IWEVD]\s*\(\d+\)\s*([A-Za-z0-9_.-]+):\s*(.*)$")
PIPE_TEMP_RE = re.compile(r"\|\s*(-?\d+(?:[.,]\d+)?)\s*°?\s*C\s*\|", re.I)
EXPLICIT_C_RE = re.compile(r"(?<![:\w])(-?\d+(?:[.,]\d+)?)(?:\s*°\s*c|\s+c)\b", re.I)
STANDALONE_NUM_RE = re.compile(r"-?\d+(?:[.,]\d+)?")

ESP_SYSTEM_TAGS = {
    "wifi",
    "wifi_init",
    "phy_init",
    "esp_netif_handlers",
    "esp_netif_lwip",
    "esp-tls",
    "http_client",
    "transport_base",
    "mqtt_client",
    "cpu_start",
    "heap_init",
    "spi_flash",
    "system_api",
    "main_task",
    "efuse",
}

IGNORE_SUBSTRINGS = (
    "ets jun",
    "ets jul",
    "rst:0x",
    "boot:0x",
    "configsip:",
    "clk_drv:",
    "load:0x",
    "entry 0x",
    "mode:dio",
    "ho 0 tail",
    "api confirmou leitura",
    "fifo:",
    "envio #",
    "http ",
    "duracao ",
    "aguardando horario ntp",
    "limites recebidos",
    "<ba-add>",
    "<ba-del>",
)

COOL_KEYWORDS = (
    "nao esquentou",
    "sem aquecimento",
    "temperatura normal",
    "temperatura ok",
    "not hot",
    "no heat",
    "normal",
    "estavel",
    "frio",
    "fria",
    "ambiente",
    "baixa",
    "resfriou",
    "seguro",
    "safe",
    "cool",
    "cold",
)

HOT_KEYWORDS = (
    "esquentou",
    "aquecimento",
    "superaquecimento",
    "aquecido",
    "aquecendo",
    "quente",
    "muito quente",
    "temperatura alta",
    "acima do limite",
    "alerta",
    "perigo",
    "fogo",
    "chama",
    "alta",
    "overheat",
    "heated",
    "heating",
    "hot",
    "warm",
)


def strip_accents(text: str) -> str:
    normalized = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")


def now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


def inspect_usb_hardware() -> Dict[str, Any]:
    try:
        proc = subprocess.run(
            ["pnputil.exe", "/enum-devices", "/connected"],
            capture_output=True,
            text=True,
            timeout=3,
            encoding="utf-8",
            errors="ignore",
        )
        blocks = re.split(r"\r?\n\r?\n+", proc.stdout)
        for block in blocks:
            upper = block.upper()
            is_known_usb_serial = any(
                vid in upper
                for vid in (
                    "VID_10C4&PID_EA60",
                    "VID_1A86&PID_7523",
                    "VID_1A86&PID_55D4",
                    "VID_2341&",
                    "VID_2A03&",
                    "VID_0403&PID_6001",
                    "VID_303A&",
                )
            )
            if not is_known_usb_serial:
                continue

            desc_match = re.search(r"(?:Device Description|Descrição do Dispositivo)\s*:\s*(.+)", block, re.I)
            status_match = re.search(r"Status\s*:\s*(.+)", block, re.I)
            prob_match = re.search(r"(?:Problem Code|Código de Problema)\s*:\s*(\d+)", block, re.I)

            desc = desc_match.group(1).strip() if desc_match else "Controlador USB Serial (Arduino/ESP32)"
            status = status_match.group(1).strip() if status_match else ""
            prob_code = int(prob_match.group(1)) if prob_match else 0
            needs_driver = ("PROBLEM" in status.upper() or "PROBLEMA" in status.upper() or prob_code == 28)

            return {
                "usb_detected": True,
                "device_name": desc,
                "needs_driver": needs_driver,
                "problem_code": prob_code,
                "is_cp2102": "VID_10C4&PID_EA60" in upper,
            }
    except Exception:
        pass

    return {
        "usb_detected": False,
        "device_name": None,
        "needs_driver": False,
        "problem_code": 0,
        "is_cp2102": False,
    }


def list_available_ports() -> List[Dict[str, Any]]:
    ports = []
    for p in serial.tools.list_ports.comports():
        hwid = (p.hwid or "").upper()
        desc = p.description or p.device
        is_bluetooth = "BTHENUM" in hwid or "BLUETOOTH" in desc.upper()
        is_usb = ("USB" in hwid) or (p.vid is not None)
        ports.append(
            {
                "device": p.device,
                "description": desc,
                "hwid": p.hwid or "",
                "is_usb": is_usb and not is_bluetooth,
                "is_bluetooth": is_bluetooth,
                "vid": p.vid,
                "pid": p.pid,
            }
        )
    ports.sort(key=lambda x: (not x["is_usb"], x["device"]))
    return ports


def parse_serial_line(raw_line: str, raw_adc_threshold: float = 550.0) -> Optional[Dict[str, Any]]:
    cleaned = ANSI_RE.sub("", raw_line).strip()
    if not cleaned:
        return None

    idf_match = ESP_IDF_LINE_RE.match(cleaned)
    if idf_match:
        tag = idf_match.group(1).lower()
        payload = idf_match.group(2).strip()
        if tag in ESP_SYSTEM_TAGS or tag.startswith("wifi") or tag.startswith("esp"):
            return None
        pipe_temp = PIPE_TEMP_RE.search(payload)
        if pipe_temp and "limites recebidos" not in payload.lower():
            temp_c = round(float(pipe_temp.group(1).replace(",", ".")), 1)
            return {
                "temperature": temp_c,
                "explicit_heated": None,
                "raw": payload,
            }
        return None

    payload = cleaned
    lower_ascii = strip_accents(payload.lower())
    if any(pat in lower_ascii for pat in IGNORE_SUBSTRINGS):
        return None
    if payload.startswith("{") and payload.endswith("}"):
        try:
            data = json.loads(payload)
            if isinstance(data, dict):
                temp_val = None
                for k in ("temp", "temperature", "temperatura", "celsius", "t", "graus"):
                    if k in data and isinstance(data[k], (int, float)):
                        temp_val = round(float(data[k]), 1)
                        break

                heated_val = None
                for k in ("heated", "esquentou", "hot", "quente", "alerta", "alert"):
                    if k in data:
                        v = data[k]
                        if isinstance(v, bool):
                            heated_val = v
                        elif isinstance(v, (int, float)):
                            heated_val = bool(v)
                        elif isinstance(v, str):
                            heated_val = strip_accents(v.lower()) in ("true", "1", "sim", "esquentou", "quente", "hot")
                        break

                if temp_val is not None or heated_val is not None:
                    return {
                        "temperature": temp_val,
                        "explicit_heated": heated_val,
                        "raw": payload,
                    }
        except Exception:
            pass
    if lower_ascii in ("1", "high", "true", "on", "sim"):
        return {"temperature": None, "explicit_heated": True, "raw": payload}
    if lower_ascii in ("0", "low", "false", "off", "nao"):
        return {"temperature": None, "explicit_heated": False, "raw": payload}
    explicit_c = EXPLICIT_C_RE.search(lower_ascii)
    if explicit_c:
        temp_c = round(float(explicit_c.group(1).replace(",", ".")), 1)
        if -40.0 <= temp_c <= 160.0:
            return {"temperature": temp_c, "explicit_heated": None, "raw": payload}
    if STANDALONE_NUM_RE.fullmatch(lower_ascii):
        val = float(lower_ascii.replace(",", "."))
        if -40.0 <= val <= 160.0:
            return {"temperature": round(val, 1), "explicit_heated": None, "raw": payload}
        if 160.0 < val <= 4095.0:
            return {
                "temperature": None,
                "explicit_heated": val >= raw_adc_threshold,
                "raw": f"{payload} (ADC)",
            }
    for kw in COOL_KEYWORDS:
        if re.search(r"\b" + re.escape(kw) + r"\b", lower_ascii):
            return {"temperature": None, "explicit_heated": False, "raw": payload}

    for kw in HOT_KEYWORDS:
        if re.search(r"\b" + re.escape(kw) + r"\b", lower_ascii):
            return {"temperature": None, "explicit_heated": True, "raw": payload}

    return None


class MonitorState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.connected: bool = False
        self.port: Optional[str] = None
        self.port_description: Optional[str] = None
        self.baud: int = 115200
        self.preferred_port: str = "auto"
        self.preferred_baud: str = "auto"

        self.detection_mode: str = "fast"
        self.delta_sensitivity: float = 0.2
        self.threshold_c: float = 30.0

        self.heated: Optional[bool] = None
        self.temperature: Optional[float] = None
        self.baseline_c: Optional[float] = None
        self.prev_temp: Optional[float] = None
        self.prev_step: float = 0.0
        self.peak_temp: Optional[float] = None
        self.delta_c: float = 0.0
        self.step_c: float = 0.0
        self.heat_progress: float = 0.0
        self.temp_history: List[float] = []
        self.sample_seq: int = 0

        self.last_raw: str = ""
        self.last_update: Optional[str] = None
        self.heated_since: Optional[str] = None
        self.heat_events_count: int = 0

        self.simulation_mode: bool = False
        self.usb_info: Dict[str, Any] = inspect_usb_hardware()
        self.available_ports: List[Dict[str, Any]] = list_available_ports()
        self.recent_logs: List[Dict[str, str]] = []
        self.reconnect_flag = threading.Event()

    def reset_thermal_tracking(self) -> None:
        self.baseline_c = None
        self.prev_temp = None
        self.prev_step = 0.0
        self.peak_temp = None
        self.delta_c = 0.0
        self.step_c = 0.0
        self.heat_progress = 0.0

    def push_history(self, temp: float) -> None:
        self.sample_seq += 1
        self.temp_history.append(temp)
        if len(self.temp_history) > 48:
            self.temp_history = self.temp_history[-48:]

    def evaluate_temperature(self, temp: float) -> bool:
        self.push_history(temp)

        if self.detection_mode == "threshold":
            self.baseline_c = temp if self.baseline_c is None else self.baseline_c
            self.step_c = round(temp - self.prev_temp, 1) if self.prev_temp is not None else 0.0
            self.delta_c = round(temp - self.baseline_c, 1)
            self.prev_temp = temp
            is_hot = temp >= self.threshold_c
            self.heat_progress = 1.0 if is_hot else max(0.0, min(0.95, 1.0 - ((self.threshold_c - temp) / 4.0)))
            return is_hot

        if self.baseline_c is None or self.prev_temp is None:
            self.baseline_c = temp
            self.prev_temp = temp
            self.prev_step = 0.0
            self.peak_temp = temp
            self.delta_c = 0.0
            self.step_c = 0.0
            self.heat_progress = 0.0
            return temp >= max(self.threshold_c + 5.0, 42.0)

        step_rise = round(temp - self.prev_temp, 2)
        rise_over_base = round(temp - self.baseline_c, 2)
        sens = max(0.2, self.delta_sensitivity)
        two_step_climb = (self.prev_step >= 0.09 and step_rise >= 0.09)

        if self.heated is True:
            if self.peak_temp is None or temp > self.peak_temp:
                self.peak_temp = temp
            drop_from_peak = round(self.peak_temp - temp, 2)
            cooldown_drop = max(0.2, round(sens * 0.75, 2))

            if drop_from_peak >= cooldown_drop or rise_over_base <= 0.05:
                is_hot = False
                self.baseline_c = temp
                self.peak_temp = temp
            else:
                is_hot = True
        else:
            if rise_over_base >= sens or step_rise >= sens or two_step_climb:
                is_hot = True
                self.peak_temp = temp
            else:
                is_hot = False
                if temp < self.baseline_c:
                    self.baseline_c = temp
                elif step_rise <= 0.0 and rise_over_base > 0.0:
                    self.baseline_c = round(self.baseline_c + (temp - self.baseline_c) * 0.08, 2)

        self.prev_step = step_rise
        self.prev_temp = temp
        self.step_c = round(step_rise, 1)
        self.delta_c = round(temp - self.baseline_c, 1)
        if is_hot:
            self.heat_progress = 1.0
        else:
            raw_prog = max(0.0, self.delta_c / sens)
            if step_rise > 0 and raw_prog < 0.45:
                raw_prog = 0.45
            self.heat_progress = round(min(0.92, raw_prog), 2)
        return is_hot

    def add_log(self, text: str, kind: str = "serial") -> Dict[str, str]:
        entry = {"time": now_hms(), "text": text, "kind": kind}
        self.recent_logs.append(entry)
        if len(self.recent_logs) > 30:
            self.recent_logs = self.recent_logs[-30:]
        return entry

    def fast_packet(self, log_entry: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        with self.lock:
            return {
                "type": "reading",
                "seq": self.sample_seq,
                "connected": self.connected,
                "port": self.port,
                "baud": self.baud,
                "detection_mode": self.detection_mode,
                "delta_sensitivity": self.delta_sensitivity,
                "threshold_c": self.threshold_c,
                "heated": self.heated,
                "temperature": self.temperature,
                "baseline_c": round(self.baseline_c, 1) if self.baseline_c is not None else None,
                "delta_c": self.delta_c,
                "step_c": self.step_c,
                "heat_progress": self.heat_progress,
                "last_update": self.last_update,
                "heated_since": self.heated_since,
                "simulation_mode": self.simulation_mode,
                "log_entry": log_entry,
            }

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "type": "full",
                "seq": self.sample_seq,
                "connected": self.connected,
                "port": self.port,
                "port_description": self.port_description,
                "baud": self.baud,
                "preferred_port": self.preferred_port,
                "preferred_baud": self.preferred_baud,
                "detection_mode": self.detection_mode,
                "delta_sensitivity": self.delta_sensitivity,
                "threshold_c": self.threshold_c,
                "heated": self.heated,
                "temperature": self.temperature,
                "baseline_c": round(self.baseline_c, 1) if self.baseline_c is not None else None,
                "delta_c": self.delta_c,
                "step_c": self.step_c,
                "heat_progress": self.heat_progress,
                "temp_history": self.temp_history[-48:],
                "last_raw": self.last_raw,
                "last_update": self.last_update,
                "heated_since": self.heated_since,
                "heat_events_count": self.heat_events_count,
                "simulation_mode": self.simulation_mode,
                "usb_info": self.usb_info,
                "available_ports": self.available_ports,
                "recent_logs": self.recent_logs[-20:],
                "driver_inf_path": str(DRIVER_INF_PATH),
            }


state = MonitorState()
ws_clients: Set[WebSocket] = set()
main_loop: Optional[asyncio.AbstractEventLoop] = None
stop_worker = threading.Event()


async def broadcast_payload(data: Dict[str, Any]) -> None:
    if not ws_clients:
        return
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    stale: List[WebSocket] = []
    results = await asyncio.gather(
        *(ws.send_text(text) for ws in list(ws_clients)),
        return_exceptions=True,
    )
    for ws, res in zip(list(ws_clients), results):
        if isinstance(res, Exception):
            stale.append(ws)
    for ws in stale:
        ws_clients.discard(ws)


def push_to_clients(data: Dict[str, Any]) -> None:
    if main_loop and not main_loop.is_closed() and ws_clients:
        main_loop.call_soon_threadsafe(asyncio.create_task, broadcast_payload(data))


def looks_like_baud_mismatch(raw_bytes: bytes) -> bool:
    if not raw_bytes:
        return False
    bad = sum(1 for b in raw_bytes if b not in (9, 10, 13, 27) and not (32 <= b <= 126))
    return (bad / max(len(raw_bytes), 1)) > 0.35


def serial_worker() -> None:
    auto_bauds = [115200, 9600]
    baud_idx = 0
    last_usb_check = 0.0

    while not stop_worker.is_set():
        ports = list_available_ports()
        with state.lock:
            state.available_ports = ports
            pref_port = state.preferred_port
            pref_baud = state.preferred_baud

        target_port_info = None
        if pref_port != "auto":
            for p in ports:
                if p["device"].upper() == pref_port.upper():
                    target_port_info = p
                    break
        else:
            for p in ports:
                if p["is_usb"]:
                    target_port_info = p
                    break

        if target_port_info is None:
            now = time.time()
            if now - last_usb_check >= 2.5:
                usb = inspect_usb_hardware()
                last_usb_check = now
                changed = False
                with state.lock:
                    if state.connected or state.usb_info != usb:
                        state.connected = False
                        state.port = None
                        state.port_description = None
                        state.usb_info = usb
                        changed = True
                if changed:
                    push_to_clients(state.snapshot())
            state.reconnect_flag.wait(timeout=0.3)
            state.reconnect_flag.clear()
            continue

        if pref_baud != "auto":
            try:
                chosen_baud = int(pref_baud)
            except ValueError:
                chosen_baud = 115200
        else:
            if target_port_info.get("vid") != 0x10C4 and baud_idx == 0:
                auto_bauds = [9600, 115200]
            chosen_baud = auto_bauds[baud_idx % len(auto_bauds)]

        port_name = target_port_info["device"]
        state.reconnect_flag.clear()

        try:
            with serial.Serial(port=port_name, baudrate=chosen_baud, timeout=0.02) as ser:
                try:
                    ser.reset_input_buffer()
                except Exception:
                    pass

                with state.lock:
                    state.connected = True
                    state.port = port_name
                    state.port_description = target_port_info["description"]
                    state.baud = chosen_baud
                    state.reset_thermal_tracking()
                    state.usb_info = {
                        "usb_detected": True,
                        "device_name": target_port_info["description"],
                        "needs_driver": False,
                        "problem_code": 0,
                        "is_cp2102": target_port_info.get("vid") == 0x10C4,
                    }
                    if state.simulation_mode:
                        state.simulation_mode = False
                        state.heated = None
                        state.temperature = None
                    state.add_log(f"Conectado em {port_name} ({chosen_baud} baud)", "system")
                push_to_clients(state.snapshot())

                opened_at = time.time()
                valid_lines_seen = 0
                garbage_chunks = 0
                buf = bytearray()

                while not stop_worker.is_set() and not state.reconnect_flag.is_set():
                    waiting = ser.in_waiting
                    chunk = ser.read(waiting if waiting > 0 else 1)
                    if not chunk:
                        if (
                            state.preferred_baud == "auto"
                            and valid_lines_seen == 0
                            and (time.time() - opened_at) > 6.0
                        ):
                            baud_idx += 1
                            break
                        continue

                    buf.extend(chunk)
                    if b"\n" not in buf:
                        if len(buf) > 2048:
                            buf.clear()
                        continue

                    lines = buf.split(b"\n")
                    buf = bytearray(lines.pop())

                    for raw_line in lines:
                        if not raw_line:
                            continue

                        if state.preferred_baud == "auto" and valid_lines_seen == 0 and looks_like_baud_mismatch(raw_line):
                            garbage_chunks += 1
                            if garbage_chunks >= 3:
                                baud_idx += 1
                                state.reconnect_flag.set()
                                break
                            continue

                        line_str = raw_line.decode("utf-8", errors="ignore").strip()
                        if not line_str:
                            continue

                        parsed = parse_serial_line(line_str)
                        if parsed is None:
                            continue

                        valid_lines_seen += 1
                        log_entry = None
                        should_push = False

                        with state.lock:
                            if not state.simulation_mode:
                                prev_heated = state.heated
                                temp_val = parsed["temperature"]
                                explicit_h = parsed["explicit_heated"]

                                if temp_val is not None:
                                    state.temperature = temp_val
                                    new_heated = (
                                        explicit_h
                                        if explicit_h is not None
                                        else state.evaluate_temperature(temp_val)
                                    )
                                else:
                                    new_heated = bool(explicit_h)

                                state.heated = new_heated
                                state.last_raw = parsed["raw"]
                                state.last_update = now_hms()
                                if new_heated and prev_heated is not True:
                                    state.heated_since = state.last_update
                                    state.heat_events_count += 1
                                elif not new_heated:
                                    state.heated_since = None

                                log_entry = state.add_log(parsed["raw"], "serial")
                                should_push = True

                        if should_push:
                            push_to_clients(state.fast_packet(log_entry))

        except Exception as exc:
            with state.lock:
                if state.connected:
                    state.add_log(f"Desconectado de {port_name}: {exc}", "error")
                state.connected = False
                state.port = None
            push_to_clients(state.snapshot())
            time.sleep(1.0)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global main_loop
    main_loop = asyncio.get_running_loop()
    stop_worker.clear()
    worker_thread = threading.Thread(target=serial_worker, daemon=True, name="arduino-serial-fast")
    worker_thread.start()
    yield
    stop_worker.set()
    state.reconnect_flag.set()


app = FastAPI(title="Monitor Termico Serial", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class ConfigUpdate(BaseModel):
    preferred_port: Optional[str] = None
    preferred_baud: Optional[str] = None
    detection_mode: Optional[str] = None
    delta_sensitivity: Optional[float] = None
    threshold_c: Optional[float] = None
    recalibrate_base: Optional[bool] = None


class SimulationInput(BaseModel):
    mode: str
    temperature: Optional[float] = None


class ExternalSerialReading(BaseModel):
    line: str


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/status")
async def get_status() -> JSONResponse:
    return JSONResponse(state.snapshot())


@app.post("/api/config")
async def update_config(cfg: ConfigUpdate) -> JSONResponse:
    need_reconnect = False
    with state.lock:
        if cfg.preferred_port is not None and cfg.preferred_port != state.preferred_port:
            state.preferred_port = cfg.preferred_port
            need_reconnect = True
        if cfg.preferred_baud is not None and cfg.preferred_baud != state.preferred_baud:
            state.preferred_baud = cfg.preferred_baud
            need_reconnect = True
        if cfg.detection_mode in ("fast", "threshold"):
            state.detection_mode = cfg.detection_mode
        if cfg.delta_sensitivity is not None:
            state.delta_sensitivity = max(0.2, min(5.0, round(float(cfg.delta_sensitivity), 1)))
        if cfg.threshold_c is not None:
            state.threshold_c = round(float(cfg.threshold_c), 1)
        if cfg.recalibrate_base and state.temperature is not None:
            state.baseline_c = state.temperature
            state.peak_temp = state.temperature
            state.prev_step = 0.0
            state.delta_c = 0.0
            state.step_c = 0.0
            state.heat_progress = 0.0
            state.heated = False
            state.heated_since = None

        if state.temperature is not None and state.detection_mode == "threshold":
            prev = state.heated
            state.heated = state.temperature >= state.threshold_c
            if state.heated and prev is not True:
                state.heated_since = now_hms()
            elif not state.heated:
                state.heated_since = None

    if need_reconnect:
        state.reconnect_flag.set()

    snap = state.snapshot()
    await broadcast_payload(snap)
    return JSONResponse(snap)


@app.post("/api/simulate")
async def simulate_state(sim: SimulationInput) -> JSONResponse:
    with state.lock:
        if sim.mode == "off":
            state.simulation_mode = False
            state.reset_thermal_tracking()
            if not state.connected:
                state.heated = None
                state.temperature = None
                state.heated_since = None
            state.add_log("Modo teste desativado", "system")
        elif sim.mode == "hot":
            state.simulation_mode = True
            prev = state.heated
            state.heated = True
            base = state.baseline_c if state.baseline_c is not None else 24.0
            state.baseline_c = base
            state.temperature = sim.temperature if sim.temperature is not None else round(base + 1.2, 1)
            state.delta_c = round(state.temperature - base, 1)
            state.step_c = 0.6
            state.heat_progress = 1.0
            state.push_history(state.temperature)
            state.last_update = now_hms()
            if prev is not True:
                state.heated_since = state.last_update
                state.heat_events_count += 1
            state.add_log(f"[Teste] Temp: {state.temperature} °C -> ESQUENTOU", "sim")
        elif sim.mode == "cool":
            state.simulation_mode = True
            state.heated = False
            base = state.baseline_c if state.baseline_c is not None else 24.0
            state.baseline_c = base
            state.temperature = sim.temperature if sim.temperature is not None else round(base, 1)
            state.delta_c = 0.0
            state.step_c = 0.0
            state.heat_progress = 0.0
            state.push_history(state.temperature)
            state.last_update = now_hms()
            state.heated_since = None
            state.add_log(f"[Teste] Temp: {state.temperature} °C -> NORMAL", "sim")

    snap = state.snapshot()
    await broadcast_payload(snap)
    return JSONResponse(snap)


@app.post("/api/webserial-line")
async def ingest_webserial_line(item: ExternalSerialReading) -> JSONResponse:
    parsed = parse_serial_line(item.line)
    if parsed is not None:
        with state.lock:
            state.simulation_mode = False
            prev = state.heated
            if parsed["temperature"] is not None:
                state.temperature = parsed["temperature"]
                state.heated = (
                    parsed["explicit_heated"]
                    if parsed["explicit_heated"] is not None
                    else state.evaluate_temperature(parsed["temperature"])
                )
            else:
                state.heated = bool(parsed["explicit_heated"])
            state.last_raw = parsed["raw"]
            state.last_update = now_hms()
            if state.heated and prev is not True:
                state.heated_since = state.last_update
            elif not state.heated:
                state.heated_since = None
            entry = state.add_log(f"[WebSerial] {parsed['raw']}", "serial")
        await broadcast_payload(state.fast_packet(entry))
    return JSONResponse({"ok": True})


@app.get("/api/download-driver-bat")
async def download_driver_bat() -> FileResponse:
    return FileResponse(
        str(DRIVER_BAT_PATH),
        media_type="application/octet-stream",
        filename="INSTALAR_DRIVER_USB.bat",
    )


@app.post("/api/check-now")
async def check_now() -> JSONResponse:
    ports = list_available_ports()
    usb = inspect_usb_hardware()
    with state.lock:
        state.available_ports = ports
        if not state.connected:
            state.usb_info = usb
    state.reconnect_flag.set()
    snap = state.snapshot()
    await broadcast_payload(snap)
    return JSONResponse(snap)


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    ws_clients.add(ws)
    try:
        await ws.send_text(json.dumps(state.snapshot(), ensure_ascii=False, separators=(",", ":")))
        while True:
            msg = await ws.receive_text()
            if msg == "ping":
                await ws.send_text(json.dumps(state.fast_packet(), ensure_ascii=False, separators=(",", ":")))
    except WebSocketDisconnect:
        ws_clients.discard(ws)
    except Exception:
        ws_clients.discard(ws)
