#!/usr/bin/env python3
"""DUCO MQTT bridge with explicitly opted-in, bounded boost control."""
import json
import hashlib
import copy
import fcntl
import stat
from datetime import datetime, timezone
import tempfile
import logging
import math
import os
from pathlib import Path
from collections import deque
import re
import signal
import sys
import threading
import time

VERSION = "1.1.6"
BASE = "duco/gateway"
SAFE_COMMANDS = frozenset(("SensorInfo", "FanSpeed", "Network", "SensorCtrlInfo"))
DIAGNOSTIC_COMMANDS = ("SwVersion", "BoardInfo", "CoreGetError", "Help /all")
MEASURE_COMMANDS = ("SensorInfo", "FanSpeed", "Network", "SensorCtrlInfo")
DIAGNOSTIC_INTERVAL = 900
CORE_DIAGNOSTIC_COMMANDS = DIAGNOSTIC_COMMANDS[:3]
READ_CHAR_DELAY = 0.008
# Firmware CLI prompts may be indented; a line delimiter is still mandatory.
READ_PROMPT = re.compile(rb"[\r\n][ \t]*>[ \t\r\n]*\Z")
SERVICE_COMMANDS = ("FanParaGet", "SensorCtrlParaGet", "VentCtrlParaGet")
PROFILE_COMMAND = "NodeConfigGet 1"
# label, unit, device_class, state_class
SENSORS = {
    "humidity": ("Luchtvochtigheid", "%", "humidity", "measurement"),
    "temperature": ("Luchttemperatuur", "°C", "temperature", "measurement"),
    "fan_rpm": ("Ventilatortoerental", "rpm", None, "measurement"),
    "fan_rpm_filtered": ("Ventilatortoerental gefilterd", "rpm", None, "measurement"),
    "target_percent": ("Ventilatie doel", "%", None, "measurement"),
    "humidity_request": ("Vochtvraag", "%", None, "measurement"),
    "mode": ("Ventilatiestand", None, None, None),
    "countdown": ("Resterende looptijd", "s", "duration", "measurement"),
}
LOG = logging.getLogger("duco")
STOP = threading.Event()

# Temporary passive logging only; no extra serial/MQTT calls or altered guards.
READ_DIAG_PATCH = 'duco-read-diag-20270101-1'
READ_DIAG_ACTIVATION = Path('/run/duco-read-diag-20270101.json')


def _read_diag_expiry():
    """Only a short, root-owned regular file may activate the two-hour window."""
    fd = None
    try:
        fd = os.open(READ_DIAG_ACTIVATION, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            return 0
        raw = os.read(fd, 513)
        if len(raw) > 512:
            return 0
        data = json.loads(raw.decode('ascii'))
        value = data.get('expires_at')
        if (data.get('patch_id') != READ_DIAG_PATCH or isinstance(value, bool)
                or not isinstance(value, (int, float)) or not math.isfinite(value)):
            return 0
        return value
    except Exception:
        return 0
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


class ReadDiagnostics:
    """Bounded observations of existing calls; failures must remain invisible."""
    def __init__(self, expires_at=0, clock=None, wall_time=None, logger=None):
        self.clock = clock if clock is not None else time.monotonic
        self.wall_time = wall_time if wall_time is not None else time.time
        self.logger = logger if logger is not None else LOG
        self.expires_at = expires_at
        self.deadline = None
        self.timeout_events = 0
        self.availability_events = 0
        self.port_generation = 0
        self.port = None
        try:
            remaining = float(expires_at) - self.wall_time()
            if math.isfinite(remaining) and 0 < remaining <= 7200:
                self.deadline = self.clock() + remaining
        except Exception:
            pass

    def active(self):
        return (self.deadline is not None and self.wall_time() < self.expires_at
                and self.clock() < self.deadline)

    def port_opened(self, port):
        try:
            self.port_generation += 1
            self.port = port
        except Exception:
            pass

    def started(self):
        try:
            if self.active():
                self._emit('diagnostics_enabled', {
                    'expires_at': self.expires_at, 'timeout_limit': 24,
                    'availability_limit': 48, 'tail_limit': 32,
                })
        except Exception:
            pass

    def _emit(self, event, fields):
        payload = dict(fields, patch=READ_DIAG_PATCH, event=event,
                       utc=datetime.fromtimestamp(self.wall_time(), timezone.utc).isoformat())
        self.logger.warning('DUCO_READ_DIAG %s',
                            json.dumps(payload, ensure_ascii=True, separators=(',', ':')))

    def timeout(self, port, command, received, started_at, read_only=False):
        try:
            if (not read_only or command != 'SensorCtrlInfo' or STOP.is_set()
                    or self.timeout_events >= 24 or not self.active()):
                return
            self.timeout_events += 1
            frame = bytes(received)
            tail = frame[-32:]
            self._emit('read_timeout', {
                'command': command, 'bytes': len(frame),
                'elapsed_s': round(max(0, self.clock() - started_at), 3),
                'port_generation': self.port_generation if port is self.port else None,
                'tail_bytes': len(tail), 'tail_hex': tail.hex(), 'tail_escaped': repr(tail),
                'has_cr': b'\r' in frame, 'has_lf': b'\n' in frame,
                'gt_count': frame.count(b'>'), 'prompt_at_end': bool(READ_PROMPT.search(frame)),
            })
        except Exception:
            pass

    def availability(self, previous, current, verified, status, announced,
                     enabled, maximum_known, proposal_pending):
        try:
            if (previous == current or self.availability_events >= 48
                    or not self.active()):
                return
            self.availability_events += 1
            self._emit('control_availability', {
                'previous': previous, 'current': current, 'verified': bool(verified),
                'status': str(status)[:32], 'announced': bool(announced),
                'enabled': bool(enabled), 'maximum_known': bool(maximum_known),
                'proposal_pending': bool(proposal_pending),
                'port_generation': self.port_generation,
            })
        except Exception:
            pass


_READ_DIAG = ReadDiagnostics(_read_diag_expiry())

# Optional read batches only. Safety measurement/authorisation paths bypass this.
READ_SCHEDULE_PATCH = 'duco-read-spread-20270101-1'
BACKGROUND_QUIET = 60
BACKGROUND_GOOD_MEASUREMENTS = 2
BACKGROUND_MIN_GAP = 10


class BackgroundReadSchedule:
    """One optional batch per new normal measurement on a settled UART."""
    def __init__(self, clock=None):
        self.clock = clock if clock is not None else time.monotonic
        self.port = None
        self.retries = None
        self.good_measurements = 0
        self.quiet_until = self.clock() + BACKGROUND_QUIET
        self.next_optional = 0
        self.sequence = 0
        self.event = None
        self.used_event = None

    def observe_port(self, port, retries):
        if port is not self.port or retries != self.retries:
            self.port, self.retries = port, retries
            self.good_measurements = 0
            self.quiet_until = self.clock() + BACKGROUND_QUIET
            self.event = None

    def begin_cycle(self, port, retries):
        self.event = None
        self.observe_port(port, retries)

    def failed(self, port, retries):
        self.observe_port(port, retries)
        self.good_measurements = 0
        self.quiet_until = self.clock() + BACKGROUND_QUIET
        self.event = None

    def measured(self, port, retries, normal=True):
        self.observe_port(port, retries)
        if not normal or port is None:
            self.good_measurements = 0
            self.event = None
            return
        self.good_measurements += 1
        self.sequence += 1
        self.event = self.sequence

    def ready(self):
        now = self.clock()
        return (self.port is not None and self.event is not None
                and self.event != self.used_event
                and self.good_measurements >= BACKGROUND_GOOD_MEASUREMENTS
                and now >= self.quiet_until and now >= self.next_optional)

    def claim(self):
        if not self.ready():
            return False
        self.used_event = self.event
        self.next_optional = self.clock() + BACKGROUND_MIN_GAP
        return True



def number(pattern, text):
    match = re.search(pattern, "\n".join(text.splitlines()), re.I | re.M)
    if not match:
        raise ValueError("Verwachte meetwaarde ontbreekt: " + pattern)
    return int(match.group(1))

def parse_box(network):
    header = box = None
    for line in network.splitlines():
        p = [v.strip() for v in line.strip().split("|")]
        if p[0].lower() == "node":
            header = [v.lower() for v in p]
        elif header and len(p) == len(header):
            row = dict(zip(header, p))
            if row.get("node") == "1" and row.get("type", "").upper() == "BOX":
                box = row
                break
    if box is None:
        raise ValueError("BOX node 1 niet gevonden")
    override = int(box["ovrl"])
    if override not in (*range(101), 255):
        raise ValueError("Invalid override")
    return box


def parse(sensor, fan, network, control):
    rh = number(r"^\s*RH\s*:\s*(\d+)", sensor) / 100
    temp = number(r"^\s*TEMP\s*:\s*(-?\d+)", sensor) / 10
    rpm = number(r"FanSpeed:\s*Actual\s+(\d+)", fan)
    filt = number(r"Filtered\s+(\d+)", fan)
    humidity_req = number(r"Hum output req\s*:\s*(\d+)", control)
    box = parse_box(network)
    target = int(box["trgt"])
    countdown = int(box["cntdwn"])
    mode = box["stat"].upper()
    if not (0 <= rh <= 100 and -40 <= temp <= 85 and
            0 <= rpm <= 10000 and 0 <= filt <= 10000 and
            0 <= target <= 100 and 0 <= humidity_req <= 100 and
            countdown >= 0 and mode not in ("", "-")):
        raise ValueError("Onverwachte meetwaarde")
    return dict(humidity=rh, temperature=temp, fan_rpm=rpm,
                fan_rpm_filtered=filt, target_percent=target,
                humidity_request=humidity_req, mode=mode, countdown=countdown,
                override_raw=int(box["ovrl"]))

def read_command(ser, command):
    if (command not in SAFE_COMMANDS and command not in DIAGNOSTIC_COMMANDS
            and command not in SERVICE_COMMANDS and command != PROFILE_COMMAND):
        raise ValueError("Niet toegestaan serial commando")
    return exchange(ser, command, char_delay=READ_CHAR_DELAY, read_only=True)

def exchange(ser, command, cleanup=False, char_delay=0.004, timeout=8, read_only=False):
    if read_only and command not in (*MEASURE_COMMANDS, *DIAGNOSTIC_COMMANDS, *SERVICE_COMMANDS, PROFILE_COMMAND):
        raise ValueError("Not an allowlisted read")
    ser.reset_input_buffer()
    for b in (command + "\r\n").encode("ascii"):
        written = ser.write(bytes([b]))
        if written is not None and written != 1:
            raise OSError(command + ": incomplete serial write")
        time.sleep(char_delay)
    received = bytearray()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and (cleanup or not STOP.is_set()):
        received.extend(ser.read(min(4096, ser.in_waiting or 1)))
        if len(received) > 16384:
            raise ValueError("Te groot antwoord")
        if (READ_PROMPT.search(received) if read_only else
                received.rstrip().endswith((b"\r>", b"\n>"))):
            if received.strip(b"\r\n \t>"):
                break
    else:
        _READ_DIAG.timeout(ser, command, received, deadline - timeout, read_only=read_only)
        raise TimeoutError(f"{command}: incomplete prompt ({len(received)} bytes)")
    raw = received.decode("ascii", errors="replace")
    lines = raw.splitlines()
    # A previous prompt may arrive just before the new echo. Strip only empty
    # lines and standalone prompts; never accept arbitrary preceding output.
    while lines and lines[0].strip() in ("", ">"):
        lines.pop(0)
    if lines and lines[0].lstrip().startswith("> "):
        lines[0] = lines[0].lstrip()[2:]
    if ("log data lost" in raw.lower() or "unknown cmd" in raw.lower() or
        "incorrect cmd" in raw.lower() or "failed" in raw.lower() or
        not lines or lines[0].strip().lower() != command.lower() or
        any(line.strip().lower() == command.lower() for line in lines[1:])):
        raise ValueError(command + ": antwoord of echo onbetrouwbaar")
    if read_only:
        # Allow trailing standalone empty prompts, but not a prompt followed by
        # more body text. Never assemble multiple replies into one read.
        last_body = next((i for i in range(len(lines)-1, -1, -1)
                          if lines[i].strip() not in ("", ">")), 0)
        if any(line.strip() == ">" for line in lines[1:last_body]):
            raise ValueError(command + ": extra prompt in reply")
    time.sleep(0.35)
    return "\r".join(lines)

def safe_read_detail(err):
    if isinstance(err, TimeoutError):
        msg = str(err)
        for cmd in (*MEASURE_COMMANDS, *DIAGNOSTIC_COMMANDS, *SERVICE_COMMANDS, PROFILE_COMMAND):
            if re.fullmatch(re.escape(cmd) + r": incomplete prompt \(\d{1,5} bytes\)", msg):
                return " (" + msg + ")"
    return ""

class SerialLink:
    """Keep the UART open; discard incomplete frames and reopen once on failure."""
    def __init__(self, path, factory=None, ceiling=80):
        self.path = path
        self.ceiling = ceiling
        self.factory = factory
        self.identity = None
        self.ser = None
        self.retries = 0
        self.failed_cycles = 0
        self.successful_cycles = 0

    def open(self):
        if self.ser is None:
            if self.factory is None:
                import serial
                self.factory = serial.Serial
            self.ser = self.factory(self.path, 115200, timeout=0.1, write_timeout=2,
                                   xonxoff=False, rtscts=False, dsrdtr=False,
                                   exclusive=True)
            _READ_DIAG.port_opened(self.ser)
            time.sleep(2) if STOP.is_set() else STOP.wait(2)
        return self.ser

    def close(self):
        ser, self.ser = self.ser, None
        if ser is not None:
            try:
                ser.close()
            except OSError:
                pass

    def measure(self):
        for attempt in range(2):
            if STOP.is_set():
                raise InterruptedError("Gateway stopping")
            try:
                ser = self.open()
                result = parse(*(read_command(ser, cmd) for cmd in MEASURE_COMMANDS))
                self.successful_cycles += 1
                return result
            except (OSError, ValueError, KeyError) as err:
                self.close()
                if attempt:
                    self.failed_cycles += 1
                    raise
                self.retries += 1
                LOG.warning("Serial read retry: %s%s", type(err).__name__, safe_read_detail(err))
                STOP.wait(1)

    def box(self, cleanup=False):
        if cleanup:
            return parse_box(exchange(self.open(), "Network", cleanup=True))
        return parse_box(read_command(self.open(), "Network"))

    def read_boost_limit(self):
        first = parse_service_parameters("FanParaGet", read_command(self.open(), "FanParaGet"))
        second = parse_service_parameters("FanParaGet", read_command(self.open(), "FanParaGet"))
        if first != second:
            raise ValueError("Fan limits inconsistent")
        return bounded_boost_limit(first, self.ceiling)

    def read_manual_profiles(self, cancelled=lambda: False):
        if cancelled():
            raise InterruptedError("Profile refresh deferred")
        first = parse_manual_profiles(read_command(self.open(), PROFILE_COMMAND))
        if cancelled():
            raise InterruptedError("Profile refresh deferred")
        second = parse_manual_profiles(read_command(self.open(), PROFILE_COMMAND))
        if first != second:
            raise ValueError("Manual profile reads inconsistent")
        return first

    def set_override(self, value, cleanup=False):
        # No caller-supplied command or arbitrary parameter can reach the UART.
        if type(value) is not int or (value != 255 and (value not in PERCENTAGES or value > self.ceiling)):
            raise ValueError("Override outside supported range")
        if cleanup and value != 255:
            raise ValueError("Cleanup can only restore AUTO")
        if STOP.is_set() and not cleanup:
            raise InterruptedError("Stopping")
        return exchange(self.open(), f"NodeSetOverrule 1 {value}", cleanup=cleanup, char_delay=0.008)

    def compatible(self, cleanup=False):
        ser = self.open()
        firmware = parse_diagnostic("SwVersion", exchange(ser, "SwVersion", cleanup=True) if cleanup else read_command(ser, "SwVersion"))
        raw = exchange(ser, "BoardInfo", cleanup=True) if cleanup else read_command(ser, "BoardInfo")
        board = parse_diagnostic("BoardInfo", raw)
        serials = re.findall(r"^\s*Serial\s*:\s*([A-Za-z0-9_-]+)\s*$", raw.replace("\r", "\n"), re.M)
        self.identity = None
        if (firmware.get("firmware") != "14033.5.4.0" or
                board.get("board") != "DUCO BMB-BASIC 2V3" or len(serials) != 1):
            return False
        self.identity = hashlib.sha256(serials[0].encode("ascii")).hexdigest()
        return True

    def diagnostics(self, cancelled=lambda: False):
        result = {}
        # Help /all is a long optional command. Avoid it during periodic
        # monitoring; actual successful reads establish command support.
        for command in CORE_DIAGNOSTIC_COMMANDS:
            if STOP.is_set() or cancelled():
                break
            try:
                result.update(parse_diagnostic(command, read_command(self.open(), command)))
            except (OSError, ValueError, KeyError) as err:
                self.close()
                LOG.warning("Optional DUCO diagnostic unavailable: %s (%s)%s", command, type(err).__name__, safe_read_detail(err))
                # Reacquire on the next regular measurement, not during a diagnostic burst.
                break
        return result


def parse_diagnostic(command, raw):
    """Only publish narrowly allowlisted fields, never raw replies or hardware IDs."""
    lines = [line.strip() for line in raw.splitlines()]
    if command == "SwVersion":
        values = [line for line in lines if re.fullmatch(r"\d{1,8}(?:\.\d{1,8}){2,4}", line)]
        return {"firmware": values[0]} if len(values) == 1 else {}
    if command == "BoardInfo":
        boards = [m.group(1).strip() for line in lines
                  if (m := re.fullmatch(r"Board\s*:\s*(DUCO [A-Za-z0-9 _.-]{1,60})", line))]
        return {"board": " ".join(boards[0].split())} if len(boards) == 1 else {}
    if command == "CoreGetError":
        body = [line for line in lines if line.lower() not in ("", ">", "done", "coregeterror")]
        if body == ["No error"]:
            return {"core_status": "no_error"}
        # A nonempty unexpected reply is not proof of a fault.
        return {"core_status": "unknown"}
    if command == "Help /all":
        names = {line.split()[0].lower() for line in lines if line}
        # Never publish the full command list; expose only our read capabilities.
        allowed = [cmd for cmd in (*MEASURE_COMMANDS, *DIAGNOSTIC_COMMANDS[:3])
                   if cmd.lower() in names]
        return {"read_commands": ", ".join(allowed) or "unknown"}
    raise ValueError("Not a diagnostic command")


def snapshot(path):
    link = SerialLink(path)
    try:
        return link.measure()
    finally:
        link.close()

def make_client(client_id):
    import paho.mqtt.client as mqtt
    if hasattr(mqtt, "CallbackAPIVersion"):
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id,
                           protocol=mqtt.MQTTv311)
    return mqtt.Client(client_id=client_id, protocol=mqtt.MQTTv311)

