#!/usr/bin/env python3
"""DUCO MQTT bridge with explicitly opted-in, bounded boost control."""
import json
import hashlib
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

VERSION = "1.0.0"
BASE = "duco/gateway"
SAFE_COMMANDS = frozenset(("SensorInfo", "FanSpeed", "Network", "SensorCtrlInfo"))
DIAGNOSTIC_COMMANDS = ("SwVersion", "BoardInfo", "CoreGetError", "Help /all")
MEASURE_COMMANDS = ("SensorInfo", "FanSpeed", "Network", "SensorCtrlInfo")
DIAGNOSTIC_INTERVAL = 900
SERVICE_COMMANDS = ("FanParaGet", "SensorCtrlParaGet", "VentCtrlParaGet")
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
    if command not in SAFE_COMMANDS and command not in DIAGNOSTIC_COMMANDS and command not in SERVICE_COMMANDS:
        raise ValueError("Niet toegestaan serial commando")
    return exchange(ser, command, char_delay=0.004)

def exchange(ser, command, cleanup=False, char_delay=0.004, timeout=8):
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
        if received.rstrip().endswith((b"\r>", b"\n>")):
            if received.strip(b"\r\n \t>"):
                break
    else:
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
    time.sleep(0.35)
    return "\r".join(lines)

def safe_read_detail(err):
    if isinstance(err, TimeoutError):
        msg = str(err)
        for cmd in (*MEASURE_COMMANDS, *DIAGNOSTIC_COMMANDS, *SERVICE_COMMANDS):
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

    def open(self):
        if self.ser is None:
            if self.factory is None:
                import serial
                self.factory = serial.Serial
            self.ser = self.factory(self.path, 115200, timeout=0.1, write_timeout=2,
                                   xonxoff=False, rtscts=False, dsrdtr=False,
                                   exclusive=True)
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
                return parse(*(read_command(ser, cmd) for cmd in MEASURE_COMMANDS))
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
        firmware = parse_diagnostic("SwVersion", exchange(ser, "SwVersion", cleanup=cleanup))
        raw = exchange(ser, "BoardInfo", cleanup=cleanup)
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
        for command in DIAGNOSTIC_COMMANDS:
            if STOP.is_set() or cancelled():
                break
            try:
                result.update(parse_diagnostic(command, read_command(self.open(), command)))
            except (OSError, ValueError, KeyError):
                self.close()
                LOG.warning("Optional DUCO diagnostic unavailable: %s", command)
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
}


def diagnostic_payloads():
    device = {"identifiers": ["duco_gateway_v1"], "name": "DucoBox Silent",
              "manufacturer": "DUCO", "model": "USB serial MQTT gateway",
              "sw_version": VERSION}
    for key, name in DIAGNOSTIC_SENSORS.items():
        yield "homeassistant/sensor/duco_gateway/" + key + "/config", {
            "name": name, "unique_id": "duco_gateway_" + key,
            "state_topic": BASE + "/diagnostics",
            "value_template": "{{ value_json." + key + " }}",
            "availability_topic": BASE + "/availability",
            "expire_after": 120, "entity_category": "diagnostic", "device": device}


# Only this exact firmware/board is eligible for experimental active control.
CONTROL_FLAG = Path("/opt/duco-gateway/control-enabled")
MARKER_PATH = Path("/var/lib/duco-gateway/owned-boost.json")
CONTROL_BASE = BASE + "/control"
# Normal ceiling 80%; higher ceilings require explicit local opt-in and
# matching physical commissioning. 100% is deliberately not exposed.
PREVIEW_CEILING = 80
HIGH_PREVIEW_CEILING = 90
MAX_PREVIEW_CEILING = 98
PERCENTAGES = tuple(range(20, MAX_PREVIEW_CEILING + 1))

def bounded_boost_limit(fan, ceiling=PREVIEW_CEILING):
    if type(ceiling) is not int or ceiling not in (PREVIEW_CEILING, HIGH_PREVIEW_CEILING, MAX_PREVIEW_CEILING):
        raise ValueError("Invalid local preview ceiling")
    cap = min(ceiling, fan["MAX HIGH LEVEL"], fan["MAX FAN OUT"])
    choices = [p for p in PERCENTAGES if p <= cap]
    if cap < 25 or not choices:
        raise ValueError("Configured limit too low for boost slider")
    return choices[-1]

