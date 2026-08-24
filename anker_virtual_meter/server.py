#!/usr/bin/env python3
"""Aggregate Home Assistant power sensors behind a local Shelly-like API."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math
import os
import re
import signal
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

OPTIONS_PATH = os.environ.get("OPTIONS_PATH", "/data/options.json")
with open(OPTIONS_PATH, encoding="utf-8") as options_file:
    OPTIONS = json.load(options_file)

INCLUDE_ENTITIES = list(dict.fromkeys(OPTIONS.get("include_entities", [])))
SUBTRACT_ENTITIES = list(dict.fromkeys(OPTIONS.get("subtract_entities", [])))
POLL_INTERVAL = float(OPTIONS.get("poll_interval", 1.0))
STALE_AFTER = int(OPTIONS.get("stale_after", 180))
API_FAILURE_HOLD = int(OPTIONS.get("api_failure_hold", 5))
MIN_POWER = float(OPTIONS.get("min_power", 0))
MAX_POWER = float(OPTIONS.get("max_power", 800))
LISTEN_PORT = int(OPTIONS.get("listen_port", 80))
DEVICE_NAME = str(OPTIONS.get("device_name") or "SOLIX Virtual Meter")
DEVICE_MAC = re.sub(r"[^0-9A-Fa-f]", "", str(OPTIONS.get("device_mac") or "02A1B2C3D4E5")).upper()
DEVICE_IP = str(OPTIONS.get("device_ip") or "")
WIFI_SSID = str(OPTIONS.get("wifi_ssid") or "")
HA_URL = os.environ.get("HA_API_URL", "http://supervisor/core/api").rstrip("/")
HA_TOKEN = os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("HA_TOKEN", "")

if not INCLUDE_ENTITIES:
    raise SystemExit("include_entities must contain at least one entity")
if set(INCLUDE_ENTITIES) & set(SUBTRACT_ENTITIES):
    raise SystemExit("an entity cannot be included and subtracted")
if MIN_POWER > MAX_POWER:
    raise SystemExit("min_power must not exceed max_power")
if not re.fullmatch(r"[0-9A-F]{12}", DEVICE_MAC):
    raise SystemExit("device_mac must contain exactly 12 hexadecimal digits")
if int(DEVICE_MAC[:2], 16) & 1:
    raise SystemExit("device_mac must be a unicast MAC address")
if not HA_TOKEN:
    raise SystemExit("SUPERVISOR_TOKEN/HA_TOKEN is missing")


@dataclasses.dataclass(frozen=True)
class EntityReading:
    value: float
    valid: bool
    age: float
    reason: str


@dataclasses.dataclass
class MeterState:
    power: float = 0.0
    updated_at: float = 0.0
    last_api_success: float = 0.0
    api_ok: bool = False
    detail: dict[str, dict] = dataclasses.field(default_factory=dict)
    error: str | None = None


STATE = MeterState()
STATE_LOCK = threading.Lock()
STOP = threading.Event()
STARTED_MONOTONIC = time.monotonic()


def iso_timestamp_to_epoch(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def parse_state(_entity_id: str, payload: dict, now: float) -> EntityReading:
    raw = payload.get("state")
    if raw in (None, "unknown", "unavailable"):
        return EntityReading(0.0, False, 0.0, str(raw))
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return EntityReading(0.0, False, 0.0, "not_numeric")
    if not math.isfinite(value):
        return EntityReading(0.0, False, 0.0, "not_finite")
    changed = iso_timestamp_to_epoch(payload.get("last_updated") or payload.get("last_changed"))
    if changed is None:
        return EntityReading(0.0, False, 0.0, "missing_timestamp")
    age = max(0.0, now - changed)
    if age > STALE_AFTER:
        return EntityReading(0.0, False, age, "stale")
    return EntityReading(value, True, age, "ok")


def fetch_state(entity_id: str, now: float) -> EntityReading:
    request = urllib.request.Request(
        f"{HA_URL}/states/{entity_id}",
        headers={"Authorization": f"Bearer {HA_TOKEN}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return EntityReading(0.0, False, 0.0, "not_found")
        raise
    return parse_state(entity_id, payload, now)


def calculate_power(readings: dict[str, EntityReading]) -> tuple[float, dict[str, dict]]:
    total = 0.0
    detail = {}
    include = set(INCLUDE_ENTITIES)
    for entity_id in INCLUDE_ENTITIES + SUBTRACT_ENTITIES:
        reading = readings[entity_id]
        sign = 1 if entity_id in include else -1
        contribution = sign * reading.value if reading.valid else 0.0
        total += contribution
        detail[entity_id] = {
            "value": round(reading.value, 3),
            "sign": sign,
            "contribution": round(contribution, 3),
            "valid": reading.valid,
            "age": round(reading.age, 1),
            "reason": reading.reason,
        }
    return round(min(MAX_POWER, max(MIN_POWER, total)), 3), detail


def poll_once() -> None:
    now = time.time()
    entities = INCLUDE_ENTITIES + SUBTRACT_ENTITIES
    power, detail = calculate_power({entity: fetch_state(entity, now) for entity in entities})
    with STATE_LOCK:
        changed = power != STATE.power
        STATE.power = power
        STATE.updated_at = now
        STATE.last_api_success = now
        STATE.api_ok = True
        STATE.detail = detail
        STATE.error = None
    if changed:
        print(f"power={power:.1f} W", flush=True)


def poll_loop() -> None:
    while not STOP.is_set():
        started = time.monotonic()
        try:
            poll_once()
        except Exception as exc:  # keep serving a fail-safe value during HA outages
            now = time.time()
            with STATE_LOCK:
                STATE.api_ok = False
                STATE.error = f"{type(exc).__name__}: {exc}"
                if not STATE.last_api_success or now - STATE.last_api_success > API_FAILURE_HOLD:
                    STATE.power = 0.0
                    STATE.updated_at = now
            print(f"poll_error={type(exc).__name__}: {exc}", flush=True)
        STOP.wait(max(0.05, POLL_INTERVAL - (time.monotonic() - started)))


def device_info() -> dict:
    return {
        "name": DEVICE_NAME,
        "id": f"shellypro3em-{DEVICE_MAC.lower()}",
        "mac": DEVICE_MAC,
        "slot": 0,
        "model": "SPEM-003CEBEU",
        "type": "SPEM-003CEBEU",
        "gen": 2,
        "fw_id": "20260311-095913/1.7.5-g9979d16",
        "ver": "1.7.5",
        "fw": "1.7.5",
        "app": "Pro3EM",
        "auth_en": False,
        "auth_domain": None,
        "discoverable": True,
        "num_emeters": 3,
        "profile": "triphase",
        "provision": "complete",
    }


def em_status(power: float) -> dict:
    voltage = 230.0
    current = abs(power) / voltage
    result = {"id": 0}
    for phase in "abc":
        active = power if phase == "a" else 0.0
        result.update({
            f"{phase}_current": round(current, 3) if phase == "a" else 0.0,
            f"{phase}_voltage": voltage,
            f"{phase}_act_power": active,
            f"{phase}_aprt_power": abs(active),
            f"{phase}_pf": 1.0 if active else 0.0,
            f"{phase}_freq": 50.0,
        })
    result.update({
        "n_current": None,
        "total_current": round(current, 3),
        "total_act_power": power,
        "total_aprt_power": abs(power),
        "user_calibrated_phase": [],
    })
    return result


def em_config() -> dict:
    return {
        "id": 0,
        "name": None,
        "blink_mode_selector": "active_energy",
        "phase_selector": "all",
        "monitor_phase_sequence": False,
        "ct_type": "3x63A",
        "reverse": {},
    }


def emdata_status() -> dict:
    result = {"id": 0, "total_act": 0.0, "total_act_ret": 0.0}
    for phase in "abc":
        result[f"{phase}_total_act_energy"] = 0.0
        result[f"{phase}_total_act_ret_energy"] = 0.0
    return result


def sys_status() -> dict:
    now = time.time()
    return {
        "mac": DEVICE_MAC,
        "restart_required": False,
        "time": time.strftime("%H:%M", time.localtime(now)),
        "unixtime": int(now),
        "uptime": max(0, int(time.monotonic() - STARTED_MONOTONIC)),
        "ram_size": 262144,
        "ram_free": 131072,
        "fs_size": 524288,
        "fs_free": 262144,
        "cfg_rev": 1,
        "kvs_rev": 0,
        "schedule_rev": 0,
        "webhook_rev": 0,
        "available_updates": {},
        "reset_reason": 1,
        "utc_offset": int((dt.datetime.now().astimezone().utcoffset() or dt.timedelta()).total_seconds()),
    }


def sys_config() -> dict:
    info = device_info()
    return {
        "device": {
            "name": info["name"], "mac": info["mac"], "fw_id": info["fw_id"],
            "discoverable": True, "eco_mode": False, "profile": "triphase",
        },
        "location": {"tz": time.tzname[0] or "UTC", "lat": 0.0, "lon": 0.0},
        "debug": {"level": 2, "file_level": None, "mqtt": {"enable": False},
                  "websocket": {"enable": False}, "udp": {"addr": None}},
        "ui_data": {},
        "rpc_udp": {"dst_addr": None, "listen_port": None},
        "sntp": {"server": "time.google.com"},
        "cfg_rev": 1,
    }


def wifi_status() -> dict:
    return {
        "sta_ip": DEVICE_IP or None,
        "status": "got ip" if DEVICE_IP else "disconnected",
        "ssid": WIFI_SSID or None,
        "rssi": -45 if WIFI_SSID else None,
    }


def wifi_config() -> dict:
    return {
        "ap": {"ssid": f"ShellyPro3EM-{DEVICE_MAC}", "is_open": True,
               "enable": False, "range_extender": {"enable": False}},
        "sta": {"ssid": WIFI_SSID or None, "is_open": False, "enable": True,
                "ipv4mode": "static", "ip": DEVICE_IP or None,
                "netmask": "255.255.255.0", "gw": None, "nameserver": None},
        "sta1": {"ssid": None, "is_open": True, "enable": False,
                 "ipv4mode": "dhcp", "ip": None, "netmask": None,
                 "gw": None, "nameserver": None},
        "roam": {"rssi_thr": -80, "interval": 60},
    }


def cloud_status() -> dict:
    # Real Shelly Cloud connectivity requires manufacturer provisioning.
    return {"connected": False}


def cloud_config() -> dict:
    return {"enable": False, "server": None}


def shelly_config() -> dict:
    return {
        "ble": {"enable": False, "rpc": {"enable": True}, "observer": {"enable": False}},
        "cloud": cloud_config(),
        "em:0": em_config(),
        "emdata:0": {"id": 0},
        "eth": {"enable": False, "ipv4mode": "dhcp", "ip": None,
                "netmask": None, "gw": None, "nameserver": None},
        "modbus": {"enable": False},
        "mqtt": {"enable": False, "server": None, "client_id": device_info()["id"],
                 "user": None, "topic_prefix": device_info()["id"], "rpc_ntf": True,
                 "status_ntf": False, "use_client_cert": False,
                 "enable_rpc": True, "enable_control": True},
        "sys": sys_config(),
        "wifi": wifi_config(),
        "ws": {"enable": False, "server": None, "ssl_ca": "ca.pem"},
    }


def shelly_status(power: float) -> dict:
    return {
        "ble": {}, "cloud": cloud_status(), "em:0": em_status(power),
        "emdata:0": emdata_status(), "eth": {"ip": None},
        "mqtt": {"connected": False}, "sys": sys_status(),
        "temperature:0": {"id": 0, "tC": 35.0, "tF": 95.0},
        "wifi": wifi_status(), "ws": {"connected": False},
    }


RPC_METHODS = [
    "Shelly.GetDeviceInfo", "Shelly.GetComponents", "Shelly.GetConfig",
    "Shelly.GetStatus", "Shelly.ListMethods", "EM.GetStatus", "EM.GetConfig",
    "EMData.GetStatus", "EMData.GetConfig", "Sys.GetStatus", "Sys.GetConfig",
    "WiFi.GetStatus", "WiFi.GetConfig", "Cloud.GetStatus", "Cloud.GetConfig",
    "Cloud.SetConfig", "Mqtt.GetStatus", "Mqtt.GetConfig", "WS.GetStatus",
    "WS.GetConfig", "Eth.GetStatus", "Eth.GetConfig", "Temperature.GetStatus",
]


def rpc_result(method: str, params: dict, power: float) -> dict:
    static = {
        "Shelly.GetDeviceInfo": device_info,
        "Shelly.GetConfig": shelly_config,
        "Shelly.GetStatus": lambda: shelly_status(power),
        "Shelly.ListMethods": lambda: {"methods": RPC_METHODS},
        "EM.GetStatus": lambda: em_status(power),
        "EM.GetConfig": em_config,
        "EMData.GetStatus": emdata_status,
        "EMData.GetConfig": lambda: {"id": 0},
        "Sys.GetStatus": sys_status,
        "Sys.GetConfig": sys_config,
        "WiFi.GetStatus": wifi_status,
        "WiFi.GetConfig": wifi_config,
        "Cloud.GetStatus": cloud_status,
        "Cloud.GetConfig": cloud_config,
        "Cloud.SetConfig": lambda: {"restart_required": False},
        "Mqtt.GetStatus": lambda: {"connected": False},
        "Mqtt.GetConfig": lambda: shelly_config()["mqtt"],
        "WS.GetStatus": lambda: {"connected": False},
        "WS.GetConfig": lambda: shelly_config()["ws"],
        "Eth.GetStatus": lambda: {"ip": None},
        "Eth.GetConfig": lambda: shelly_config()["eth"],
        "Temperature.GetStatus": lambda: {"id": int(params.get("id", 0)), "tC": 35.0, "tF": 95.0},
    }
    if method == "Shelly.GetComponents":
        components = [
            {"key": "em:0", "status": em_status(power), "config": em_config()},
            {"key": "emdata:0", "status": emdata_status(), "config": {"id": 0}},
            {"key": "sys", "status": sys_status(), "config": sys_config()},
            {"key": "wifi", "status": wifi_status(), "config": wifi_config()},
            {"key": "cloud", "status": cloud_status(), "config": cloud_config()},
        ]
        return {"components": components, "cfg_rev": 1, "offset": 0, "total": len(components)}
    if method not in static:
        raise KeyError(method)
    return static[method]()


class Handler(BaseHTTPRequestHandler):
    server_version = "ShellyHTTP/1.0"
    sys_version = ""

    def log_message(self, fmt: str, *args) -> None:
        print(f"http client={self.client_address[0]} {fmt % args}", flush=True)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        with STATE_LOCK:
            power = STATE.power
            health = {
                "ok": STATE.api_ok,
                "power": power,
                "updated_at": STATE.updated_at,
                "last_api_success": STATE.last_api_success,
                "error": STATE.error,
                "entities": dict(STATE.detail),
            }
        if path == "/shelly":
            self.send_json(200, device_info())
        elif path.startswith("/rpc/"):
            method = path.removeprefix("/rpc/")
            try:
                self.send_json(200, rpc_result(method, {}, power))
            except KeyError:
                self.send_json(404, {"code": 404, "message": f"No handler for {method}"})
        elif path == "/status":
            self.send_json(200, {
                "emeters": [
                    {"power": power, "reactive": 0.0, "voltage": 230.0, "is_valid": True},
                    {"power": 0.0, "reactive": 0.0, "voltage": 230.0, "is_valid": True},
                    {"power": 0.0, "reactive": 0.0, "voltage": 230.0, "is_valid": True},
                ],
                "total_power": power,
            })
        elif path == "/healthz":
            self.send_json(200 if health["ok"] else 503, health)
        else:
            self.send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if urlparse(self.path).path.rstrip("/") != "/rpc":
            self.send_json(404, {"error": "not_found"})
            return
        request = None
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 65536:
                raise ValueError("invalid content length")
            request = json.loads(self.rfile.read(length))
            if not isinstance(request, dict) or not isinstance(request.get("method"), str):
                raise ValueError("invalid RPC request")
            with STATE_LOCK:
                power = STATE.power
            response = {
                "id": request.get("id"),
                "src": device_info()["id"],
                "result": rpc_result(request["method"], request.get("params") or {}, power),
            }
            if request.get("src"):
                response["dst"] = request["src"]
            self.send_json(200, response)
        except KeyError:
            method = request.get("method") if isinstance(request, dict) else None
            self.send_json(200, {
                "id": request.get("id") if isinstance(request, dict) else None,
                "src": device_info()["id"],
                "error": {"code": 404, "message": f"No handler for {method}"},
            })
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {"code": 400, "message": str(exc)})

    def send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


def shutdown(_signum=None, _frame=None) -> None:
    STOP.set()


def main() -> None:
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    poll_once()
    threading.Thread(target=poll_loop, name="ha-poller", daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler)
    server.timeout = 0.5
    print(
        f"SOLIX Virtual Meter listening on 0.0.0.0:{LISTEN_PORT}; "
        f"include={len(INCLUDE_ENTITIES)} subtract={len(SUBTRACT_ENTITIES)}",
        flush=True,
    )
    while not STOP.is_set():
        server.handle_request()
    server.server_close()


if __name__ == "__main__":
    main()