def preflight(cfg):
    """Check authentication without publishing or subscribing."""
    event = threading.Event()
    result = []
    client = make_client("duco-preflight")
    client.username_pw_set(cfg["username"], cfg["password"])
    def connected(c, u, f, reason, *args):
        result.append(reason == 0)
        event.set()
    client.on_connect = connected
    client.connect(cfg["broker"], cfg["port"], keepalive=30)
    client.loop_start()
    try:
        if not event.wait(10) or not result[0]:
            raise RuntimeError("MQTT-login niet geaccepteerd")
    finally:
        client.disconnect()
        client.loop_stop()
    print("MQTT authenticatie: OK")
    data = snapshot(cfg["serial"])
    print("DUCO meetframe: OK", json.dumps(data, ensure_ascii=False))

def discovery_payloads():
    device = {"identifiers": ["duco_gateway_v1"], "name": "DucoBox Silent",
              "manufacturer": "DUCO", "model": "USB serial MQTT gateway",
              "sw_version": VERSION}
    for key, (name, unit, cls, state_cls) in SENSORS.items():
        p = {"name": name, "unique_id": "duco_gateway_" + key,
             "state_topic": BASE + "/state",
             "value_template": "{{ value_json." + key + " }}",
             "availability_topic": BASE + "/availability",
             "expire_after": 120, "device": device}
        if unit is not None:
            p["unit_of_measurement"] = unit
        if cls is not None:
            p["device_class"] = cls
        if state_cls is not None:
            p["state_class"] = state_cls
        yield "homeassistant/sensor/duco_gateway/" + key + "/config", p

DIAGNOSTIC_SENSORS = {
    "firmware": "Firmware",
    "board": "Board",
    "core_status": "Core status",
    "read_commands": "Read commands",
    "serial_retries": "Serial retries",
    "failed_cycles": "Failed cycles",
    "successful_cycles": "Successful cycles",
    "service_read_failures": "Service read failures",
}


def diagnostic_payloads():
    device = {"identifiers": ["duco_gateway_v1"], "name": "DucoBox Silent",
              "manufacturer": "DUCO", "model": "USB serial MQTT gateway",
              "sw_version": VERSION}
    for key, name in DIAGNOSTIC_SENSORS.items():
        payload = {
            "name": name, "unique_id": "duco_gateway_" + key,
            "state_topic": BASE + "/diagnostics",
            "value_template": "{{ value_json." + key + " }}",
            "availability_topic": BASE + "/availability",
            "expire_after": 120, "entity_category": "diagnostic", "device": device}
        if key in ("serial_retries", "failed_cycles", "successful_cycles", "service_read_failures"):
            # Current values remain process-local counters; HA can collect reset-aware statistics.
            payload["state_class"] = "total_increasing"
        yield "homeassistant/sensor/duco_gateway/" + key + "/config", payload


# Only this exact firmware/board is eligible for experimental active control.
CONTROL_FLAG = Path("/opt/duco-gateway/control-enabled")
MARKER_PATH = Path("/var/lib/duco-gateway/owned-boost.json")
CONTROL_BASE = BASE + "/control"
# Normal ceiling 80%; higher ceilings require explicit local opt-in and
# matching physical commissioning. 100% is deliberately not exposed.
PREVIEW_CEILING = 80
HIGH_PREVIEW_CEILING = 90
MAX_PREVIEW_CEILING = 98
# Zero is a user-facing AUTO request, NEVER a zero-flow UART write.
PERCENTAGES = tuple(range(1, MAX_PREVIEW_CEILING + 1))
PRESETS = ("AUTO", "Laag", "Midden", "Hoog", "Boost")
PROFILE_KEYS = {"Laag": "manual_low", "Midden": "manual_middle", "Hoog": "manual_high"}
PROFILE_FIELDS = {
    1: ("AutoMin", "auto_min", "%"), 2: ("AutoMax", "auto_max", "%"),
    7: ("Manual 1", "manual_low", "%"), 8: ("Manual 2", "manual_middle", "%"),
    9: ("Manual 3", "manual_high", "%"), 10: ("Manual Timeout", "manual_timeout", "min"),
}
PROFILE_REFRESH_INTERVAL = 900
PROFILE_MAX_AGE = 1200
PROFILE_RETRY_INTERVAL = 30

def parse_manual_profiles(raw):
    """Read only indices/labels observed on firmware 14033.5.4.0.
    Native MAN/CNT state activation has NOT been verified on USB.
    Never use a configuration write to select an operational state.
    """
    values = {}
    for line in raw.splitlines():
        idx = re.match(r"\s*(\d+)\.", line)
        if not idx or int(idx[1]) not in PROFILE_FIELDS:
            continue
        label, key, unit = PROFILE_FIELDS[int(idx[1])]
        match = re.fullmatch(r"\s*\d+\.\s*" + re.escape(label) +
                             r"\s*:\s*(\d+)\s*" + re.escape(unit) +
                             r"\s*(?:\[[0-9: -]+\])?\s*", line, re.I)
        if not match or key in values:
            raise ValueError("Unexpected or duplicate manual profile field")
        values[key] = int(match[1])
    if set(values) != {v[1] for v in PROFILE_FIELDS.values()}:
        raise ValueError("Incomplete manual profile")
    if not (0 <= values["auto_min"] <= values["auto_max"] <= 100 and
            0 <= values["manual_low"] <= values["manual_middle"] <= values["manual_high"] <= 100 and
            1 <= values["manual_timeout"] <= 9995):
        raise ValueError("Invalid manual profile values")
    return values

def bounded_boost_limit(fan, ceiling=PREVIEW_CEILING):
    if type(ceiling) is not int or ceiling not in (PREVIEW_CEILING, HIGH_PREVIEW_CEILING, MAX_PREVIEW_CEILING):
        raise ValueError("Invalid local preview ceiling")
    cap = min(ceiling, fan["MAX HIGH LEVEL"], fan["MAX FAN OUT"])
    choices = [p for p in PERCENTAGES if p <= cap]
    if cap < 25 or not choices:
        raise ValueError("Configured limit too low for boost slider")
    return choices[-1]

DURATIONS = (15, 30, 45, 60)
# DUCO acknowledges a command before its ventilation target necessarily settles.
# Read at most six times, with a monotonic 8 s verification window; an already
# running serial query can take up to its own 8 s timeout. Never resend a boost.
START_PREFLIGHT_ATTEMPTS = 2
START_PREFLIGHT_WINDOW = 35.0
CONFIRM_ATTEMPTS = 6
CONFIRM_WINDOW = 8.0
CONFIRM_DELAY = 0.8
COMMANDS = {"percent", "duration", "start", "auto", "preset", "low", "middle", "high", "preset_defaults"}
PROFILE_SETTING_KEYS = {"low": "manual_low", "middle": "manual_middle", "high": "manual_high"}
PROFILE_SETTINGS_PATH = Path("/var/lib/duco-gateway/preset-settings.json")