DURATIONS = (15, 30, 60)
# DUCO acknowledges a command before its ventilation target necessarily settles.
# Read at most six times, with a monotonic 8 s verification window; an already
# running serial query can take up to its own 8 s timeout. Never resend a boost.
START_PREFLIGHT_ATTEMPTS = 2
START_PREFLIGHT_WINDOW = 35.0
CONFIRM_ATTEMPTS = 6
CONFIRM_WINDOW = 8.0
CONFIRM_DELAY = 0.8
COMMANDS = {"percent", "duration", "start", "auto"}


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
    def __init__(self, link, marker, enabled=False, clock=time.monotonic):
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
            LOG.info("Owned override released (%s), box mode %s", reason, box["stat"])
            return True
        except Exception as err:
            self.link.close()
            self.verified = False
            self.status = "recovery_pending"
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
                data["countdown"] != 0 or data["humidity_request"] > self.percent):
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
        # Explicit AUTO must be allowed to recover an owned override even if
        # the previous serial read invalidated verification. restore() itself
        # checks board identity and ownership before any write.
        if name == "auto" and payload == "AUTO":
            if self.owned:
                self.restore("AUTO requested")
            return
        if not self.enabled or not self.verified:
            return
        if self.owned or self.status != "idle":
            return
        if name == "percent" and re.fullmatch(r"[0-9]{2}(?:\.0+)?", payload):
            value = int(payload.split(".")[0])
            if value in PERCENTAGES and self.maximum is not None and value <= self.maximum:
                self.percent = value
        elif name == "duration" and payload in {str(x) for x in DURATIONS}:
            self.minutes = int(payload)
        elif name == "start" and payload == "START":
            if self.percent > 60 and self.minutes != 15:
                LOG.warning("Boost refused: preview above 60%% is limited to 15 min")
                return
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
                            data["override_raw"] != 255 or
                            max(data["target_percent"], data["humidity_request"]) >= self.percent or
                            not permitted()):
                        LOG.warning("Boost refused: baseline, demand or session changed")
                        return
                    stage = "board identity (SwVersion/BoardInfo)"
                    if not self.link.compatible():
                        self.verified = False
                        self.status = "unsupported_hardware"
                        return
                    if not permitted():
                        return
                    stage = "CoreGetError"
                    core = parse_diagnostic("CoreGetError", read_command(self.link.open(), "CoreGetError"))
                    if core.get("core_status") != "no_error":
                        LOG.warning("Boost refused: core status not healthy")
                        return
                    if not permitted():
                        return
                    stage = "FanParaGet (two fresh reads)"
                    previous = self.percent
                    self.maximum = None
                    self.refresh_limit()
                    if previous > self.maximum:
                        self.percent = self.maximum
                        LOG.warning("Boost refused: requested level above current box limit")
                        return
                    if not permitted():
                        return
                    stage = "final Network"
                    box = self.link.box()
                    if (int(box["ovrl"]) != 255 or box["stat"].upper() != "AUTO" or
                            int(box["cntdwn"]) != 0 or int(box["trgt"]) >= self.percent or
                            not permitted()):
                        LOG.warning("Boost refused: final state or session changed")
                        return
                    break
                except (OSError, ValueError, KeyError) as err:
                    # No owned marker and no write exist yet. Retrying this
                    # read-only sequence cannot activate or duplicate a boost.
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

    def state(self):
        remaining = max(0, math.ceil(self.deadline - self.clock())) if self.deadline is not None else 0
        return {"boost_percent": self.percent, "boost_minutes": str(self.minutes),
                "boost_seconds": remaining, "control_status": self.status,
                "boost_maximum": self.maximum,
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
        if retained or not topic.startswith(CONTROL_BASE + "/set/") or len(payload) > 16:
            return
        name = topic.removeprefix(CONTROL_BASE + "/set/")
        if name not in COMMANDS:
            return
        try:
            value = payload.decode("ascii")
        except UnicodeError:
            return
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
                 value_template="{{ value_json.boost_percent }}", min=20, max=maximum, step=1,
                 unit_of_measurement="%", command_topic=CONTROL_BASE + "/set/percent",
                 optimistic=False, retain=False, qos=0, mode="slider")
    yield entity("select", "boost_minutes", "Boost duur", **state,
                 value_template="{{ value_json.boost_minutes }}", options=[str(x) for x in DURATIONS],
                 command_topic=CONTROL_BASE + "/set/duration", optimistic=False, retain=False, qos=0)
    yield entity("button", "boost_start", "Start ventilatieboost",
                 command_topic=CONTROL_BASE + "/set/start", payload_press="START", retain=False, qos=0)
    yield entity("button", "boost_auto", "Herstel AUTO",
                 command_topic=CONTROL_BASE + "/set/auto", payload_press="AUTO", retain=False, qos=0)


