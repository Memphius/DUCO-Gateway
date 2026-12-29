# DUCO Gateway (Raspberry Pi)

**v0.2.0 — experimental, read-only; hardware validation of this version pending.** An independent Python bridge for
a DucoBox Silent and Home Assistant via local MQTT. This is not an official DUCO
product. No Internet or cloud service is needed during operation.

## Hardware and prerequisites

- Raspberry Pi Zero / Zero W / Zero WH or Linux with Python 3 and systemd.
- A compatible DUCO service USB cable (CP210x USB-UART), connected to the box.
- Python modules `pyserial` and `paho-mqtt` (on Debian/Raspberry Pi OS usually
  `python3-serial` and `python3-paho-mqtt`; install them before isolating the Pi).
- An MQTT broker reachable on the LAN, with authentication and write access to
  `duco/gateway/#` and `homeassistant/sensor/duco_gateway/#`.
- The installing account must be in the `dialout` group and have sudo rights.

Only **one gateway instance per MQTT broker** is supported in this release.
The USB port must not be in use by another application.

## Installation

Download this repository or clone it on an Internet-connected computer, and copy
the files to the Pi if the Pi is isolated. From its terminal, run:

```sh
bash install.sh
```

The installer asks for a local broker IPv4 address, port and MQTT credentials;
it validates dependencies, serial reads and authentication before installing
the systemd service. Password input is hidden. Credentials are stored in a
restricted local configuration file, never in the Git repository. The systemd
service starts automatically after a reboot.

An existing service is not overwritten by the installer.

## Upgrade from 0.1.x

Copy the new repository to a separate directory on the Pi, then run:

```sh
bash upgrade.sh
```

The upgrade stops only the gateway, runs a preflight with the existing
configuration, backs up the old Python file, and starts the new code. If a
validated measurement is not published within the bounded startup check,
the old code is restored and restarted. MQTT settings, systemd unit,
serial path, discovery identifiers and all existing entity IDs stay intact.
The old systemd description may still show v0.1.x; check the MQTT device
software version for the actual running release. No Internet or new packages
are required on the Pi.

To check the active service:

```sh
systemctl status duco-gateway.service
sudo journalctl -u duco-gateway.service -n 30 --no-pager
```

## Home Assistant

When the MQTT integration is configured, discovery creates a device with eight
sensors: relative humidity, temperature, actual and filtered fan RPM, requested
ventilation percentage, humidity demand, ventilation mode and remaining
manual-mode countdown. The gateway publishes fresh readings about every 30 seconds. Six additional
diagnostic entities show firmware, board type, core status, detected read
commands, serial retry count and failed measurement cycles (counters since
process start). Optional firmware diagnostics are refreshed at most every
15 minutes on success; missing diagnostics are shown as unknown and retried
after two minutes. No hardware identifiers are published.

- MQTT discovery configuration and availability are retained; measurements are not.
- MQTT reconnect and USB read failure handling are automatic. The serial
  connection stays open and one failed cycle is retried with a reopened UART.
  Only after both attempts fail is telemetry marked offline. No stale reading
  is republished as a new measurement.
- The bridge publishes measurements only; no hardware serial numbers or raw diagnostic logs are published.
- The bridge sends **only** the four allowlisted measurement commands plus four read-only diagnostic commands, never
  configuration, reset, override or ventilation-control commands.
- The original ventilation and humidity control remain independent of HA.

MQTT uses the configured local TCP listener, not TLS in this test build.
Use network segmentation and dedicated broker credentials. Do not forward
MQTT or SSH ports to the Internet.

## Compatibility and status

The parser was tested offline against observed responses from a Silent
BMB-BASIC 2V3, firmware 14033.5.4.0 (115200 8N1 with a 4 ms inter-character
delay). On 29 December 2026, the initial 0.3-second USB serial settle time
caused a first-command timeout on this board. Increasing it to 2 seconds
resolved the observed installation failure; the physical Raspberry Pi then
started the service and all eight Home Assistant MQTT sensors received valid
measurements, including subsequent updates. Automatic startup after a reboot, MQTT reconnection and valid serial
measurements were observed on 0.1.x. A subsequent intermittent incomplete
serial response and unavailable HA sensors show that long-term stability is
not yet proven. The v0.2.0 fix and WAN-disconnected operation require live
validation. Other models are not
claimed to be supported yet.
If required fields are missing or a reply is malformed, the gateway does not
publish guessed readings.

## Development

```sh
python3 -m unittest discover -s tests -v
bash -n install.sh
bash -n upgrade.sh
```

The unit tests use captured-format synthetic replies and require no hardware or
broker. The code is original. Technical references (no third-party code
included):

- [py-duco-mqtt](https://github.com/martenjacobs/py-duco-mqtt) (serial / MQTT approach)
- [Ventilation Web Tool protocol notes](https://github.com/arnemauer/ventilation-web-tool/blob/main/PROTOCOL.md)
- [Ducobox ESPEasy Plugin](https://github.com/arnemauer/Ducobox-ESPEasy-Plugin)

## Roadmap

- 0.2: supported-command detection, firmware and component diagnostics, bounded serial retry (implemented; live test pending).
- 0.3: investigate verified safe, temporary ventilation control. Do not assume
  that an undocumented serial override command works on every firmware.
- Later: optional control, updates and compatibility with other models.

Please report issues with firmware, board type, gateway version and a **redacted**
description of the failed step. Do not submit passwords, serial numbers, IP
addresses, raw unredacted logs or other personal data.