class PresetSettings:
    """Persist only optional user percentages. Never store or replay a command."""
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else None
        self.values = {}
        self.valid = True
        if self.path is not None and self.path.exists():
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
                if (not isinstance(payload, dict) or set(payload) != {"version", "values"}
                    or type(payload["version"]) is not int or payload["version"] != 1
                    or not isinstance(payload["values"], dict)
                    or any(k not in PROFILE_SETTING_KEYS or type(v) is not int or not 0 <= v <= MAX_PREVIEW_CEILING
                           for k,v in payload["values"].items())):
                    raise ValueError("Invalid preset file")
                self.values = payload["values"]
            except (OSError, ValueError, UnicodeError):
                self.valid = False
                LOG.warning("Local preset settings cannot be read; presets blocked")

    def save(self, values):
        if not self.valid:
            raise ValueError("Invalid preset file; inspect locally")
        if any(k not in PROFILE_SETTING_KEYS or type(v) is not int or not 0 <= v <= MAX_PREVIEW_CEILING
               for k,v in values.items()):
            raise ValueError("Invalid preset setting")
        if self.path is not None:
            fd,temp = tempfile.mkstemp(prefix=".preset-",dir=self.path.parent)
            try:
                with os.fdopen(fd,"w",encoding="utf-8") as f:
                    json.dump({"version":1,"values":values},f)
                    f.write("\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temp,self.path)
                fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError:
                self.valid = False
                raise
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
        self.values = dict(values)


class Marker:
    """Durably record ownership before a write; remove only on verified release."""
    def __init__(self, path=MARKER_PATH):
        self.path = Path(path)

    def exists(self):
        return self.path.exists()

    def fsync_dir(self):
        fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def create(self, percent, identity):
        # The service is the single UART owner. Exclusive create prevents replacing
        # an unfinished recovery; an incomplete marker fails closed.
        if (type(percent) is not int or percent not in PERCENTAGES or
                not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity)):
            raise ValueError("Invalid ownership identity")
        with self.path.open("x", encoding="ascii") as f:
            json.dump({"version": 2, "percent": percent, "identity": identity}, f)
            f.flush()
            os.fsync(f.fileno())
        self.fsync_dir()

    def record(self):
        with self.path.open(encoding="ascii") as f:
            obj = json.load(f)
        if (type(obj.get("version")) is not int or obj["version"] != 2 or
                type(obj.get("percent")) is not int or obj["percent"] not in PERCENTAGES or
                not isinstance(obj.get("identity"), str) or not re.fullmatch(r"[a-f0-9]{64}", obj["identity"])):
            raise ValueError("Invalid recovery marker; inspect locally")
        return obj

    def read(self):
        return self.record()["percent"]

    def clear(self):
        self.path.unlink()
        self.fsync_dir()


class Controller:
    """Serial owner only. No MQTT calls here; deadlines use the monotonic clock."""
    def __init__(self, link, marker, enabled=False, clock=time.monotonic, settings=None):
        self.link = link
        self.marker = marker
        self.enabled = enabled
        self.clock = clock
        self.percent = 40
        self.maximum = None
        self.minutes = 15
        self.deadline = None
        self.epoch = None
        self.status = "disabled" if not enabled else "checking"
        self.verified = False
        self.last_recovery = float("-inf")
        self.last_data = None
        self.active_preset = None
        self.last_result = "Geen opdracht"
        self.profiles = None
        self.profiles_at = float("-inf")
        self.profiles_port = None
        self.profiles_identity = None
        self.profiles_captured_at = None
        self.profiles_failed = False
        self.profiles_retry_at = 0
        self.settings = settings if settings is not None else PresetSettings()

    def cache_profiles(self, values):
        self.profiles = dict(values)
        self.profiles_at = self.clock()
        self.profiles_port = self.link.ser
        self.profiles_identity = self.link.identity
        self.profiles_captured_at = datetime.now(timezone.utc).isoformat()
        self.profiles_failed = False
        self.profiles_retry_at = 0

    def forget_profiles(self):
        self.profiles = None
        self.profiles_port = None
        self.profiles_identity = None
        self.profiles_captured_at = None
        self.profiles_at = float("-inf")

    def profiles_known(self):
        # A previous verified read is display-only, and never belongs to a
        # different board once its identity is known.
        return (self.profiles is not None and
                (self.link.identity is None or self.link.identity == self.profiles_identity))

    def profiles_fresh(self):
        return (self.profiles_known() and not self.profiles_failed and
                self.link.ser is not None and self.link.ser is self.profiles_port and
                self.link.identity is not None and
                self.clock() - self.profiles_at < PROFILE_MAX_AGE)

    def profile_refresh_due(self):
        # A reopened UART is due immediately, not at the old 15-min deadline.
        # Failed reads back off independently of that connection's lifetime.
        return (self.link.ser is not None and self.clock() >= self.profiles_retry_at
                and (not self.profiles_fresh() or
                     self.clock() - self.profiles_at >= PROFILE_REFRESH_INTERVAL))

    def refresh_profiles(self, cancelled=lambda: False):
        """Read-only idle diagnostics, independent of optional service inventory.

        Never authorizes writes; a named start still performs its full fresh
        preflight and matching profile reads.
        """
        def deferred():
            return STOP.is_set() or cancelled()

        if self.owned or deferred() or not self.profile_refresh_due():
            return False
        try:
            if not self.link.compatible():
                self.forget_profiles()
                raise ValueError("Unsupported profile board")
            if deferred():
                return False
            core = parse_diagnostic("CoreGetError", read_command(self.link.open(), "CoreGetError"))
            if core.get("core_status") != "no_error":
                raise ValueError("Profile core status not healthy")
            if deferred():
                return False
            values = self.link.read_manual_profiles(cancelled=deferred)
            if deferred():
                return False
            self.cache_profiles(values)
            LOG.info("Read-only manual profile inventory verified (two matching reads)")
            return True
        except (OSError, ValueError, KeyError) as err:
            if isinstance(err, InterruptedError) and deferred():
                return False
            self.profiles_failed = True
            self.profiles_retry_at = self.clock() + PROFILE_RETRY_INTERVAL
            self.link.close()
            self.verified = False
            LOG.warning("Manual profile inventory incomplete: %s%s; retry in %ds",
                        type(err).__name__, safe_read_detail(err), PROFILE_RETRY_INTERVAL)
            return False

    def profile_state(self):
        if self.profiles_known():
            return dict(self.profiles)
        return {key: None for _, key, _ in PROFILE_FIELDS.values()}

    def profile_metadata(self):
        if not self.profiles_known():
            return {"profile_status": "Onbekend", "profile_captured_at": None}
        return {"profile_status": "Actueel" if self.profiles_fresh() else "Verouderd",
                "profile_captured_at": self.profiles_captured_at}

    def configured_profiles(self):
        actual = self.profile_state()
        result = {}
        for key, source in PROFILE_SETTING_KEYS.items():
            value = self.settings.values.get(key, actual.get(source)) if self.settings.valid else None
            # A saved override above a newly reduced cap will be refused;
            # show unknown rather than implying the clipped setting was saved.
            if (value is not None and self.maximum is not None and
                    (key not in self.settings.values or value <= self.maximum)):
                result["preset_" + key] = min(value, self.maximum)
            else:
                result["preset_" + key] = None
        return result

    @property
    def owned(self):
        return self.marker.exists()

    def refresh_limit(self):
        maximum = self.link.read_boost_limit()
        if maximum not in PERCENTAGES:
            raise ValueError("Unsupported boost limit")
        self.maximum = maximum

    def inspect(self):
        self.verified = False
        self.maximum = None
        if not (self.enabled or self.owned):
            return
        if not self.link.compatible():
            self.forget_profiles()
            self.status = "unsupported_hardware"
            return
        if self.enabled and not self.owned:
            self.refresh_limit()
            self.percent = min(self.percent, self.maximum)
        self.verified = True
        self.status = "checking" if self.enabled else "disabled"

    @staticmethod
    def feedback(box):
        # Do not log raw serial responses: only validated control fields.
        mode = box["stat"].upper()
        if not re.fullmatch(r"[A-Z0-9]{1,12}", mode):
            mode = "UNKNOWN"
        return (int(box["ovrl"]), int(box["trgt"]), mode, int(box["cntdwn"]))

    def confirm_start(self, expected, still_online):
        end = self.clock() + CONFIRM_WINDOW
        for attempt in range(CONFIRM_ATTEMPTS):
            if STOP.is_set() or not still_online():
                raise RuntimeError("Start interrupted before confirmation")
            box = self.link.box()
            raw, target, mode, countdown = self.feedback(box)
            LOG.info("Boost feedback %d/%d: requested=%d override=%d target=%d mode=%s countdown=%d",
                     attempt + 1, CONFIRM_ATTEMPTS, expected, raw, target, mode, countdown)
            if STOP.is_set() or not still_online():
                raise RuntimeError("Start interrupted during confirmation")
            if mode != "AUTO" or countdown != 0 or raw not in (255, expected):
                raise RuntimeError("External control changed during confirmation")
            if raw == expected and target == expected:
                return box
            if target > expected:
                raise RuntimeError("Higher ventilation demand during confirmation")
            if self.clock() >= end or attempt == CONFIRM_ATTEMPTS - 1:
                break
            STOP.wait(min(CONFIRM_DELAY, max(0, end - self.clock())))
        raise RuntimeError("Requested override not confirmed in verification window")

    def confirm_release(self, expected, cleanup=False):
        end = self.clock() + CONFIRM_WINDOW
        consecutive = 0
        for attempt in range(CONFIRM_ATTEMPTS):
            box = self.link.box(cleanup=cleanup)
            raw, target, mode, countdown = self.feedback(box)
            LOG.info("AUTO feedback %d/%d: override=%d target=%d mode=%s countdown=%d",
                     attempt + 1, CONFIRM_ATTEMPTS, raw, target, mode, countdown)
            if raw == 255:
                consecutive += 1
                if consecutive >= 2:
                    return box
            elif raw != expected:
                raise RuntimeError("Different override observed during recovery")
            else:
                consecutive = 0
            if self.clock() >= end or attempt == CONFIRM_ATTEMPTS - 1:
                break
            delay = min(CONFIRM_DELAY, max(0, end - self.clock()))
            # Cleanup must not skip the settle time when the STOP flag is set.
            if cleanup:
                time.sleep(delay)
            else:
                if STOP.wait(delay):
                    raise InterruptedError("Recovery interrupted; marker retained")
        raise RuntimeError("Override release not confirmed twice")

    def restore(self, reason, cleanup=False):
        self.deadline = None
        self.epoch = None
        self.last_recovery = self.clock()
        self.active_preset = None
        if not self.owned:
            return True
        self.status = "recovering"
        try:
            record = self.marker.record()
            expected = record["percent"]
            # Recheck hardware before any recovery write, including after USB
            # reconnection or service restart. Cleanup explicitly allows only AUTO.
            self.verified = self.link.compatible(cleanup=cleanup)
            if not self.verified or self.link.identity != record["identity"]:
                raise RuntimeError("Unverified or different physical board")
            box = self.link.box(cleanup=cleanup)
            current, target, mode, countdown = self.feedback(box)
            if current not in (expected, 255):
                self.marker.clear()
                self.status = "external_override"
                self.last_result = "Externe override: niet gewijzigd"
                LOG.warning("External override observed; not changed")
                return True
            # If a just-issued boost has not yet appeared, cancel it explicitly
            # while the box is still in unoverridden AUTO. Never clear a foreign
            # override or a standalone manual operating state.
            if current == expected or (current == 255 and mode == "AUTO" and countdown == 0):
                try:
                    self.link.set_override(255, cleanup=cleanup)
                except (OSError, ValueError) as err:
                    if cleanup:
                        # Keep the durable marker for startup recovery rather
                        # than extending systemd's bounded shutdown window.
                        raise
                    # No blind resend. A lost acknowledgement may still have
                    # released the override: reconnect, verify identity and
                    # prove release with the usual two fresh readbacks.
                    LOG.warning("AUTO acknowledgement uncertain (%s); checking readback", type(err).__name__)
                    self.link.close()
                    if not self.link.compatible(cleanup=cleanup) or self.link.identity != record["identity"]:
                        raise RuntimeError("Unverified board after uncertain release")
            box = self.confirm_release(expected, cleanup=cleanup)
            self.marker.clear()
            # Reflect the confirmed Network field immediately; the next full
            # measurement independently updates the other telemetry.
            self.last_data = {"override_raw": 255}
            if self.enabled and self.maximum is None:
                self.verified = False
            self.status = ("idle" if self.enabled else "disabled") if box["stat"].upper() == "AUTO" else "external_mode"
            self.last_result = {
                "boost timer ended": "Looptijd verstreken; override vrijgegeven",
                "MQTT connection lost": "MQTT weggevallen; override vrijgegeven",
                "external change or higher humidity demand": "Externe wijziging of vochtvraag; override vrijgegeven",
                "AUTO requested": "AUTO hersteld",
                "preset switch": "Vorige stand vrijgegeven",
                "failed start": "Start niet bevestigd; override vrijgegeven",
            }.get(reason, "Eigen override vrijgegeven")
            LOG.info("Owned override released (%s), box mode %s", reason, box["stat"])
            return True
        except Exception as err:
            self.link.close()
            self.verified = False
            self.status = "recovery_pending"
            self.last_result = "Herstel niet bevestigd; controle nodig"
            LOG.error("AUTO recovery pending (%s): %s", reason, type(err).__name__)
            return False

    def observe(self, data):
        self.last_data = data
        if self.deadline is None:
            if not self.owned and self.verified and self.enabled and self.maximum is not None:
                if data["override_raw"] != 255:
                    self.status = "external_override"
                elif data["mode"] != "AUTO" or data["countdown"] != 0:
                    self.status = "external_mode"
                else:
                    if self.status != "idle":
                        LOG.info("Control ready: supported board in AUTO, no override")
                    self.status = "idle"
            return
        if (data["override_raw"] != self.percent or data["mode"] != "AUTO" or
                data["countdown"] != 0 or data["humidity_request"] > self.percent or
                data["target_percent"] > self.percent):
            self.restore("external change or higher humidity demand")

    def check_deadline(self, online, epoch):
        if not self.owned:
            return
        if self.deadline is None:
            if self.clock() - self.last_recovery >= 10:
                self.restore("startup or retry")
        elif not online or epoch != self.epoch:
            self.restore("MQTT connection lost")
        elif self.clock() >= self.deadline:
            self.restore("boost timer ended")

    def command(self, name, payload, epoch, still_online):
        # AUTO is special: it can recover our own override before normal checks.
        if (name, payload) in (("auto", "AUTO"), ("preset", "AUTO")):
            if self.owned:
                self.restore("AUTO requested")
            else:
                self.last_result = "Geen eigen override; externe bediening ongemoeid"
            return
        if not self.enabled or not self.verified:
            self.last_result = "Geweigerd: regeling niet vrijgegeven"
            return
        if not still_online() or STOP.is_set():
            self.last_result = "Geweigerd: MQTT of service niet gereed"
            return
        # A genuinely different preset may release only our currently owned
        # boost before a wholly new preflight. No extension/retrigger of the
        # same preset or reuse of an unconfirmed release.
        preset = payload if name == "preset" and payload in PRESETS[1:] else None
        if self.owned:
            if (preset and self.status == "boost" and self.deadline is not None and
                    preset != self.active_preset):
                if not self.restore("preset switch") or self.owned or self.status != "idle":
                    return
            else:
                self.last_result = "Geweigerd: bestaande boost actief; eerst AUTO of andere stand"
                return
        if self.status != "idle":
            self.last_result = "Geweigerd: externe of onzekere ventilatiestand"
            return
        if name in PROFILE_SETTING_KEYS:
            if re.fullmatch(r"(?:[0-9]|[0-9]{2})(?:\.0+)?", payload):
                value = int(payload.split(".")[0])
                if self.maximum is not None and 0 <= value <= self.maximum:
                    try:
                        self.settings.save({**self.settings.values, name: value})
                        self.last_result = "Lokale stand ingesteld; nog niet gestart"
                    except (OSError,ValueError):
                        self.last_result = "Lokale stand niet opgeslagen; controle nodig"
                    return
            self.last_result = "Geweigerd: stand buiten vrijgegeven bereik"
            return
        if name == "preset_defaults" and payload == "DEFAULTS":
            try:
                self.settings.save({})
                self.last_result = "Lokale standinstellingen hersteld naar firmwarewaarden"
            except (OSError,ValueError):
                self.last_result = "Lokale standinstellingen niet hersteld"
            return
        if name == "percent" and re.fullmatch(r"(?:[0-9]|[0-9]{2})(?:\.0+)?", payload):
            value = int(payload.split(".")[0])
            if (value == 0 or value in PERCENTAGES) and self.maximum is not None and value <= self.maximum:
                self.percent = value
                self.last_result = "Percentage ingesteld; nog niet gestart"
            else:
                self.last_result = "Geweigerd: percentage buiten vrijgegeven bereik"
            return
        if name == "duration":
            if payload in {str(x) for x in DURATIONS}:
                self.minutes = int(payload)
                self.last_result = "Looptijd ingesteld; nog niet gestart"
            else:
                self.last_result = "Geweigerd: ongeldige looptijd"
            return
        if (name == "start" and payload == "START") or preset:
            preset = preset or "Boost"
            if preset == "Boost" and self.percent == 0:
                self.last_result = "0% betekent AUTO; geen nulventilatie"
                return
            if preset in PROFILE_KEYS and not self.settings.valid:
                self.last_result = "Geweigerd: lokale standinstellingen niet leesbaar"
                return
            self.last_result = "Start niet bevestigd: voorcontrole niet afgerond"
            # A single bounded retry of the read-only preflight, not of a
            # start command. Recheck every condition on the reopened UART.
            started = self.clock()
            def permitted():
                return (not STOP.is_set() and still_online() and
                        self.clock() - started < START_PREFLIGHT_WINDOW)
            stage = "baseline measurement"
            data = None
            for attempt in range(1, START_PREFLIGHT_ATTEMPTS + 1):
                try:
                    if not permitted():
                        LOG.info("Boost cancelled before write")
                        return
                    stage = "baseline measurement"
                    data = self.link.measure()
                    self.last_data = data
                    if (data["mode"] != "AUTO" or data["countdown"] != 0 or
                            data["override_raw"] != 255 or not permitted()):
                        self.last_result = "Geweigerd: AUTO of verbinding niet bevestigd"
                        LOG.warning("Boost refused: baseline, demand or session changed")
                        return
                    stage = "board identity (SwVersion/BoardInfo)"
                    if not self.link.compatible():
                        self.forget_profiles()
                        self.verified = False
                        self.status = "unsupported_hardware"
                        self.last_result = "Geweigerd: onbekende print of firmware"
                        return
                    if not permitted():
                        return
                    stage = "CoreGetError"
                    core = parse_diagnostic("CoreGetError", read_command(self.link.open(), "CoreGetError"))
                    if core.get("core_status") != "no_error":
                        self.last_result = "Geweigerd: Core-status niet gezond bevestigd"
                        LOG.warning("Boost refused: core status not healthy")
                        return
                    if not permitted():
                        return
                    stage = "FanParaGet (two fresh reads)"
                    previous = self.percent
                    self.maximum = None
                    self.refresh_limit()
                    if not permitted():
                        return
                    if preset in PROFILE_KEYS:
                        stage = "NodeConfigGet 1 (two fresh reads)"
                        profiles = self.link.read_manual_profiles()
                        self.cache_profiles(profiles)
                        key = next(k for k,v in PROFILE_SETTING_KEYS.items() if v == PROFILE_KEYS[preset])
                        # Default to actual firmware percentages. User settings
                        # are local preferences; never write NodeConfigSet.
                        if key in self.settings.values:
                            requested = self.settings.values[key]
                        else:
                            requested = min(profiles[PROFILE_KEYS[preset]], self.maximum)
                    else:
                        requested = previous
                    if requested > self.maximum:
                        if preset == "Boost":
                            self.percent = self.maximum
                        self.last_result = "Geweigerd: actueel maximum lager dan instelling"
                        LOG.warning("Boost refused: requested level above current box limit")
                        return
                    if requested == 0:
                        self.last_result = "0% betekent AUTO; geen nulventilatie"
                        return
                    if requested not in PERCENTAGES or max(data["target_percent"], data["humidity_request"]) >= requested:
                        self.last_result = "Geweigerd: stand verhoogt actuele vraag niet; AUTO behouden"
                        LOG.warning("Boost refused: baseline, demand or session changed")
                        return
                    if not permitted():
                        return
                    stage = "final Network"
                    box = self.link.box()
                    if (int(box["ovrl"]) != 255 or box["stat"].upper() != "AUTO" or
                            int(box["cntdwn"]) != 0 or int(box["trgt"]) >= requested or
                            not permitted()):
                        self.last_result = "Geweigerd: actuele vraag, stand of verbinding gewijzigd"
                        LOG.warning("Boost refused: final state or session changed")
                        return
                    break
                except (OSError, ValueError, KeyError) as err:
                    # No owned marker and no write exist yet. Retrying this
                    # read-only sequence cannot activate or duplicate a boost.
                    self.last_result = "Voorcontrole mislukt: automatische stand niet gewijzigd"
                    LOG.warning("Boost preflight %d/%d failed at %s: %s%s", attempt,
                                START_PREFLIGHT_ATTEMPTS, stage, type(err).__name__, safe_read_detail(err))
                    self.link.close()
                    self.verified = False
                    self.maximum = None
                    self.status = "checking"
                    if attempt == START_PREFLIGHT_ATTEMPTS or not permitted():
                        return
                    self.link.retries += 1
                    if STOP.wait(1) or not permitted():
                        self.verified = False
                        self.maximum = None
                        self.status = "checking"
                        return
                except Exception as err:
                    self.last_result = "Voorcontrole afgebroken; geen startopdracht verzonden"
                    LOG.warning("Boost preflight aborted at %s: %s", stage, type(err).__name__)
                    self.link.close()
                    self.verified = False
                    self.maximum = None
                    self.status = "checking"
                    return
            if not permitted() or self.owned or data is None:
                return
            self.verified = True
            self.status = "idle"
            self.percent = requested
            LOG.info("Boost preflight verified: requested=%d%% maximum=%d%%; sending one start", self.percent, self.maximum)
            try:
                stage = "ownership marker"
                self.marker.create(self.percent, self.link.identity)
                self.deadline = self.clock() + self.minutes * 60
                self.epoch = epoch
                stage = "override write"
                self.link.set_override(self.percent)
                stage = "override feedback"
                box = self.confirm_start(self.percent, still_online)
                self.last_data = dict(data, override_raw=int(box["ovrl"]))
                self.status = "boost"
                self.active_preset = preset
                self.last_result = f"Bevestigd: {preset} {self.percent}% / {self.minutes} min"
                LOG.info("Verified boost %d%%, %d min", self.percent, self.minutes)
                if not still_online():
                    self.restore("MQTT changed during start")
            except Exception as err:
                LOG.warning("Boost not confirmed at %s: %s; requested=%d", stage, type(err).__name__, self.percent)
                # Never repeat a ventilation write on lost acknowledgement.
                self.restore("failed start")
                if not self.owned:
                    self.status = "checking" if self.enabled else "disabled"
                    self.verified = False
                    self.maximum = None
                self.link.close()
            return
        self.last_result = "Geweigerd: onbekende opdracht"

    def state(self):
        remaining = max(0, math.ceil(self.deadline - self.clock())) if self.deadline is not None else 0
        return {"boost_percent": self.percent, "boost_minutes": str(self.minutes),
                "boost_seconds": remaining, "control_status": self.status,
                "boost_maximum": self.maximum, "last_result": self.last_result,
                "preset": self.active_preset if self.status == "boost" and self.owned else
                          ("AUTO" if self.status == "idle" and not self.owned else None),
                **self.profile_state(), **self.profile_metadata(), **self.configured_profiles(),
                "override_raw": self.last_data["override_raw"] if self.last_data else None}