def control_sensors():
    device = {"identifiers": ["duco_gateway_v1"], "name": "DucoBox Silent",
              "manufacturer": "DUCO", "model": "USB serial MQTT gateway", "sw_version": VERSION}
    for key, name, unit in (("control_status", "Regelstatus", None),
                            ("boost_seconds", "Boost resterend", "s"),
                            ("override_raw", "Override ruwe waarde", None),
                            ("boost_maximum", "Boost bovengrens", "%")):
        p = {"device": device, "unique_id": "duco_gateway_" + key, "name": name,
             "state_topic": CONTROL_BASE + "/state", "availability_topic": BASE + "/availability",
             "value_template": "{{ value_json." + key + " }}", "expire_after": 120}
        if unit:
            p["unit_of_measurement"] = unit
            if unit == "s":
                p["device_class"] = "duration"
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

class ServiceInventory:
    """One read-only group per idle measurement; no extra UART owner or writes."""
    def __init__(self, path=SERVICE_PATH, clock=time.monotonic):
        self.path, self.clock = path, clock
        self.groups = {}
        self.snapshot = None
        self.next_read = 0
        self.captured = float("-inf")

    def abort(self):
        self.groups = {}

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
        command = SERVICE_COMMANDS[len(self.groups)]
        try:
            self.groups[command] = parse_service_parameters(command, read_command(link.open(), command))
            if len(self.groups) == len(SERVICE_COMMANDS):
                archived = save_service_snapshot(self.groups, self.path)
                self.snapshot = {
                    "captured_at": datetime.now(timezone.utc).isoformat(),
                    "backup_at": archived,
                    "max_high_level": self.groups["FanParaGet"]["MAX HIGH LEVEL"],
                    "max_fan_output": self.groups["FanParaGet"]["MAX FAN OUT"],
                    "min_fan_speed_setting": self.groups["FanParaGet"]["MIN FAN SPEED"],
                    "auto_calibration": self.groups["FanParaGet"]["AUTO CALIB"],
                    "humidity_setpoint": self.groups["SensorCtrlParaGet"]["HUM SETPOINT"] / 100,
                    "co2_setpoint": self.groups["SensorCtrlParaGet"]["CO2 SETPOINT"],
                    "parameter_count": sum(map(len, self.groups.values())),
                }
                self.captured = self.clock()
                self.next_read = self.captured + SERVICE_INTERVAL
                self.abort()
                LOG.info("Read-only service inventory archived; 45 parameters")
        except (OSError, ValueError, KeyError) as err:
            self.abort()
            self.snapshot = None
            self.next_read = self.clock() + 120
            link.close()
            LOG.warning("Read-only service inventory incomplete: %s (%s)%s", command, type(err).__name__, safe_read_detail(err))

    def state(self):
        if self.snapshot and self.clock() - self.captured <= SERVICE_MAX_AGE:
            return dict(self.snapshot)
        return None

