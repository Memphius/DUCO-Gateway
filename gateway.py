#!/usr/bin/env python3
"""DUCO read-only MQTT bridge. No remote command subscriptions."""
import json
import logging
import re
import signal
import sys
import threading
import time

VERSION = "0.2.0"
BASE = "duco/gateway"
SAFE_COMMANDS = frozenset(("SensorInfo", "FanSpeed", "Network", "SensorCtrlInfo"))
DIAGNOSTIC_COMMANDS = ("SwVersion", "BoardInfo", "CoreGetError", "Help /all")
MEASURE_COMMANDS = ("SensorInfo", "FanSpeed", "Network", "SensorCtrlInfo")
DIAGNOSTIC_INTERVAL = 900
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

def parse(sensor, fan, network, control):
    rh = number(r"^\s*RH\s*:\s*(\d+)", sensor) / 100
    temp = number(r"^\s*TEMP\s*:\s*(-?\d+)", sensor) / 10
    rpm = number(r"FanSpeed:\s*Actual\s+(\d+)", fan)
    filt = number(r"Filtered\s+(\d+)", fan)
    humidity_req = number(r"Hum output req\s*:\s*(\d+)", control)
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
                humidity_request=humidity_req, mode=mode, countdown=countdown)

def read_command(ser, command):
    if command not in SAFE_COMMANDS and command not in DIAGNOSTIC_COMMANDS:
        raise ValueError("Niet toegestaan serial commando")
    ser.reset_input_buffer()
    for b in (command + "\r\n").encode("ascii"):
        ser.write(bytes([b]))
        time.sleep(0.004)
    received = bytearray()
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and not STOP.is_set():
        received.extend(ser.read(min(4096, ser.in_waiting or 1)))
        if len(received) > 16384:
            raise ValueError("Te groot antwoord")
        if received.rstrip().endswith((b"\r>", b"\n>")):
            break
    else:
        raise TimeoutError(command + ": geen complete prompt")
    raw = received.decode("ascii", errors="replace")
    lines = raw.splitlines()
    if ("log data lost" in raw.lower() or "unknown cmd" in raw.lower() or
        "incorrect cmd" in raw.lower() or "failed" in raw.lower() or
        not any(line.strip().lower() == command.lower() for line in lines)):
        raise ValueError(command + ": antwoord of echo onbetrouwbaar")
    time.sleep(0.15)
    return raw

class SerialLink:
    """Keep the UART open; discard incomplete frames and reopen once on failure."""
    def __init__(self, path, factory=None):
        self.path = path
        self.factory = factory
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
            STOP.wait(2)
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
                LOG.warning("Serial retry after %s", type(err).__name__)
                STOP.wait(1)

    def diagnostics(self):
        result = {}
        for command in DIAGNOSTIC_COMMANDS:
            if STOP.is_set():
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


def run(cfg):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    online = threading.Event()
    need_discovery = threading.Event()
    client = make_client("duco-gateway-v1")
    client.username_pw_set(cfg["username"], cfg["password"])
    client.will_set(BASE + "/availability", "offline", qos=1, retain=True)
    client.reconnect_delay_set(min_delay=2, max_delay=60)
    client.max_queued_messages_set(16)
    def connected(c, u, f, reason, *args):
        if reason == 0:
            need_discovery.set()
            online.set()
            LOG.info("MQTT verbonden")
        else:
            online.clear()
            LOG.warning("MQTT verbinding geweigerd: %s", reason)
    def disconnected(c, u, *args):
        online.clear()
        need_discovery.set()
    client.on_connect = connected
    client.on_disconnect = disconnected
    client.connect_async(cfg["broker"], cfg["port"], keepalive=30)
    client.loop_start()

    def publish(topic, payload, retained=False):
        if not online.is_set():
            raise ConnectionError("MQTT niet verbonden")
        msg = client.publish(topic, payload, qos=1, retain=retained)
        if msg.rc != 0:
            raise ConnectionError("MQTT publish rc=" + str(msg.rc))
        msg.wait_for_publish(timeout=4)
        if not msg.is_published():
            raise TimeoutError("MQTT bevestiging ontbreekt")

    link = SerialLink(cfg["serial"])
    diag = {}
    next_diag = 0
    try:
        announced = False
        while not STOP.is_set():
            if not online.wait(timeout=1):
                announced = False
                continue
            start = time.monotonic()
            try:
                if need_discovery.is_set():
                    need_discovery.clear()
                    try:
                        publish(BASE + "/availability", "offline", True)
                        for topic, config in (*discovery_payloads(), *diagnostic_payloads()):
                            publish(topic, json.dumps(config, ensure_ascii=False), True)
                    except Exception:
                        need_discovery.set()
                        raise
                    announced = False
                data = link.measure()
                if not online.is_set() or need_discovery.is_set():
                    raise ConnectionError("MQTT verbinding gewijzigd tijdens meting")
                if not announced:
                    publish(BASE + "/availability", "online", True)
                publish(BASE + "/state", json.dumps(data, ensure_ascii=False))
                if not announced:
                    LOG.info("Geldige DUCO meting; HA sensoren online")
                    announced = True
                # Publish telemetry first; optional diagnostics must not hold it up.
                if time.monotonic() >= next_diag:
                    diag = link.diagnostics()
                    next_diag = time.monotonic() + (DIAGNOSTIC_INTERVAL if len(diag) == 4 else 120)
                payload = {key: diag.get(key, "unknown") for key in
                           ("firmware", "board", "core_status", "read_commands")}
                payload.update(serial_retries=link.retries, failed_cycles=link.failed_cycles)
                publish(BASE + "/diagnostics", json.dumps(payload, ensure_ascii=False))
            except Exception as e:
                LOG.warning("Meetcyclus overgeslagen: %s", e)
                announced = False
                if online.is_set():
                    try:
                        publish(BASE + "/availability", "offline", True)
                    except Exception:
                        pass
            STOP.wait(max(5, 30 - (time.monotonic() - start)))
    finally:
        link.close()
        if online.is_set():
            try:
                publish(BASE + "/availability", "offline", True)
            except Exception:
                pass
        client.disconnect()
        client.loop_stop()

if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as f:
        cfg = json.load(f)
    if len(sys.argv) > 2 and sys.argv[2] == "--preflight":
        preflight(cfg)
    else:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: STOP.set())
        run(cfg)