class Inbox:
    """Bounded, session-scoped, non-retained commands. AUTO supersedes pending starts."""
    def __init__(self):
        self.lock = threading.Lock()
        self.items = deque()
        self.epoch = 0
        self.online = False

    def connection(self, online):
        with self.lock:
            self.epoch += 1
            self.online = online
            self.items.clear()

    def session(self):
        with self.lock:
            return self.online, self.epoch

    def receive(self, topic, payload, retained):
        if retained or len(payload) > 16:
            return
        if topic.startswith(CONTROL_BASE + "/set/"):
            name = topic.removeprefix(CONTROL_BASE + "/set/")
            if name not in COMMANDS:
                return
        elif topic.startswith(SERVICE_BASE + "/proposal/set/"):
            name = "service_" + topic.removeprefix(SERVICE_BASE + "/proposal/set/")
            if name not in SERVICE_ACTIONS:
                return
        else:
            return
        try:
            value = payload.decode("ascii")
        except UnicodeError:
            return
        # AUTO via either the button or selector supersedes queued starts.
        if name == "preset" and value == "AUTO":
            name = "auto"
        with self.lock:
            if not self.online:
                return
            item = (name, value, self.epoch, time.monotonic())
            if name == "auto" and value == "AUTO":
                self.items.clear()
                self.items.append(item)
            elif len(self.items) < 8:
                self.items.append(item)

    def cancel_pending(self, epoch):
        with self.lock:
            return any(name == "auto" and val == "AUTO" and gen == epoch
                       for name, val, gen, _ in self.items)

    def pop(self):
        with self.lock:
            return self.items.popleft() if self.items else None


def control_payloads(maximum=60):
    if maximum not in PERCENTAGES:
        raise ValueError("Invalid discovery maximum")
    device = {"identifiers": ["duco_gateway_v1"], "name": "DucoBox Silent",
              "manufacturer": "DUCO", "model": "USB serial MQTT gateway", "sw_version": VERSION}
    common = {"device": device, "availability_mode": "all",
              "availability": [{"topic": BASE + "/availability"},
                               {"topic": CONTROL_BASE + "/availability"}]}
    state = {"state_topic": CONTROL_BASE + "/state"}
    def entity(domain, key, name, **extra):
        return f"homeassistant/{domain}/duco_gateway/{key}/config", {
            **common, "name": name, "unique_id": "duco_gateway_" + key, **extra}
    yield entity("number", "boost_percent", "Boost ventilatiepercentage", **state,
                 value_template="{{ value_json.boost_percent }}", min=0, max=maximum, step=1,
                 unit_of_measurement="%", command_topic=CONTROL_BASE + "/set/percent",
                 optimistic=False, retain=False, qos=0, mode="slider")
    yield entity("select", "boost_minutes", "Boost duur", **state,
                 value_template="{{ value_json.boost_minutes }}", options=[str(x) for x in DURATIONS],
                 command_topic=CONTROL_BASE + "/set/duration", optimistic=False, retain=False, qos=0)
    yield entity("select", "preset", "Ventilatiestand (override)", **state,
                 value_template="{{ value_json.preset }}", options=list(PRESETS),
                 command_topic=CONTROL_BASE + "/set/preset", optimistic=False, retain=False, qos=0)
    for key,label in (("low","Laag"),("middle","Midden"),("high","Hoog")):
        yield entity("number", "preset_" + key, "Stand " + label + " (lokaal)", **state,
                     value_template="{{ value_json.preset_" + key + " }}",
                     min=0, max=maximum, step=1, mode="slider", unit_of_measurement="%",
                     command_topic=CONTROL_BASE + "/set/" + key, optimistic=False, retain=False, qos=0)
    yield entity("button", "preset_defaults", "Herstel lokale standaardstanden",
                 command_topic=CONTROL_BASE + "/set/preset_defaults", payload_press="DEFAULTS", retain=False, qos=0)
    yield entity("button", "boost_start", "Start ventilatieboost",
                 command_topic=CONTROL_BASE + "/set/start", payload_press="START", retain=False, qos=0)
    yield entity("button", "boost_auto", "Herstel AUTO",
                 command_topic=CONTROL_BASE + "/set/auto", payload_press="AUTO", retain=False, qos=0)