def service_payloads():
    device = {"identifiers": ["duco_gateway_v1"], "name": "DucoBox Silent",
              "manufacturer": "DUCO", "model": "USB serial MQTT gateway", "sw_version": VERSION}
    fields = (
        ("max_high_level", "Service maximumstand", "%"),
        ("max_fan_output", "Service maximale ventilatoruitgang", "%"),
        ("min_fan_speed_setting", "Service minimumtoerental instelling", "rpm"),
        ("auto_calibration", "Service automatische kalibratie", None),
        ("humidity_setpoint", "Service vochtsetpoint", "%"),
        ("co2_setpoint", "Service CO2 setpoint", "ppm"),
        ("parameter_count", "Service parameters gelezen", None),
        ("captured_at", "Service uitlezing UTC", None),
        ("backup_at", "Service back-up UTC", None),
    )
    for key, name, unit in fields:
        p = {"device": device, "unique_id": "duco_gateway_service_" + key, "name": name,
             "state_topic": SERVICE_BASE + "/state", "availability_topic": BASE + "/availability",
             "value_template": "{{ value_json." + key + " }}", "expire_after": 120,
             "entity_category": "diagnostic"}
        if unit:
            p["unit_of_measurement"] = unit
        if key in ("captured_at", "backup_at"):
            p["device_class"] = "timestamp"
        yield f"homeassistant/sensor/duco_gateway/service_{key}/config", p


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
    control = Controller(link, Marker(), enabled)
    inventory = ServiceInventory()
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
                        for topic, config in (*discovery_payloads(), *diagnostic_payloads(), *control_sensors(), *control_payloads(control.maximum or 60), *service_payloads()):
                            is_control = config.get("command_topic") is not None
                            publish(topic, json.dumps(config, ensure_ascii=False) if enabled or not is_control else "", True)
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
                        data = link.measure()
                        was_owned = control.owned
                        control.observe(data)
                        next_measure = time.monotonic() + (5 if control.owned else (1 if was_owned else 25))
                    except Exception as err:
                        data = None
                        inventory.abort()
                        announced = False
                        if control.owned:
                            control.restore("serial read failed")
                        else:
                            control.verified = False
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
                        payload = {key: diag.get(key, "unknown") for key in
                                   ("firmware", "board", "core_status", "read_commands")}
                        payload.update(serial_retries=link.retries, failed_cycles=link.failed_cycles)
                        publish(BASE + "/diagnostics", json.dumps(payload, ensure_ascii=False))
                        if diag_port is not link.ser or link.ser is None:
                            inventory.abort()
                            inventory.snapshot = None
                            if diag_port is not None:
                                # Identity from a previous serial connection cannot
                                # authorize the next inventory; schedule one recheck.
                                next_diag = 0
                                diag_port = None
                        service_state = inventory.state()
                        if service_state is not None:
                            publish(SERVICE_BASE + "/state", json.dumps(service_state))
                        # One bounded read using only fresh idle data; never while
                        # a gateway-owned boost or queued control request exists.
                        inventory.step(link, data, diag if diag_port is link.ser else {},
                                       control.owned or was_owned or bool(inbox.items))
                        if link.ser is None:
                            control.verified = False
                            next_verify = 0

                # Commands are processed only after fresh telemetry and discovery.
                item = inbox.pop()
                if item:
                    name, value, generation, arrived = item
                    def same_session():
                        return (inbox.session() == (True, generation) and not STOP.is_set()
                                and (name != "start" or not inbox.cancel_pending(generation)))
                    if (same_session() and time.monotonic() - arrived < 15 and
                            ((name == "auto" and value == "AUTO" and control.owned) or
                             (announced and data is not None and not need_discovery.is_set()))):
                        control.command(name, value, generation, same_session)
                        if name in ("start", "auto"):
                            inventory.abort()
                            next_measure = 0

                control.check_deadline(*inbox.session())
                if online and not need_discovery.is_set():
                    available = "online" if enabled and control.verified and control.maximum is not None and announced and control.status in ("idle", "boost") else "offline"
                    if available != last_control_avail:
                        publish(CONTROL_BASE + "/availability", available, True)
                        last_control_avail = available
                    # State updates on demand / active timer, with no broker queue.
                    if item or now >= next_control_state:
                        publish(CONTROL_BASE + "/state", json.dumps(control.state()))
                        next_control_state = now + (5 if control.owned else 25)
                if not control.owned and online and now >= next_diag and not inbox.items:
                    diag = link.diagnostics(cancelled=lambda: bool(inbox.items))
                    diag_port = link.ser
                    if link.ser is None:
                        control.verified = False
                        next_verify = 0
                    next_diag = time.monotonic() + (DIAGNOSTIC_INTERVAL if len(diag) == 4 else 120)
            except Exception as err:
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