SERVICE_CHILD = {"identifiers": ["duco_gateway_v1_service"], "name": "DucoBox Silent SERVICE"}

def control_sensors():
    device = {"identifiers": ["duco_gateway_v1"], "name": "DucoBox Silent",
              "manufacturer": "DUCO", "model": "USB serial MQTT gateway", "sw_version": VERSION}
    for key, name, unit in (("control_status", "Regelstatus", None),
                            ("boost_seconds", "Boost resterend", "s"),
                            ("override_raw", "Override ruwe waarde", None),
                            ("boost_maximum", "Boost bovengrens", "%"),
                            ("last_result", "Laatste regelopdracht", None),
                            ("manual_low", "Firmware laagstand", "%"),
                            ("manual_middle", "Firmware middenstand", "%"),
                            ("manual_high", "Firmware hoogstand", "%"),
                            ("manual_timeout", "Firmware handmatige looptijd", "min"),
                            ("auto_min", "Firmware AUTO minimum", "%"),
                            ("auto_max", "Firmware AUTO maximum", "%"),
                            ("profile_status", "Firmware standen uitleesstatus", None),
                            ("profile_captured_at", "Firmware standen laatst bevestigd", None)):
        p = {"device": device, "unique_id": "duco_gateway_" + key, "name": name,
             "state_topic": CONTROL_BASE + "/state", "availability_topic": BASE + "/availability",
             "value_template": "{{ value_json." + key + " }}", "expire_after": 120}
        if unit:
            p["unit_of_measurement"] = unit
            if unit == "s":
                p["device_class"] = "duration"
        if key == "profile_captured_at":
            p["device_class"] = "timestamp"
        if key in {v[1] for v in PROFILE_FIELDS.values()} | {"profile_captured_at", "profile_status"}:
            p.update(device=service_device(), entity_category="diagnostic")
        yield f"homeassistant/sensor/duco_gateway/{key}/config", p



# Read-only commissioning inventory for the verified Silent firmware. These
# are the exact labels and indices observed on that board, not writable ranges.
SERVICE_LABELS = {
    "FanParaGet": (
        "AUTO CALIB", "MAX HIGH LEVEL", "MIN FAN SPEED", "MAX FAN OUT",
        "CALIB ON MAN2", "GROUND BOUND", "HEAD COUNT", "FAN CURVE"),
    "SensorCtrlParaGet": (
        "HUM SETPOINT", "HUM HYSTERESIS", "HUM DELTA ACTIVE", "HUM DELTA HIGH",
        *(f"HUM DELTA TIME {i}" for i in range(5)),
        *(f"HUM DELTA HUM {i}" for i in range(5)),
        "CO2 SETPOINT", "CO2 CTRL GRATING", "CO2 TEMP COMPENS", "CO2 MAXOUT TEMP0",
        "CO2 MAXOUT TEMP1", "CO2 MAXOUT COMP", "CO2 SETPNT TEMP0",
        "CO2 SETPNT TEMP1", "CO2 SETPNT TEMP2", "CO2 SETPNT TEMP3",
        "CO2 SETPNT COMP", "CO2 TOILET MODE", "CO2 TLT 30S HYST",
        "CO2 TLT 60S HYST", "CO2 TLT LONGDTCT", "CO2 TLT FADELONG",
        "CO2 TLT FADESHRT", "CO2 HYSTERESIS"),
    "VentCtrlParaGet": (
        "BALANCE THRESH.", "CTRL TEMP DEP.", "CTRL TEMP LOW", "CTRL TEMP HIGH",
        "MAX MOVING MOTORS"),
}
SERVICE_PATH = Path("/var/lib/duco-gateway/service-inventory")
SERVICE_INTERVAL = 900
SERVICE_MAX_AGE = 1200
SERVICE_RETRY_DELAYS = (30, 60, 120)
SERVICE_BASE = BASE + "/service"

def parse_service_parameters(command, raw):
    labels = SERVICE_LABELS[command]
    values = {}
    for line in raw.splitlines():
        # Only known indexed lines can reach the backup. Never retain raw replies.
        match = re.fullmatch(r"\s*(\d+)\.\s*([A-Z0-9 .]+?)\s*:\s*(.*?)\s*", line)
        if not match:
            continue
        index = int(match[1])
        if index >= len(labels) or index in values or match[2].strip() != labels[index]:
            raise ValueError("Unexpected parameter index or label")
        value = re.fullmatch(r"(-?\d+)(?:\s+\[[^\]\r\n]+\](?:\s+\([^)]*\))?|\s+\((?:TRUE|FALSE)\))?", match[3])
        enum = re.fullmatch(r"(?:ON|OFF|TRUE|FALSE)\s*\(([01])\)", match[3])
        if not (value or enum):
            raise ValueError("Unexpected parameter format")
        v = int((value or enum)[1])
        if not -32768 <= v <= 65535:
            raise ValueError("Parameter out of observed integer format")
        values[index] = v
    if set(values) != set(range(len(labels))):
        raise ValueError("Incomplete parameter group")
    result = {label: values[i] for i, label in enumerate(labels)}
    if command == "FanParaGet" and not (
        0 <= values[1] <= 100 and 0 <= values[3] <= 100 and 0 <= values[2] <= 10000
        and all(values[i] in (0, 1) for i in (0, 4, 5, 7))
    ):
        raise ValueError("Invalid fan limits")
    if command == "SensorCtrlParaGet" and not (0 <= values[0] <= 10000 and 0 <= values[1] <= 10000):
        raise ValueError("Invalid humidity parameters")
    return result

def save_service_snapshot(groups, directory=SERVICE_PATH):
    # Archive changes without overwriting the first baseline. On restart a
    # fresh inventory with identical values reuses the most recent archive.
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = {"schema": 1, "firmware": "14033.5.4.0", "board": "DUCO BMB-BASIC 2V3",
                "groups": groups}
    files = sorted(directory.glob("inventory-*.json"))
    if files:
        last = json.loads(files[-1].read_text(encoding="utf-8"))
        if all(last.get(k) == v for k, v in identity.items()):
            return last["captured_at"]
    timestamp = datetime.now(timezone.utc)
    payload = dict(identity, captured_at=timestamp.isoformat())
    dest = directory / ("inventory-" + timestamp.strftime("%Y%m%dT%H%M%S%fZ") + ".json")
    fd, temp = tempfile.mkstemp(prefix=".inventory-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.link(temp, dest)   # exclusive; never overwrite another archive
        dirfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        os.unlink(temp)
    return payload["captured_at"]

SERVICE_FIELDS = (
    ("max_high_level", "Service maximumstand", "%"),
    ("max_fan_output", "Service maximale ventilatoruitgang", "%"),
    ("min_fan_speed_setting", "Service minimumtoerental instelling", "rpm"),
    ("auto_calibration", "Service automatische kalibratie", None),
    ("humidity_setpoint", "Service vochtsetpoint", "%"),
    ("humidity_hysteresis", "Service vochthysterese", "%"),
    ("humidity_delta_active", "Service vochtstijgingsdetectie", None),
    ("co2_setpoint", "Service CO2 setpoint", "ppm"),
    ("co2_hysteresis", "Service CO2 hysterese", "ppm"),
    ("parameter_count", "Service parameters gelezen", None),
    ("captured_at", "Service uitlezing UTC", None),
    ("backup_at", "Service back-up UTC", None),
    ("inventory_status", "Service uitleesstatus", None),
    ("inventory_age", "Service ouderdom uitlezing", "s"),
)
SERVICE_SETPOINTS = {
    # Conservative commissioning policy, NOT claimed manufacturer ranges.
    # field: (firmware index, label, display min, max, step, raw factor, max change)
    "humidity": (0, "HUM SETPOINT", 50, 80, 1, 100, 10),
    "co2": (14, "CO2 SETPOINT", 600, 1000, 50, 1, 200),
}
SERVICE_ACTIONS = {"service_humidity", "service_co2", "service_cancel", "service_save_arm", "service_save_confirm", "service_cycle_confirm"}
SERVICE_PROPOSAL_PATH = Path("/var/lib/duco-gateway/service-proposal.json")
SERVICE_PENDING = Path("/var/lib/duco-gateway/commissioning/pending.json")
SERVICE_PROPOSAL_MAX_AGE = 1800

def inventory_digest(groups):
    return hashlib.sha256(json.dumps(groups, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()

def service_raw_value(key, text):
    if key not in SERVICE_SETPOINTS or not isinstance(text, str) or not re.fullmatch(r"[0-9]{1,4}(?:\.0{1,3})?", text):
        raise ValueError("Invalid service proposal")
    _, _, lo, hi, step, factor, _ = SERVICE_SETPOINTS[key]
    val = int(text.split(".")[0])
    if not lo <= val <= hi or (val-lo) % step:
        raise ValueError("Outside commissioning policy")
    return val * factor

def validate_proposal(proposal, now=None):
    if (not isinstance(proposal, dict) or set(proposal) != {"version", "key", "target", "identity", "baseline", "created_at"}
        or type(proposal["version"]) is not int or proposal["version"] != 1
        or proposal["key"] not in SERVICE_SETPOINTS or type(proposal["target"]) is not int
        or any(not isinstance(proposal[k], str) or not re.fullmatch(r"[a-f0-9]{64}", proposal[k]) for k in ("identity", "baseline"))):
        raise ValueError("Invalid proposal file")
    _, _, _, _, _, factor, _ = SERVICE_SETPOINTS[proposal["key"]]
    if proposal["target"] % factor or service_raw_value(proposal["key"], str(proposal["target"]//factor)) != proposal["target"]:
        raise ValueError("Invalid target")
    try:
        captured = datetime.fromisoformat(proposal["created_at"])
        age = ((now or datetime.now(timezone.utc)) - captured).total_seconds()
    except (ValueError, TypeError):
        raise ValueError("Invalid proposal timestamp") from None
    if not 0 <= age <= SERVICE_PROPOSAL_MAX_AGE:
        raise ValueError("Proposal expired")
    return proposal

def read_service_proposal(path=SERVICE_PROPOSAL_PATH):
    path = Path(path)
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError("Proposal file not private")
    return validate_proposal(json.loads(path.read_text(encoding="utf-8")))

def save_service_proposal(path, payload):
    path = Path(path)
    validate_proposal(payload)
    fd, tmp = tempfile.mkstemp(prefix=".proposal-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(payload, file, sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

class ServiceInventory:
    """One read-only group per eligible measurement; previous values are display-only."""
    def __init__(self, path=SERVICE_PATH, clock=time.monotonic):
        self.path, self.clock = path, clock
        self.groups = {}
        self.snapshot = None
        self.next_read = 0
        self.captured = float("-inf")
        self.captured_identity = None
        self.captured_port = None
        self.baseline = None
        self.stale = False
        self.error = False
        self.collecting_port = None
        self.failures = 0
        self.consecutive_failures = 0

    def abort(self):
        self.groups = {}
        self.collecting_port = None

    def invalidate(self):
        self.abort()
        self.stale = True
        # A new serial connection must read again without the old 15-min wait.
        if not self.error:
            self.next_read = 0

    def background_allowed(self, attempted):
        """Never interleave optional background serial queries with a snapshot."""
        return not attempted and not self.groups

    def reconcile_identity(self, identity):
        if (self.captured_identity is not None and identity is not None
                and self.captured_identity != identity):
            self.invalidate()
            self.snapshot = self.baseline = self.captured_identity = self.captured_port = None

    def step(self, link, data, diag, busy):
        if (busy or STOP.is_set() or not data or data["mode"] != "AUTO"
            or data["override_raw"] != 255 or data["countdown"] != 0
            or diag.get("firmware") != "14033.5.4.0"
            or diag.get("board") != "DUCO BMB-BASIC 2V3"
            or diag.get("core_status") != "no_error"):
            self.abort()
            return
        if self.clock() < self.next_read:
            return
        if self.groups and self.collecting_port is not link.ser:
            self.invalidate()
        command = SERVICE_COMMANDS[len(self.groups)]
        try:
            port = link.open()
            if not self.groups:
                self.collecting_port = link.ser
            self.groups[command] = parse_service_parameters(command, read_command(port, command))
            if len(self.groups) == len(SERVICE_COMMANDS):
                self.capture(self.groups, link)
        except (OSError, ValueError, KeyError) as err:
            self.abort()
            self.stale = self.error = True
            self.failures += 1
            self.consecutive_failures += 1
            delay = SERVICE_RETRY_DELAYS[min(self.consecutive_failures - 1, len(SERVICE_RETRY_DELAYS) - 1)]
            self.next_read = self.clock() + delay
            link.close()
            LOG.warning("Read-only service inventory incomplete: %s (%s)%s; retry in %ds", command, type(err).__name__, safe_read_detail(err), delay)
        return True  # attempted one read, even if it failed

    def capture(self, groups, link):
        archived = save_service_snapshot(groups, self.path)
        sensor = groups["SensorCtrlParaGet"]
        fan = groups["FanParaGet"]
        self.snapshot = {
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "backup_at": archived,
            "max_high_level": fan["MAX HIGH LEVEL"],
            "max_fan_output": fan["MAX FAN OUT"],
            "min_fan_speed_setting": fan["MIN FAN SPEED"],
            "auto_calibration": fan["AUTO CALIB"],
            "humidity_setpoint": sensor["HUM SETPOINT"] / 100,
            "humidity_hysteresis": sensor["HUM HYSTERESIS"] / 100,
            "humidity_delta_active": sensor["HUM DELTA ACTIVE"],
            "co2_setpoint": sensor["CO2 SETPOINT"],
            "co2_hysteresis": sensor["CO2 HYSTERESIS"],
            "parameter_count": sum(map(len, groups.values())),
        }
        self.baseline = inventory_digest(groups)
        self.captured = self.clock()
        self.captured_identity, self.captured_port = link.identity, link.ser
        self.next_read = self.captured + SERVICE_INTERVAL
        self.stale = self.error = False
        self.consecutive_failures = 0
        self.abort()
        LOG.info("Read-only service inventory archived; 45 parameters")

    def state(self):
        if self.snapshot and not self.stale and self.clock() - self.captured <= SERVICE_MAX_AGE:
            return dict(self.snapshot)
        return None

    def display_state(self):
        result = {key: None for key, _, _ in SERVICE_FIELDS}
        if self.snapshot:
            result.update(self.snapshot, inventory_age=max(0, int(self.clock()-self.captured)))
            result["inventory_status"] = ("Verouderd; hercontrole nodig" if self.state() is None
                                          else "Nieuwe uitlezing bezig" if self.groups else "Actueel")
            if self.error:
                result["inventory_status"] = "Laatste uitlezing mislukt; vorige waarden"
        else:
            result["inventory_status"] = ("Uitlezing mislukt; nieuwe poging volgt" if self.error else
                                          "Uitlezing bezig" if self.groups else "Wacht op eerste veilige uitlezing")
        return result

    def proposal_ready(self, link):
        identity = self.captured_identity
        return (self.state() is not None and isinstance(identity, str)
                and re.fullmatch(r"[a-f0-9]{64}", identity) is not None
                and link.identity == identity and link.ser is not None
                and self.captured_port is link.ser and not self.groups and not self.error)

def service_device():
    return {"identifiers": ["duco_gateway_v1"], "name": "DucoBox Silent",
            "manufacturer": "DUCO", "model": "USB serial MQTT gateway", "sw_version": VERSION,
            "child_device": SERVICE_CHILD}

def service_payloads():
    for key, name, unit in SERVICE_FIELDS:
        p = {"device": service_device(),
             "unique_id": "duco_gateway_service_" + key, "name": name,
             "state_topic": SERVICE_BASE + "/state", "availability_topic": BASE + "/availability",
             "value_template": "{{ value_json." + key + " }}", "expire_after": 120,
             "entity_category": "diagnostic"}
        if unit:
            p["unit_of_measurement"] = unit
        if key in ("captured_at", "backup_at"):
            p["device_class"] = "timestamp"
        if key == "inventory_age":
            p["device_class"] = "duration"
        yield f"homeassistant/sensor/duco_gateway/service_{key}/config", p

class ServiceProposal:
    """MQTT edits create a private proposal only. This class has no serial-write path."""
    def __init__(self, path=SERVICE_PROPOSAL_PATH, pending=SERVICE_PENDING):
        self.path, self.pending = Path(path), Path(pending)
        self.message = "Geen voorstel"
    def available(self, inventory, link, owned):
        return not (owned or self.pending.exists()) and inventory.proposal_ready(link)
    def command(self, name, value, inventory, link, owned, permitted=lambda: True):
        try:
            if not permitted() or self.pending.exists():
                raise ValueError("Herstel vereist of verbinding gewijzigd")
            if name == "service_cancel" and value == "CANCEL":
                self.path.unlink(missing_ok=True)
                self.message = "Voorstel gewist; geen DUCO-wijziging"
                return
            if name not in ("service_humidity", "service_co2") or not self.available(inventory, link, owned):
                raise ValueError("Geen actuele serviceuitlezing; probeer later")
            key = name.removeprefix("service_")
            target = service_raw_value(key, value)
            _, _, _, _, _, factor, delta = SERVICE_SETPOINTS[key]
            current = inventory.snapshot[("humidity_setpoint" if key == "humidity" else "co2_setpoint")]
            if abs(target/factor-current) > delta:
                raise ValueError("Wijziging te groot voor een stap")
            if self.path.exists():
                old = read_service_proposal(self.path)
                if old["key"] != key:
                    raise ValueError("Eerst ander voorstel toepassen of wissen")
            if target == current*factor:
                self.path.unlink(missing_ok=True)
                self.message = "Geen wijziging nodig"
                return
            save_service_proposal(self.path, {"version":1,"key":key,"target":target,
                "identity":inventory.captured_identity,"baseline":inventory.baseline,
                "created_at":datetime.now(timezone.utc).isoformat()})
            self.message = "Voorstel opgeslagen; lokaal bevestigen met commission.sh --apply-proposal"
            LOG.info("Service proposal staged: %s; no firmware write", key)
        except (OSError, ValueError, KeyError, TypeError) as err:
            # Never log incoming payloads, paths or private board identity.
            self.message = "Voorstel geweigerd; controleer actuele waarden, bestaande voorstellen en grenzen"
            LOG.warning("Service proposal rejected: %s", type(err).__name__)
    def state(self, inventory):
        snap = inventory.snapshot or {}
        result = {"humidity":snap.get("humidity_setpoint"), "co2":snap.get("co2_setpoint"),
                  "status":self.message}
        if self.pending.exists():
            result["status"] = "Serviceherstel nodig; lokaal inspecteren"
        elif self.path.exists():
            try:
                proposal = read_service_proposal(self.path)
                key = proposal["key"]
                result[key] = proposal["target"]/SERVICE_SETPOINTS[key][5]
                if (inventory.baseline is not None and inventory.baseline != proposal["baseline"]
                    or inventory.captured_identity is not None and inventory.captured_identity != proposal["identity"]):
                    result["status"] = "Voorstel verouderd door configuratiewijziging; wissen"
                else:
                    result["status"] = "Voorstel wacht op lokale bevestiging" + ("; " + self.message if self.message.startswith("Voorstel geweigerd") else "")
            except (OSError, ValueError, KeyError, TypeError):
                result["status"] = "Voorstel verlopen of ongeldig; wissen"
        elif self.message.startswith("Voorstel opgeslagen"):
            result["status"] = "Geen voorstel"
        return result

LIVE_SERVICE_PATH = Path("/var/lib/duco-gateway/live-setpoints.json")
LIVE_LOCK = Path("/var/lib/duco-gateway/commissioning.lock")
LIVE_RETRY_SECONDS = 10
LIVE_REQUEST_SECONDS = 180
LIVE_SAVE_WINDOW = 120
LIVE_SENSOR_GROUP = "SensorCtrlParaGet"
LIVE_LABELS = {v[1] for v in SERVICE_SETPOINTS.values()}
LIVE_LAYOUT = (
    (0, "BOARD", 0, 12, 4, "no"), (1, "RF DLL", 12, 55, 2, "yes"),
    (2, "RF NL", 2, 76, 1, "no"), (3, "SNSR CTRL", 9, 44, 5, "yes"),
    (4, "VENTCTRL", 41, 168, 5, "yes"), (5, "DEVPARA", 43, 324, 5, "no"),
    (6, "FAN CALIB", 42, 20, 1, "yes"), (7, "FAN CTRL", 44, 10, 5, "yes"),
)

def live_groups_valid(groups):
    return (isinstance(groups, dict) and set(groups) == set(SERVICE_COMMANDS)
            and all(isinstance(groups[cmd], dict)
                    and set(groups[cmd]) == set(SERVICE_LABELS[cmd])
                    and all(type(v) is int and -32768 <= v <= 65535
                            for v in groups[cmd].values()) for cmd in SERVICE_COMMANDS))

def live_only_setpoints(a, b):
    return all(a[cmd][label] == b[cmd][label]
               for cmd in SERVICE_COMMANDS for label in SERVICE_LABELS[cmd]
               if cmd != LIVE_SENSOR_GROUP or label not in LIVE_LABELS)

def live_storage_ok(raw):
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if (len(lines) != 13 or lines[0].lower() != "datainfo"
            or lines[1] != "[DATAMNGR] INFO (sw14033 - v1 - OK)"
            or [v.strip() for v in lines[2].split("|")] !=
               ["idx","name","mid","size","ver","l2d","state"]
            or lines[-2:] != ["Use: 8/8", ">"]):
        raise ValueError("Unexpected storage layout")
    rows = []
    for line in lines[3:-2]:
        fields = [v.strip() for v in line.split("|")]
        if len(fields) != 7 or fields[-1] != "OK" or not all(
                re.fullmatch(r"[0-9]+", fields[i]) for i in (0,2,3,4)):
            raise ValueError("Storage module not healthy")
        rows.append((int(fields[0]),fields[1],int(fields[2]),int(fields[3]),int(fields[4]),fields[5]))
    if tuple(rows) != LIVE_LAYOUT:
        raise ValueError("Unexpected storage layout")

class LiveSetpoints:
    """One explicit, session-bound HA edit; never automatically replay writes.

    A volatile change is verified from two full reads. A separate two-action
    global save is optional; power-cycle verification is operator-confirmed.
    The existing commissioning journal always takes precedence.
    """
    def __init__(self, path=LIVE_SERVICE_PATH, pending=SERVICE_PENDING,
                 legacy=SERVICE_PROPOSAL_PATH, lock=LIVE_LOCK, clock=time.monotonic):
        self.path, self.pending, self.legacy, self.lock = map(Path,(path,pending,legacy,lock))
        self.clock = clock
        self.message = "Geen wijziging"
        self.request = None
        self.arm = None
        self.retry_at = 0
        self.recheck_at = 0
        self.checked = False
        self.record = None
        self.bad_record = False
        try:
            if self.path.is_symlink() or self.path.exists():
                if self.path.is_symlink() or self.path.stat().st_mode & 0o077:
                    raise ValueError("Unsafe journal")
                self.record = json.loads(self.path.read_text())
                self.validate(self.record)
                self.message = "Vorige wijziging wordt opnieuw uitgelezen; geen automatische schrijfopdracht"
        except (OSError,ValueError,TypeError,KeyError):
            self.record = None
            self.bad_record = True
            self.message = "Ongeldig servicejournaal; lokale servicecontrole vereist"

    @staticmethod
    def validate(record):
        if (not isinstance(record,dict) or set(record) !=
            {"version","identity","phase","initial","before","expected"}
            or type(record["version"]) is not int or record["version"] != 1
            or record["phase"] not in ("ram_intent","ram_verified","save_intent")
            or not isinstance(record["identity"],str)
            or not re.fullmatch("[a-f0-9]{64}",record["identity"])
            or not all(live_groups_valid(record[k]) for k in ("initial","before","expected"))
            or not live_only_setpoints(record["initial"],record["before"])
            or not live_only_setpoints(record["initial"],record["expected"])):
            raise ValueError("Invalid live journal")

    def sync_dir(self):
        fd = os.open(self.path.parent,os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def store(self, record):
        self.validate(record)
        fd,tmp = tempfile.mkstemp(prefix=".live-",dir=self.path.parent)
        try:
            with os.fdopen(fd,"w",encoding="utf-8") as file:
                json.dump(record,file,sort_keys=True)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp,self.path)
            self.record = record
            self.checked = False
            self.sync_dir()
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def clear(self, result):
        # The inventory already archives the actual observed settings.
        self.path.unlink(missing_ok=True)
        self.sync_dir()
        self.record = None
        self.checked = True
        self.message = result

    def blocking(self):
        return (self.bad_record or self.pending.exists()
                or bool(self.record and (self.record["phase"] != "ram_verified" or not self.checked)))

    def available(self, enabled, owned, data):
        # Stale inventory is NOT sufficient for a write, but can accept an
        # explicit request. The fresh double inventory is done before writing.
        return (enabled and not owned and not self.blocking() and bool(data)
                and data.get("mode") == "AUTO" and data.get("override_raw") == 255
                and data.get("countdown") == 0 and self.request is None)

    def state(self, inventory, enabled):
        snap = inventory.snapshot or {}
        msg = self.message
        if self.pending.exists():
            msg = "Eerder lokaal serviceherstel nodig; geen write"
        elif not enabled and not self.record and not self.bad_record:
            msg = "Bediening uitgeschakeld; alleen uitlezen"
        elif self.request is not None:
            msg = "Wijziging aangevraagd; veilige actuele uitlezing wordt gecontroleerd"
        elif self.arm and self.clock() > self.arm[1]:
            self.arm = None
            self.message = msg = "Opslagbevestiging verlopen; niets opgeslagen"
        elif self.legacy.exists() and not self.record and msg == "Geen wijziging":
            msg = "Oud voorstel niet uitgevoerd; voer nieuwe waarde in of wis voorstel"
        return {"humidity":snap.get("humidity_setpoint"),"co2":snap.get("co2_setpoint"),"status":msg}

    def command(self,name,value,enabled,owned,data,epoch,permitted):
        if self.pending.exists() or self.bad_record or not permitted():
            self.message = "Serviceherstel nodig of verbinding gewijzigd"
            return
        if name == "service_cancel" and value == "CANCEL":
            self.request = self.arm = None
            self.legacy.unlink(missing_ok=True)
            self.message = ("Aanvraag gewist; actuele DUCO-instelling niet gewijzigd"
                            if not self.record else "Aanvraag gewist; eerdere wijziging blijft onveranderd")
            return
        if not enabled or owned or not data or data.get("mode") != "AUTO" or data.get("override_raw") != 255 or data.get("countdown") != 0:
            self.message = "Niet uitgevoerd: bediening uit of DUCO niet in vrije AUTO"
            return
        if name in ("service_humidity","service_co2"):
            if self.blocking():
                self.message = "Eerdere wijziging nog niet geverifieerd; hercontrole volgt"
                return
            key = name.removeprefix("service_")
            try:
                target = service_raw_value(key,value)
            except ValueError:
                self.message = "Voorgestelde waarde buiten toegestane grenzen"
                return
            self.arm = None
            self.request = (key,target,epoch,self.clock()+LIVE_REQUEST_SECONDS)
            self.retry_at = 0
            self.message = "Wijziging aangevraagd"
            return
        if name == "service_save_arm" and value == "ARM":
            if self.record and self.checked and self.record["phase"] == "ram_verified" and self.request is None:
                self.arm = (epoch,self.clock()+LIVE_SAVE_WINDOW,inventory_digest(self.record["expected"]))
                self.message = "Globale opslag voorbereid: bevestig binnen 120 s alleen als geen andere DUCO-wijzigingen openstaan"
            else:
                self.message = "Geen gecontroleerde live wijziging om op te slaan"
        elif name == "service_save_confirm" and value == "SAVE":
            if (self.arm and self.record and self.checked and self.record["phase"] == "ram_verified"
                and self.arm[0] == epoch and self.clock() <= self.arm[1]
                and self.arm[2] == inventory_digest(self.record["expected"]) and self.request is None):
                deadline = self.arm[1]
                self.arm = None
                self.request = ("save",None,epoch,deadline)
                self.retry_at = 0
            else:
                self.message = "Opslag niet voorbereid of bevestiging verlopen; niets opgeslagen"
        elif name == "service_cycle_confirm" and value == "CYCLE":
            if self.record and self.record["phase"] == "save_intent":
                self.request = ("cycle",None,epoch,self.clock()+LIVE_REQUEST_SECONDS)
                self.retry_at = 0
            else:
                self.message = "Geen openstaande permanente opslag"

    @staticmethod
    def idle(link, identity=None):
        if not link.compatible() or (identity is not None and link.identity != identity):
            raise ValueError("Unsupported or changed board")
        if parse_diagnostic("CoreGetError",read_command(link.open(),"CoreGetError")) != {"core_status":"no_error"}:
            raise ValueError("Core status not healthy")
        box = link.box()
        if box["stat"].upper() != "AUTO" or int(box["ovrl"]) != 255 or int(box["cntdwn"]) != 0:
            raise ValueError("Not idle AUTO")

    @classmethod
    def fresh(cls,link,identity=None):
        cls.idle(link,identity)
        identity,port = link.identity,link.ser
        def read():
            return {cmd:parse_service_parameters(cmd,read_command(link.open(),cmd))
                    for cmd in SERVICE_COMMANDS}
        a,b = read(),read()
        if a != b or port is not link.ser:
            raise ValueError("Settings inconsistent")
        cls.idle(link,identity)
        if port is not link.ser:
            raise ValueError("Serial changed")
        return b

    @staticmethod
    def write_once(link,command):
        # Only the allowlisted field or the separately authorized global save.
        if command != "DataSave":
            match = re.fullmatch(r"SensorCtrlParaSet (0|14) ([0-9]+)",command)
            if not match:
                raise ValueError("Write not allowlisted")
            key = "humidity" if match[1] == "0" else "co2"
            factor = SERVICE_SETPOINTS[key][5]
            raw_value = int(match[2])
            if raw_value % factor or service_raw_value(key,str(raw_value//factor)) != raw_value:
                raise ValueError("Write outside policy")
        if STOP.is_set():
            raise InterruptedError("Stopping")
        raw = exchange(link.open(),command,char_delay=0.012,timeout=15)
        result = [line.strip().lower() for line in raw.splitlines()
                  if line.strip().lower() not in ("",">",command.lower())]
        if command == "DataSave":
            result = [v for v in result if not re.fullmatch(r"\[datamngr\] save - crc 0x[0-9a-f]{1,8}",v)]
        if result != ["done"]:
            raise ValueError("Write acknowledgement uncertain")

    def reconcile(self,groups,inventory,link,cycle=False):
        r = self.record
        inventory.capture(groups,link)
        if not r:
            return
        if link.identity != r["identity"]:
            raise ValueError("Different board")
        if r["phase"] == "save_intent":
            self.checked = True
            if cycle:
                if groups == r["expected"]:
                    self.clear("Permanent bevestigd na opgegeven DUCO-spanningscyclus")
                elif groups == r["initial"]:
                    self.clear("Oude waarden na opgegeven spanningscyclus; opslag niet gelukt")
                else:
                    self.checked = False
                    self.message = "Afwijkende waarden na spanningscyclus; servicecontrole nodig"
            else:
                self.message = "Opslagpoging geregistreerd; bevestig echte DUCO-spanningscyclus in HA"
            return
        if groups == r["expected"]:
            if groups == r["initial"]:
                self.clear("Werkelijke waarden bevestigd; terug op uitgangswaarden")
            else:
                if r["phase"] != "ram_verified":
                    self.store(dict(r,phase="ram_verified"))
                self.checked = True
                self.message = "Actuele DUCO-instelling bevestigd; permanente opslag nog niet bewezen"
        elif groups == r["initial"]:
            self.clear("Uitgangswaarden bevestigd; geen nieuwe instelling actief")
        elif r["phase"] == "ram_intent" and groups == r["before"]:
            self.store(dict(r,phase="ram_verified",expected=r["before"]))
            self.checked = True
            self.message = "Nieuwe instelling niet overgenomen; vorige live waarden bevestigd"
        else:
            self.checked = False
            self.message = "Onverwachte configuratie; geen volgende schrijfopdracht"

    def tick(self,link,inventory,enabled,owned,data,epoch,online):
        """One bounded attempt; reads may retry, hardware writes never replay."""
        now = self.clock()
        if self.request and (not online() or self.request[2]!=epoch or now>self.request[3]):
            self.request = None
            self.message = "Aanvraag verlopen/verbinding gewijzigd; niets opnieuw verstuurd"
        if self.arm and (not online() or self.arm[0]!=epoch or now>self.arm[1]):
            self.arm = None
        if self.pending.exists() or self.bad_record or owned or not data or data.get("mode")!="AUTO" or data.get("override_raw")!=255 or data.get("countdown")!=0:
            return False
        if (self.record and self.checked and self.record["phase"] == "ram_verified"
                and not inventory.stale and inventory.captured_identity == self.record["identity"]
                and inventory.baseline != inventory_digest(self.record["expected"])):
            self.checked = False
        request = self.request if enabled and online() and now >= self.retry_at else None
        check = self.record and not self.checked and now >= self.recheck_at
        if not request and not check:
            return False
        fd = None
        wrote = False
        try:
            fd = os.open(self.lock,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
            try:
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                self.retry_at = self.recheck_at = self.clock()+LIVE_RETRY_SECONDS
                return False
            identity = self.record["identity"] if self.record else None
            groups = self.fresh(link,identity)
            if not request:
                self.reconcile(groups,inventory,link)
                self.recheck_at = self.clock()+30
                return True
            key,target,gen,deadline = request
            if key == "cycle":
                if self.record and self.record["phase"]=="save_intent":
                    live_storage_ok(exchange(link.open(),"DataInfo"))
                    if STOP.is_set() or self.clock()>deadline or not online():
                        self.request=None
                        return True
                    self.reconcile(groups,inventory,link,cycle=True)
                self.request=None
                return True
            if self.record and (self.record["phase"]!="ram_verified"
                                or groups!=self.record["expected"]):
                self.request = None
                self.reconcile(groups,inventory,link)
                return True
            if key == "save":
                if not self.record or not self.checked or groups!=self.record["expected"]:
                    raise ValueError("Save context changed")
                live_storage_ok(exchange(link.open(),"DataInfo"))
                self.idle(link,identity)
                command="DataSave"
                record=dict(self.record,phase="save_intent")
            else:
                index,label,_,_,_,factor,delta = SERVICE_SETPOINTS[key]
                before=groups[LIVE_SENSOR_GROUP][label]
                if target==before:
                    self.request=None
                    inventory.capture(groups,link)
                    self.message="Werkelijke instelling is al gelijk"
                    return True
                if abs(target-before)>delta*factor:
                    self.request=None
                    self.message=f"Geweigerd: wijzig maximaal {delta} per stap"
                    inventory.capture(groups,link)
                    return True
                expected=copy.deepcopy(groups);expected[LIVE_SENSOR_GROUP][label]=target
                record={"version":1,"identity":link.identity,"phase":"ram_intent",
                        "initial":self.record["initial"] if self.record else groups,
                        "before":groups,"expected":expected}
                command=f"SensorCtrlParaSet {index} {target}"
            if STOP.is_set() or self.clock()>deadline or not online():
                self.request=None
                self.message="Aanvraag verlopen of verbinding gewijzigd; niets geschreven"
                return True
            # The journal is durable before issuing exactly one write.
            save_service_snapshot(groups,inventory.path)
            self.store(record)
            self.checked=False
            self.request=None
            self.legacy.unlink(missing_ok=True)
            if STOP.is_set() or self.clock()>deadline or not online():
                self.message="Verbinding gewijzigd voor schrijfopdracht; alleen hercontrole"
                self.recheck_at=0
                return True
            wrote=True
            try:
                self.write_once(link,command)
            except (OSError,ValueError,RuntimeError):
                link.close()
                self.message="Schrijfbevestiging onzeker; alleen uitlezing wordt herhaald"
            # Never reissue a lost write. Reacquire identity and compare all settings.
            if not STOP.is_set():
                after=self.fresh(link,record["identity"])
                self.reconcile(after,inventory,link)
            return True
        except (OSError,ValueError,KeyError,TypeError,RuntimeError) as err:
            link.close()
            inventory.invalidate()
            if wrote:
                self.request=None
                self.checked=False
                self.message="Schrijfopdracht mogelijk uitgevoerd; automatische uitleescontrole volgt"
            elif request:
                self.retry_at=self.clock()+LIVE_RETRY_SECONDS
                self.message="Actuele uitlezing nog niet betrouwbaar; nieuwe uitleespoging volgt"
            else:
                self.checked=False
                self.message="Servicecontrole onvolledig; nieuwe uitleespoging volgt"
            self.recheck_at=self.clock()+LIVE_RETRY_SECONDS
            LOG.warning("Live service verification: %s",type(err).__name__)
            return True
        finally:
            if fd is not None:
                os.close(fd)


def service_proposal_payloads():
    common = {"device":service_device(), "entity_category":"config",
              "availability_mode":"all",
              "availability":[{"topic":BASE+"/availability"},
                              {"topic":SERVICE_BASE+"/proposal/availability"}]}
    for key, label, unit in (("humidity","Vochtsetpoint (live)","%"),("co2","CO2 setpoint (experimenteel, live)","ppm")):
        _, _, lo, hi, step, _, _ = SERVICE_SETPOINTS[key]
        yield f"homeassistant/number/duco_gateway/service_proposal_{key}/config", {
            **common, "name":label, "unique_id":"duco_gateway_service_proposal_"+key,
            "state_topic":SERVICE_BASE+"/proposal/state","value_template":"{{ value_json."+key+" }}",
            "command_topic":SERVICE_BASE+"/proposal/set/"+key,"min":lo,"max":hi,"step":step,
            "unit_of_measurement":unit,"mode":"box","optimistic":False,"retain":False,"qos":0}
    # Cancel remains available during stale inventory, never changes firmware.
    yield "homeassistant/button/duco_gateway/service_proposal_cancel/config", {
        "device":service_device(),"entity_category":"config",
        "name":"Annuleer SERVICE aanvraag","unique_id":"duco_gateway_service_proposal_cancel",
        "availability_topic":BASE+"/availability","command_topic":SERVICE_BASE+"/proposal/set/cancel",
        "payload_press":"CANCEL","retain":False,"qos":0}
    for key,label,payload in (
        ("save_arm","Bereid globale DUCO-opslag voor","ARM"),
        ("save_confirm","Bevestig globale opslag (alle DUCO-data)","SAVE"),
        ("cycle_confirm","Bevestig uitgevoerde DUCO-spanningscyclus","CYCLE")):
        yield f"homeassistant/button/duco_gateway/service_{key}/config", {
            "device":service_device(),"entity_category":"config",
            "name":label,"unique_id":"duco_gateway_service_"+key,
            "availability_topic":BASE+"/availability",
            "command_topic":SERVICE_BASE+"/proposal/set/"+key,
            "payload_press":payload,"retain":False,"qos":0}
    yield "homeassistant/sensor/duco_gateway/service_proposal_status/config", {
        "device":service_device(),"entity_category":"diagnostic",
        "name":"SERVICE wijzigingsstatus","unique_id":"duco_gateway_service_proposal_status",
        "availability_topic":BASE+"/availability","state_topic":SERVICE_BASE+"/proposal/state",
        "value_template":"{{ value_json.status }}","expire_after":120}


def parse_control_flag(raw):
    token = raw.strip()
    if token == "":
        return PREVIEW_CEILING
    if token == "HIGH 90":
        return HIGH_PREVIEW_CEILING
    if token == "HIGH 98":
        return MAX_PREVIEW_CEILING
    raise ValueError("Invalid local control opt-in")


def run(cfg):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    _READ_DIAG.started()
    LOG.info("DUCO_READ_SCHEDULE patch=duco-read-spread-20270101-1 quiet=60 good=2 optional_gap=10")
    inbox = Inbox()
    need_discovery = threading.Event()
    enabled = CONTROL_FLAG.is_file() and not Path("/var/lib/duco-gateway/commissioning/pending.json").exists()
    ceiling = PREVIEW_CEILING
    if enabled:
        try:
            info = CONTROL_FLAG.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError("Unsafe control opt-in file")
            ceiling = parse_control_flag(CONTROL_FLAG.read_text(encoding="ascii"))
            if ceiling > PREVIEW_CEILING:
                LOG.warning("Supervised high mode locally enabled; max %d%% subject to box limits", ceiling)
        except (OSError, UnicodeError, ValueError):
            enabled = False
            LOG.warning("Control opt-in invalid; monitoring and recovery only")
    link = SerialLink(cfg["serial"], ceiling=ceiling)
    control = Controller(link, Marker(), enabled, settings=PresetSettings(PROFILE_SETTINGS_PATH))
    inventory = ServiceInventory()
    proposals = LiveSetpoints()
    # Try recovery even if initializing MQTT fails (e.g. invalid broker config).
    control.check_deadline(False, 0)
    client = make_client("duco-gateway-v1")
    client.username_pw_set(cfg["username"], cfg["password"])
    client.will_set(BASE + "/availability", "offline", qos=1, retain=True)
    client.reconnect_delay_set(min_delay=2, max_delay=60)
    client.max_queued_messages_set(16)
    def connected(c, u, f, reason, *args):
        inbox.connection(reason == 0)
        if reason == 0:
            need_discovery.set()
            if enabled:
                c.subscribe(CONTROL_BASE + "/set/+", qos=0)
            c.subscribe(SERVICE_BASE + "/proposal/set/+", qos=0)
            LOG.info("MQTT verbonden")
        else:
            LOG.warning("MQTT verbinding geweigerd: %s", reason)
    def disconnected(c, u, *args):
        inbox.connection(False)
        need_discovery.set()
    client.on_connect = connected
    client.on_disconnect = disconnected
    client.on_message = lambda c, u, m: inbox.receive(m.topic, m.payload, m.retain)
    client.connect_async(cfg["broker"], cfg["port"], keepalive=15)
    client.loop_start()

    def publish(topic, payload, retained=False):
        if not inbox.session()[0]:
            raise ConnectionError("MQTT niet verbonden")
        # No blocking wait while actively controlling. State is QoS 0 so no
        # delayed replay after disconnect; configuration and availability use QoS 1.
        msg = client.publish(topic, payload, qos=1 if retained else 0, retain=retained)
        if msg.rc != 0:
            raise ConnectionError("MQTT publish rejected")
        if retained and not control.owned:
            msg.wait_for_publish(timeout=2)
            if not msg.is_published():
                raise TimeoutError("MQTT bevestiging ontbreekt")

    background = BackgroundReadSchedule()
    next_measure = next_diag = next_verify = 0
    data = None
    diag = {}
    diag_port = None
    announced = False
    last_control_avail = None
    next_control_state = 0
    discovered_limit = None
    try:
        while not STOP.is_set():
            online, epoch = inbox.session()
            if not online:
                inventory.abort()
            # Owned boost recovery runs BEFORE MQTT operations and without broker.
            was_owned = control.owned
            control.check_deadline(online, epoch)
            if was_owned and not control.owned:
                next_measure = 0
                next_control_state = 0
            now = time.monotonic()
            background.begin_cycle(link.ser, link.retries)
            if enabled and not control.owned and not control.verified and now >= next_verify:
                next_verify = now + 30
                try:
                    control.inspect()
                except Exception as err:
                    link.close()
                    control.status = "checking"
                    LOG.warning("Control verification delayed: %s%s", type(err).__name__, safe_read_detail(err))
            try:
                # Temporary loss of verification does not invalidate discovery
                # or baseline measurements. Update only control configs when a
                # new, verified ceiling is actually different.
                if (online and enabled and not control.owned and not need_discovery.is_set()
                        and control.maximum is not None and control.maximum != discovered_limit):
                    for topic, config in control_payloads(control.maximum):
                        publish(topic, json.dumps(config, ensure_ascii=False), True)
                    discovered_limit = control.maximum
                if online and need_discovery.is_set() and not control.owned:
                    need_discovery.clear()
                    try:
                        publish(BASE + "/availability", "offline", True)
                        publish(CONTROL_BASE + "/availability", "offline", True)
                        publish(SERVICE_BASE + "/proposal/availability", "offline", True)
                        for topic, config in (*discovery_payloads(), *diagnostic_payloads(), *control_sensors(), *control_payloads(control.maximum or 60), *service_payloads(), *service_proposal_payloads()):
                            # Keep the controls discoverable even if disabled.
                            # Only availability and the root-owned opt-in authorize use.
                            publish(topic, json.dumps(config, ensure_ascii=False), True)
                    except Exception:
                        need_discovery.set()
                        raise
                    discovered_limit = control.maximum
                    announced = False
                    last_control_avail = None
                    next_control_state = 0
                    next_measure = 0

                # Serial monitoring continues with no MQTT. While controlling,
                # use a shorter cycle and do not run optional diagnostics.
                if now >= next_measure:
                    try:
                        measurement_port = link.ser
                        data = link.measure()
                        # A full measurement retry can reopen the UART. Do not
                        # retain authorisation or partial service groups across it.
                        if measurement_port is not None and measurement_port is not link.ser and not control.owned:
                            control.verified = False
                            next_verify = 0
                        was_owned = control.owned
                        control.observe(data)
                        background.measured(link.ser, link.retries,
                                            normal=not control.owned and not was_owned)
                        next_measure = time.monotonic() + (5 if control.owned else (1 if was_owned else 25))
                    except Exception as err:
                        data = None
                        inventory.invalidate()
                        announced = False
                        if control.owned:
                            control.restore("serial read failed")
                        else:
                            control.verified = False
                        background.failed(link.ser, link.retries)
                        LOG.warning("Meetcyclus overgeslagen: %s", type(err).__name__)
                        next_measure = time.monotonic() + 5
                        if online:
                            publish(BASE + "/availability", "offline", True)
                    if data is not None and online and not need_discovery.is_set():
                        publish(BASE + "/state", json.dumps(data, ensure_ascii=False))
                        if not announced:
                            publish(BASE + "/availability", "online", True)
                            LOG.info("Geldige DUCO meting; HA sensoren online")
                            announced = True
                        if diag_port is not link.ser or link.ser is None:
                            inventory.invalidate()
                            if diag_port is not None:
                                # Never report old port diagnostics as current.
                                next_diag = 0
                                diag_port = None
                        current_diag = diag if diag_port is link.ser else {}
                        payload = {key: current_diag.get(key, "unknown") for key in
                                   ("firmware", "board", "core_status")}
                        observed_commands = list(MEASURE_COMMANDS)
                        for command, key in zip(CORE_DIAGNOSTIC_COMMANDS, ("firmware", "board", "core_status")):
                            if key in current_diag and current_diag[key] != "unknown":
                                observed_commands.append(command)
                        payload["read_commands"] = ", ".join(observed_commands)
                        payload.update(serial_retries=link.retries, failed_cycles=link.failed_cycles,
                                       successful_cycles=link.successful_cycles, service_read_failures=inventory.failures)
                        publish(BASE + "/diagnostics", json.dumps(payload, ensure_ascii=False))
                        inventory.reconcile_identity(link.identity)
                        # Preserve the old local abort guards without doing a serial read.
                        if (control.owned or was_owned or bool(inbox.items)
                                or proposals.request is not None or data['mode'] != 'AUTO'
                                or data['override_raw'] != 255 or data['countdown'] != 0
                                or current_diag.get('firmware') != '14033.5.4.0'
                                or current_diag.get('board') != 'DUCO BMB-BASIC 2V3'
                                or current_diag.get('core_status') != 'no_error'):
                            inventory.abort()
                        # Publish existing display data; optional reads are scheduled below.
                        publish(SERVICE_BASE + "/state", json.dumps(inventory.display_state()))
                        if link.ser is None:
                            control.verified = False
                            next_verify = 0

                # Commands are processed only after fresh telemetry and discovery.
                item = inbox.pop()
                if item:
                    name, value, generation, arrived = item
                    def same_session():
                        return (inbox.session() == (True, generation) and not STOP.is_set()
                                and (name not in ("start", "preset") or not inbox.cancel_pending(generation)))
                    if (same_session() and time.monotonic() - arrived < 15 and
                            ((name == "auto" and value == "AUTO" and control.owned) or
                             (announced and data is not None and not need_discovery.is_set()))):
                        if name in SERVICE_ACTIONS:
                            proposals.command(name, value, enabled, control.owned, data, generation, same_session)
                            publish(SERVICE_BASE + "/proposal/state", json.dumps(proposals.state(inventory,enabled)))
                        elif (enabled and not proposals.blocking() and proposals.request is None) or (name == "auto" and control.owned):
                            control.command(name, value, generation, same_session)
                        if name in ("start", "auto", "preset"):
                            inventory.abort()
                            next_measure = 0
                    elif name in ("start", "preset"):
                        control.last_result = "Niet uitgevoerd: opdracht verouderd of verbinding niet gereed"

                control.check_deadline(*inbox.session())
                if (not inbox.items and proposals.tick(link,inventory,enabled,control.owned,data,epoch,
                        lambda: inbox.session() == (True,epoch) and not STOP.is_set())):
                    next_control_state = next_measure = 0
                    if inbox.session() == (True,epoch) and not need_discovery.is_set():
                        publish(SERVICE_BASE + "/state", json.dumps(inventory.display_state()))
                    if link.ser is None:
                        control.verified = False
                        next_verify = next_diag = 0
                if online and not need_discovery.is_set():
                    available = "online" if enabled and control.verified and control.maximum is not None and announced and control.status in ("idle", "boost") and not proposals.blocking() and proposals.request is None else "offline"
                    if available != last_control_avail:
                        publish(CONTROL_BASE + "/availability", available, True)
                        _READ_DIAG.availability(last_control_avail, available, control.verified,
                                                control.status, announced, enabled,
                                                control.maximum is not None, proposals.request is not None)
                        last_control_avail = available
                    # State updates on demand / active timer, with no broker queue.
                    if item or now >= next_control_state:
                        publish(CONTROL_BASE + "/state", json.dumps(control.state()))
                        publish(SERVICE_BASE + "/proposal/state", json.dumps(proposals.state(inventory,enabled)))
                        publish(SERVICE_BASE + "/proposal/availability",
                                "online" if proposals.available(enabled,control.owned,data) and announced else "offline",True)
                        next_control_state = now + (5 if control.owned else 25)
                # Optional batches only follow a newly completed normal measure.
                # Revalidate ownership/inbox after deadlines and user actions.
                background.observe_port(link.ser, link.retries)
                if (background.ready() and not control.owned
                        and (not enabled or control.verified) and online and not inbox.items
                        and not need_discovery.is_set() and proposals.request is None
                        and data is not None):
                    current_diag = diag if diag_port is link.ser else {}
                    idle_auto = (data['mode'] == 'AUTO' and data['override_raw'] == 255
                                 and data['countdown'] == 0)
                    service_ready = (
                        idle_auto and time.monotonic() >= inventory.next_read
                        and current_diag.get('firmware') == '14033.5.4.0'
                        and current_diag.get('board') == 'DUCO BMB-BASIC 2V3'
                        and current_diag.get('core_status') == 'no_error')
                    kind = None
                    # Preserve a partial same-port snapshot; no interleaving.
                    if inventory.groups and service_ready:
                        kind = 'service'
                    elif time.monotonic() >= next_diag:
                        kind = 'diagnostics'
                    elif idle_auto and control.profile_refresh_due():
                        kind = 'profiles'
                    elif service_ready:
                        kind = 'service'
                    if kind is not None and background.claim():
                        if kind == 'service':
                            inventory.step(link, data, current_diag,
                                           control.owned or bool(inbox.items)
                                           or proposals.request is not None)
                            publish(SERVICE_BASE + '/state',
                                    json.dumps(inventory.display_state()))
                        elif kind == 'profiles':
                            control.refresh_profiles(cancelled=lambda: bool(inbox.items))
                            next_control_state = 0
                        else:
                            diag = link.diagnostics(cancelled=lambda: bool(inbox.items))
                            diag_port = link.ser
                            next_diag = time.monotonic() + (
                                DIAGNOSTIC_INTERVAL
                                if len(diag) == len(CORE_DIAGNOSTIC_COMMANDS)
                                and all(v != 'unknown' for v in diag.values()) else 120)
                        if link.ser is None:
                            control.verified = False
                            next_verify = 0
                            next_measure = 0
                            background.failed(link.ser, link.retries)
                        else:
                            background.observe_port(link.ser, link.retries)

            except Exception as err:
                background.failed(link.ser, link.retries)
                LOG.warning("Gateway cycle: %s", type(err).__name__)
                if control.owned:
                    control.restore("gateway cycle failure")
                announced = False
                next_measure = min(next_measure, time.monotonic() + 5)
            STOP.wait(1)
    finally:
        if control.owned:
            control.restore("service stopping", cleanup=True)
        link.close()
        if inbox.session()[0]:
            try:
                publish(CONTROL_BASE + "/availability", "offline", True)
                publish(SERVICE_BASE + "/proposal/availability", "offline", True)
                publish(BASE + "/availability", "offline", True)
            except Exception:
                pass
        client.disconnect()
        client.loop_stop()

if __name__ == "__main__":
    if sys.argv[1:] == ["--version"]:
        print(VERSION)
        raise SystemExit(0)
    with open(sys.argv[1], encoding="utf-8") as f:
        cfg = json.load(f)
    if len(sys.argv) > 2 and sys.argv[2] == "--preflight":
        preflight(cfg)
    else:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: STOP.set())
        run(cfg)
