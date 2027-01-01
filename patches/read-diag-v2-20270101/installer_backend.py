#!/usr/bin/env python3
"""Exact-source installer for one complete, bounded DUCO diagnostic patch.

No gateway import, serial open, MQTT publish, configuration edit, or firmware
command is performed here. Only explicit apply/rollback stops and starts the
existing systemd unit. Existing gateway shutdown/recovery semantics remain.
"""
import argparse
import ast
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import tempfile
import time

PATCH_ID = "duco-read-diag-20270101-2"
BASE_SHA = "65dcd019fd80d939c7f1a45549c2d110847303a182857a3fb3b22a49615653dd"
SERVICE = "duco-gateway.service"
READY = "Geldige DUCO meting; HA sensoren online"
DIAG_READY = "DUCO_READ_DIAG_V2_ACTIVE patch=duco-read-diag-20270101-2"
MAX_WINDOW = 24 * 60 * 60
MAX_REPORT_BYTES = 2 * 1024 * 1024
REPORT_PROPERTIES = ("ActiveState", "SubState", "Result", "NRestarts",
                     "ExecMainStatus", "MainPID", "InvocationID",
                     "ActiveEnterTimestamp", "ActiveEnterTimestampMonotonic")
REPORT_MESSAGE = re.compile(
    r"^(?:(?:INFO|WARNING|ERROR) )?(?:DUCO_READ_|Serial read retry:|"
    r"Optional DUCO diagnostic unavailable:|Manual profile inventory incomplete:|"
    r"Read-only service inventory (?:incomplete|archived)|Control ready:|"
    r"Control verification delayed:|Gateway cycle:|Meetcyclus overgeslagen:|"
    r"Geldige DUCO meting; HA sensoren online)")
KERNEL_MESSAGE = re.compile(
    r"under.?voltage|over.?current|cp210|ttyUSB|usb.*(?:reset|disconnect|error)", re.I)
LOG_PREFIX = r"^(?:(?:INFO|WARNING|ERROR) )?"
V2_JOURNAL_GREP = LOG_PREFIX + r"DUCO_READ_DIAG_V2(?: |_)"
LEGACY_JOURNAL_GREP = LOG_PREFIX + (
    r"(?:DUCO_READ_(?:SCHEDULE|DIAG(?: |$))|Serial read retry:|"
    r"Optional DUCO diagnostic unavailable:|Manual profile inventory incomplete:|"
    r"Read-only service inventory (?:incomplete|archived)|Control ready:|"
    r"Control verification delayed:|Gateway cycle:|Meetcyclus overgeslagen:)")


def safe_message(value, limit=2048):
    """Keep useful event text, excluding identifiers and terminal controls."""
    if not isinstance(value, str):
        return ""
    value = value.encode("utf-8", errors="replace").decode("utf-8")
    value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)
    value = "".join(c for c in value if c >= " " or c == "\t")
    value = re.sub(r"\bRS\d{6,}\b", "[board-serial-redacted]", value)
    value = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", "[address-redacted]", value)
    value = re.sub(r"(?:https?|mqtts?)://[^\s\"']+", "[url-redacted]", value)
    return value[:limit]


def _reject_json_constant(value):
    raise ValueError("Invalid JSON constant")


def v2_event(message):
    match = re.fullmatch(r"(?:(?:INFO|WARNING|ERROR) )?DUCO_READ_DIAG_V2 (.+)", message)
    if not match:
        return None
    try:
        if len(message.encode("utf-8")) > 8192 + 8:
            return None
        value = json.loads(match.group(1), parse_constant=_reject_json_constant)
    except (ValueError, TypeError, UnicodeError):
        return None
    if not isinstance(value, dict) or value.get("patch") != PATCH_ID:
        return None
    return value


def journal_priority(record):
    value = v2_event(record["message"])
    if value is None:
        return 0
    return 2 if value.get("event") in {"read_failure", "operation_failure", "comparison"} else 1


def safe_journal_records(records, predicate=REPORT_MESSAGE):
    out = []
    for item in records[-1000:]:
        if not isinstance(item, dict):
            continue
        message = item.get("MESSAGE")
        if not isinstance(message, str) or not predicate.search(message):
            continue
        if "DUCO_READ_DIAG_V2 " in message:
            if v2_event(message) is not None:
                # Preserve the complete valid bounded own JSON event, including
                # context/ring/tail. The helper owns its safe field allowlists.
                entry = {"message": message}
            else:
                entry = {"message": "DUCO_READ_DIAG_V2 [omitted: invalid event, patch or size]",
                         "message_omitted": True}
        else:
            entry = {"message": safe_message(message)}
            if len(message) > 2048:
                entry["message_truncated"] = True
        # Native journal timing only: never copy its machine/boot/user fields.
        for original, name in (("__REALTIME_TIMESTAMP", "realtime_us"),
                               ("__MONOTONIC_TIMESTAMP", "monotonic_us")):
            value = item.get(original)
            if isinstance(value, str) and value.isdigit() and len(value) <= 24:
                entry[name] = value
        out.append(entry)
    return out


class Refused(RuntimeError):
    pass


@dataclass(frozen=True)
class Paths:
    source: Path = Path("/opt/duco-gateway/gateway.py")
    state: Path = Path("/var/lib/duco-gateway")
    activation: Path = Path("/run/duco-read-diag-20270101-v2.json")

    @property
    def backup(self):
        return self.source.parent / ".read-diag-20270101-v2"

    @property
    def lock(self):
        return self.state / "commissioning.lock"

    @property
    def guards(self):
        return [self.state / "owned-boost.json",
                self.state / "commissioning/pending.json",
                self.state / "service-proposal.json",
                self.state / "live-setpoints.json"]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def lexists(path):
    return os.path.lexists(path)


class Systemd:
    def _run(self, *args, timeout=70, allow_empty_journal=False):
        try:
            result = subprocess.run(args, check=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as err:
            raise Refused("systemd-opdracht time-out; uitkomst eerst controleren") from err
        except subprocess.CalledProcessError as err:
            if (allow_empty_journal and args[0] == "journalctl" and err.returncode == 1
                    and not (err.stdout or "").strip() and not (err.stderr or "").strip()):
                return ""
            raise Refused("systemd-opdracht niet bevestigd") from err
        except OSError as err:
            raise Refused("systemd-opdracht niet bevestigd") from err
        return result.stdout.strip()

    def property(self, field):
        return self._run("systemctl", "show", SERVICE, "--property=" + field, "--value")

    def state(self):
        value = self.property("ActiveState")
        if value not in {"active", "activating", "deactivating", "inactive", "failed", "reloading"}:
            raise Refused("Onbekende servicestatus; geen wijziging veilig te bevestigen")
        return value

    def user(self):
        return self.property("User")

    def invocation(self):
        return self.property("InvocationID")

    def stop(self):
        self._run("systemctl", "stop", SERVICE)

    def start(self):
        self._run("systemctl", "start", SERVICE)

    def fresh_reading(self, invocation, require_diag=False):
        # Session-scoped existing journal only; no device query.
        out = self._run("journalctl", "_SYSTEMD_INVOCATION_ID=" + invocation,
                        "--no-pager", "--quiet", "-o", "cat", "-n", "200", timeout=10,
                        allow_empty_journal=True)
        lines = set(out.splitlines())
        ready = bool(lines & {READY, "INFO " + READY})
        diag = bool(lines & {DIAG_READY, "INFO " + DIAG_READY})
        return ready and (not require_diag or diag)

    def report_properties(self):
        result = {}
        for field in REPORT_PROPERTIES:
            try:
                result[field] = safe_message(self.property(field), 256)
            except Exception:
                result[field] = None
        return result

    def journal_records(self, invocation):
        if not re.fullmatch(r"[0-9a-f]{32}", invocation or "") or invocation == "0" * 32:
            raise Refused("Geen geldige huidige service-uitvoering voor loguitlezing")
        selection = "_SYSTEMD_INVOCATION_ID=" + invocation
        # Filter before journalctl's tail. Otherwise >1000 normal INFO rows in
        # a day could erase the complete bounded v2 diagnostic event window.
        own = self._json_journal(selection, "--grep=" + V2_JOURNAL_GREP, "-n", "1000")
        legacy = self._json_journal(selection, "--grep=" + LEGACY_JOURNAL_GREP, "-n", "1000")
        normal = self._json_journal(selection, "--grep=" + LOG_PREFIX + re.escape(READY) + "$",
                                    "-n", "10")
        own = [row for row in own if isinstance(row.get("MESSAGE"), str)][-1000:]
        normal_budget = min(10, 1000 - len(own))
        normal = ([row for row in normal if isinstance(row.get("MESSAGE"), str)][-normal_budget:]
                  if normal_budget else [])
        remaining = max(0, 1000 - len(own) - len(normal))
        legacy = legacy[-remaining:] if remaining else []
        # Keep all bounded own events, ten latest normal readings and the most
        # recent remaining legacy context. Never read a second service session.
        merged, seen = [], set()
        for row in own + normal + legacy:
            message = row.get("MESSAGE")
            if not isinstance(message, str):
                continue
            key = (str(row.get("__REALTIME_TIMESTAMP")),
                   str(row.get("__MONOTONIC_TIMESTAMP")), message)
            if key not in seen:
                seen.add(key)
                merged.append(row)
        def timestamp(row):
            value = row.get("__MONOTONIC_TIMESTAMP", row.get("__REALTIME_TIMESTAMP", "0"))
            return int(value) if isinstance(value, str) and value.isdigit() and len(value) <= 24 else 0
        return sorted(merged, key=timestamp)[:1000]

    def _json_journal(self, *selection):
        out = self._run("journalctl", *selection, "--no-pager", "--quiet", "-o", "json",
                        "--output-fields=__REALTIME_TIMESTAMP,__MONOTONIC_TIMESTAMP,MESSAGE",
                        timeout=15, allow_empty_journal=True)
        records = []
        # Retain no more than the selected last 1000 entries, never other fields.
        for line in out.splitlines()[-1000:]:
            try:
                record = json.loads(line)
                if isinstance(record, dict):
                    records.append(record)
            except (ValueError, TypeError):
                continue
        return records

    def host_diagnostics(self):
        result = {"unsupported": []}
        commands = {
            "date_iso": ("date", "-Is"),
            "clock": ("timedatectl", "show", "--no-pager", "--property=Timezone",
                      "--property=NTPSynchronized", "--property=LocalRTC"),
            "throttled": ("vcgencmd", "get_throttled"),
        }
        for name, args in commands.items():
            try:
                result[name] = safe_message(self._run(*args, timeout=5), 1024)
            except Exception:
                result["unsupported"].append(name)
        try:
            records = self._json_journal("-k", "-b", "-n", "300", "--utc")
            result["kernel_events"] = safe_journal_records(records, KERNEL_MESSAGE)[-50:]
        except Exception:
            result["unsupported"].append("kernel_events")
        return result


class Installer:
    def __init__(self, manifest, paths=None, systemd=None, *, owner_uid=0,
                 require_root=True, account=None, wall=time.time, owner_gid=0,
                 monotonic=time.monotonic, sleep=time.sleep):
        self.m = manifest
        self.p = paths or Paths()
        self.s = systemd or Systemd()
        self.owner_uid = owner_uid
        self.owner_gid = owner_gid
        self.require_root = require_root
        self.account = account or pwd.getpwnam
        self.wall, self.monotonic, self.sleep = wall, monotonic, sleep
        self.meta = None
        self.created_activation = None
        self._validate_manifest()

    def _validate_manifest(self):
        if (not isinstance(self.m, dict) or self.m.get("base_sha") != BASE_SHA
                or self.m.get("patch_id", PATCH_ID) != PATCH_ID
                or not isinstance(self.m.get("patched_sha"), str)
                or len(self.m["patched_sha"]) != 64
                or any(c not in "0123456789abcdef" for c in self.m["patched_sha"])
                or not isinstance(self.m.get("replacements"), list)
                or not self.m["replacements"]):
            raise Refused("Onjuist of onvolledig patchmanifest")
        for item in self.m["replacements"]:
            if (not isinstance(item, dict) or set(item) != {"before", "after"}
                    or not isinstance(item["before"], str) or not item["before"]
                    or not isinstance(item["after"], str) or item["before"] == item["after"]):
                raise Refused("Onjuiste patchvervanging")

    def _safe_dir(self, path, allowed_owners=None):
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (allowed_owners or {self.owner_uid})
                or info.st_mode & 0o022):
            raise Refused("Onveilige map: " + str(path))
        return info

    def _safe_file(self, path, *, allowed_owners=None):
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (allowed_owners or {self.owner_uid})
                or info.st_mode & 0o022):
            raise Refused("Onveilig bestand: " + str(path))
        return info

    def _source(self):
        self._safe_dir(self.p.source.parent)
        info = self._safe_file(self.p.source)
        data = self.p.source.read_bytes()
        return data, info

    def _guard_clear(self):
        bad = [str(p) for p in self.p.guards if lexists(p)]
        if bad:
            raise Refused("Actieve of onzekere eigen actie/servicetransactie; niets vervangen: " + ", ".join(bad))

    def _service_account(self):
        name = self.s.user()
        if not name or name == "root":
            raise Refused("Bestaand niet-root serviceaccount niet bevestigd")
        try:
            value = self.account(name)
        except KeyError as err:
            raise Refused("Serviceaccount niet gevonden") from err
        return value

    def _candidate(self, base):
        if sha(base) != BASE_SHA:
            raise Refused("Bron is niet de exact bevestigde 1.1.6 met uitleesrustpatch")
        text = base.decode("utf-8")
        for item in self.m["replacements"]:
            if text.count(item["before"]) != 1:
                raise Refused("Patchanker is gewijzigd of niet uniek")
            text = text.replace(item["before"], item["after"], 1)
        candidate = text.encode("utf-8")
        if sha(candidate) != self.m["patched_sha"]:
            raise Refused("Patchresultaat heeft een afwijkende hash")
        # Parse AND compile only. Never import or execute the gateway.
        ast.parse(text, filename="gateway.py")
        compile(text, "gateway.py", "exec", dont_inherit=True)
        return candidate

    def _backup_read(self):
        self._safe_dir(self.p.backup)
        source = self.p.backup / "gateway.py"
        record = self.p.backup / "manifest.json"
        self._safe_file(source)
        self._safe_file(record)
        base = source.read_bytes()
        meta = json.loads(record.read_text(encoding="utf-8"))
        if (sha(base) != BASE_SHA or meta.get("patch_id") != PATCH_ID
                or meta.get("base_sha") != BASE_SHA
                or meta.get("patched_sha") != self.m["patched_sha"]
                or not isinstance(meta.get("source_meta"), dict)):
            raise Refused("Herstelkopie of bijbehorend manifest komt niet overeen")
        m = meta["source_meta"]
        if (set(m) != {"uid", "gid", "mode"} or m["uid"] != self.owner_uid
                or any(type(m[k]) is not int or m[k] < 0 for k in m)
                or m["mode"] & 0o022 or not 0 <= m["mode"] <= 0o777):
            raise Refused("Herstelmetadata ongeldig")
        activation = meta.get("activation")
        if activation is not None and not self._valid_activation(activation):
            raise Refused("Herstelmetadata voor diagnoseactivatie ongeldig")
        self.meta = meta
        return base, m

    def _atomic(self, path, data, uid, gid, mode):
        fd, tmp = tempfile.mkstemp(prefix=".duco-read-diag-v2-", dir=str(path.parent))
        try:
            os.fchmod(fd, mode)
            os.fchown(fd, uid, gid)
            with os.fdopen(fd, "wb") as stream:
                fd = -1
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if fd >= 0:
                os.close(fd)
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _backup_write(self, base, info):
        if lexists(self.p.backup):
            self._backup_read()
            return
        self.p.backup.mkdir(mode=0o700)
        os.chown(self.p.backup, self.owner_uid, info.st_gid)
        record = {"patch_id": PATCH_ID, "base_sha": BASE_SHA,
                  "patched_sha": self.m["patched_sha"], "created_at": self.wall(),
                  "source_meta": {"uid": info.st_uid, "gid": info.st_gid,
                                  "mode": stat.S_IMODE(info.st_mode)}}
        self._atomic(self.p.backup / "gateway.py", base, self.owner_uid, info.st_gid, 0o600)
        self._atomic(self.p.backup / "manifest.json",
                     json.dumps(record, sort_keys=True).encode("utf-8"), self.owner_uid, info.st_gid, 0o600)

    @staticmethod
    def _valid_activation(value):
        return (isinstance(value, dict) and set(value) == {"patch_id", "expires_at"}
                and value.get("patch_id") == PATCH_ID
                and type(value.get("expires_at")) in (int, float)
                and math.isfinite(value["expires_at"]))

    def _activation_read(self):
        if not lexists(self.p.activation):
            return None
        self._safe_dir(self.p.activation.parent)
        fd = os.open(self.p.activation, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != self.owner_uid
                    or stat.S_IMODE(info.st_mode) != 0o644 or info.st_gid != self.owner_gid
                    or not 1 <= info.st_size <= 512):
                raise Refused("Diagnoseactivatie heeft onveilige metadata; niet wijzigen")
            raw = os.read(fd, 513)
            if len(raw) != info.st_size:
                raise Refused("Diagnoseactivatie veranderde tijdens uitlezen")
            value = json.loads(raw.decode("ascii"))
        finally:
            os.close(fd)
        if not self._valid_activation(value):
            raise Refused("Andere of ongeldige diagnoseactivatie; niet wijzigen")
        return value

    def _activation_create(self):
        self._safe_dir(self.p.activation.parent)
        now = self.wall()
        if type(now) not in (int, float) or not math.isfinite(now):
            raise Refused("Systeemklok niet geldig voor een begrensde diagnose")
        value = {"patch_id": PATCH_ID, "expires_at": now + MAX_WINDOW}
        raw = json.dumps(value, sort_keys=True).encode("ascii")
        # Exclusive create, never replace an existing opt-in, even in a race.
        fd = os.open(self.p.activation, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                     os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
        created_info = os.fstat(fd)
        try:
            os.fchown(fd, self.owner_uid, self.owner_gid)
            os.fchmod(fd, 0o644)
            with os.fdopen(fd, "wb") as stream:
                fd = -1
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            self.created_activation = value
            directory = os.open(self.p.activation.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            self.meta["activation"] = value
            record = self.p.backup / "manifest.json"
            self._atomic(record, json.dumps(self.meta, sort_keys=True).encode("utf-8"),
                         self.owner_uid, record.stat().st_gid, 0o600)
        except Exception:
            # Remove only the inode we exclusively created, never a replacement.
            if lexists(self.p.activation):
                current = self.p.activation.lstat()
                if (current.st_dev, current.st_ino) == (created_info.st_dev, created_info.st_ino):
                    self.p.activation.unlink()
            self.created_activation = None
            raise
        finally:
            if fd >= 0:
                os.close(fd)
        return value["expires_at"]

    def _activation_remove(self, expected):
        if not lexists(self.p.activation):
            return
        if not expected or self._activation_read() != expected:
            raise Refused("Diagnoseactivatie is niet de exact eigen activatie; behouden")
        self.p.activation.unlink()
        directory = os.open(self.p.activation.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _activation_summary(self):
        try:
            value = self._activation_read()
        except Exception:
            return {"status": "unconfirmed", "present": lexists(self.p.activation)}
        if value is None:
            return {"status": "absent", "present": False}
        remaining = value["expires_at"] - self.wall()
        return {"status": "within_window" if 0 < remaining <= MAX_WINDOW else "expired_or_invalid_clock",
                "present": True, "expires_at": value["expires_at"],
                "window_seconds": MAX_WINDOW}

    @contextmanager
    def _lock(self, account):
        self._safe_dir(self.p.state, {self.owner_uid, account.pw_uid})
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        if not lexists(self.p.lock):
            # Creation is explicit apply/rollback only; preserve service-account access.
            try:
                fd = os.open(self.p.lock, flags | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                fd = None
            if fd is not None:
                os.fchown(fd, account.pw_uid, account.pw_gid)
        else:
            fd = None
        if fd is None:
            self._safe_file(self.p.lock, allowed_owners={self.owner_uid, account.pw_uid})
            fd = os.open(self.p.lock, flags)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as err:
                raise Refused("Commissioning/servicewijziging bezig; niet stoppen") from err
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def check(self):
        data, _ = self._source()
        account = self._service_account()
        self._safe_dir(self.p.state, {self.owner_uid, account.pw_uid})
        self._guard_clear()
        digest = sha(data)
        if digest == BASE_SHA:
            self._candidate(data)
            if lexists(self.p.activation):
                raise Refused("Nieuwe diagnoseactivatie bestaat al; geen eerste apply of verlenging")
            status = "ready"
        elif digest == self.m["patched_sha"]:
            self._backup_read()
            status = "already_applied"
        else:
            raise Refused("Onbekende bronhash; geen wijziging")
        return {"status": status, "source_sha": digest, "service": self.s.state(),
                "patch_id": PATCH_ID, "read_only": True,
                "activation": self._activation_summary()}

    def report(self):
        """Existing files/journal only; no lock, config read or device operation."""
        result = {"status": "report", "read_only": True, "patch_id": PATCH_ID,
                  "observed_at_unix": self.wall(), "unsupported": [],
                  "activation": self._activation_summary(),
                  "state_flags": {p.name: lexists(p) for p in self.p.guards}}
        result["state_flags"].update(control_enabled=lexists(self.p.source.parent / "control-enabled"),
                                     commissioning_lock=lexists(self.p.lock))
        try:
            data, _ = self._source()
            result["source_sha_actual"] = sha(data)
        except Exception:
            result["unsupported"].append("source_sha_actual")
        try:
            raw = self.s.report_properties()
            properties = {k: safe_message(v, 256) if isinstance(v, str) else None
                          for k, v in raw.items() if k in REPORT_PROPERTIES}
            result["service"] = properties
            invocation = properties.get("InvocationID")
            result["invocation_id"] = invocation
            if not re.fullmatch(r"[0-9a-f]{32}", invocation or "") or invocation == "0" * 32:
                raise Refused("Huidige uitvoering niet bevestigd")
            result["journal"] = safe_journal_records(self.s.journal_records(invocation))
            # Detect a natural restart while reading; do not silently mix sessions.
            result["invocation_still_current"] = self.s.invocation() == invocation
        except Exception:
            result["unsupported"].append("current_invocation_journal")
        try:
            host = self.s.host_diagnostics()
            result["host"] = {key: host[key] for key in
                              ("date_iso", "clock", "throttled", "kernel_events") if key in host}
            result["unsupported"].extend("host." + name for name in host.get("unsupported", [])
                                         if name in {"date_iso", "clock", "throttled", "kernel_events"})
        except Exception:
            result["unsupported"].append("host_diagnostics")
        # Bound the final JSON including escaping and metadata, not merely log bytes.
        records = result.get("journal", [])
        omitted_messages = sum(bool(record.get("message_omitted")) for record in records)
        truncated_messages = sum(bool(record.get("message_truncated")) for record in records)
        excess = len(json.dumps(result, ensure_ascii=False).encode("utf-8")) - (MAX_REPORT_BYTES - 256)
        removed = set()
        dropped_v2 = 0
        # A single size calculation plus deterministic priority pruning; avoid
        # repeatedly serializing a multi-MiB journal for every dropped record.
        for index in sorted(range(len(records)), key=lambda i: (journal_priority(records[i]), i)):
            if excess <= 0:
                break
            excess -= len(json.dumps(records[index], ensure_ascii=False).encode("utf-8")) + 2
            dropped_v2 += v2_event(records[index]["message"]) is not None
            removed.add(index)
        if removed:
            result["journal"] = [record for i, record in enumerate(records) if i not in removed]
        if excess > 0:
            result.pop("host", None)
            result["unsupported"].append("host_report_size")
        result["journal_entries_dropped_for_size"] = len(removed)
        result["v2_events_dropped_for_size"] = dropped_v2
        result["journal_messages_omitted"] = omitted_messages
        result["legacy_messages_truncated"] = truncated_messages
        result["report_truncated"] = bool(removed) or excess > 0 or bool(omitted_messages or truncated_messages)
        return result

    def _require_root(self):
        if self.require_root and os.geteuid() != 0:
            raise Refused("Voer apply/rollback via sudo uit")

    def _safe_state(self):
        try:
            return self.s.state()
        except Exception:
            return "unknown"

    def _wait_ready(self, old_invocation, require_diag=False):
        end = self.monotonic() + 90
        while self.monotonic() < end:
            state = self.s.state()
            if state in {"inactive", "failed"}:
                raise Refused("Service niet actief na starten")
            invocation = self.s.invocation()
            if (state == "active" and re.fullmatch(r"[0-9a-f]{32}", invocation or "")
                    and invocation != "0" * 32 and invocation != old_invocation
                    and self.s.fresh_reading(invocation, require_diag=require_diag)):
                return invocation
            self.sleep(1)
        raise Refused("Nog geen nieuwe geldige meting/actieve nieuwe diagnose bevestigd binnen90s")

    def _recover_before_start(self, expected, base, meta):
        """For a pre-start failure only; restore then one normal existing start."""
        if self._safe_state() not in {"inactive", "failed"}:
            return "uncertain: bron en service ongemoeid; geen dubbele start"
        data, _ = self._source()
        if sha(data) != expected:
            return "uncertain: bron intussen gewijzigd; niet overschreven"
        if expected != BASE_SHA:
            self._atomic(self.p.source, base, meta["uid"], meta["gid"], meta["mode"])
        if self.created_activation is not None:
            try:
                self._activation_remove(self.created_activation)
            except Exception:
                return "originele bron hersteld; activatie intussen gewijzigd; geen extra start"
        try:
            self.s.start()
        except Exception:
            return "originele bron behouden/hersteld; bestaande start niet bevestigd; controleer systemctl status"
        return "originele bron behouden/hersteld en één bestaande start aangevraagd"

    def _resume_exact_source(self, expected):
        """Resume an unchanged known source after an aborted rollback, once."""
        if self._safe_state() not in {"inactive", "failed"}:
            return "servicestatus onzeker/actief; geen extra start"
        try:
            data, _ = self._source()
        except Exception:
            return "bron niet veilig uitleesbaar; geen extra start"
        if expected not in {BASE_SHA, self.m["patched_sha"]} or sha(data) != expected:
            return "bron intussen gewijzigd; niet overschreven of gestart"
        try:
            self.s.start()
        except Exception:
            return "bestaande start niet bevestigd; niet herhaald"
        return "bekende bron behouden en één bestaande start aangevraagd"

    def apply(self):
        self._require_root()
        account = self._service_account()
        with self._lock(account):
            initial = self.check()
            if initial["status"] == "already_applied":
                return {**initial, "read_only": False, "changed": False,
                        "note": "Bestaande patch en absolute deadline behouden; geen herstart of heractivatie"}
            if initial["service"] != "active":
                raise Refused("Apply vereist een actieve bestaande service")
            base, info = self._source()
            candidate = self._candidate(base)
            self._backup_write(base, info)
            base, meta = self._backup_read()
            self._guard_clear()
            old_invocation = self.s.invocation()
            try:
                self.s.stop()
            except Exception as err:
                # The command may have timed out after stopping. Do not retry stop.
                state = self._safe_state()
                if state in {"inactive", "failed"}:
                    outcome = self._recover_before_start(BASE_SHA, base, meta)
                else:
                    outcome = "bron ongewijzigd; stopuitkomst onzeker/actief; geen extra start"
                raise Refused("Stop niet bevestigd: " + outcome) from err
            if self._safe_state() not in {"inactive", "failed"}:
                raise Refused("Stop niet als gestopt bevestigd; bron ongewijzigd")
            expected = BASE_SHA
            try:
                self._guard_clear()
                actual, _ = self._source()
                if sha(actual) != BASE_SHA:
                    raise Refused("Bron tijdens stop gewijzigd")
                self._atomic(self.p.source, candidate, meta["uid"], meta["gid"], meta["mode"])
                expected = self.m["patched_sha"]
                expires_at = self._activation_create()
                self._guard_clear()
            except Exception as err:
                outcome = self._recover_before_start(expected, base, meta)
                raise Refused("Installatie niet voltooid: " + outcome) from err
            try:
                self.s.start()
                invocation = self._wait_ready(old_invocation, require_diag=True)
                actual, _ = self._source()
                actual_sha = sha(actual)
                if actual_sha != self.m["patched_sha"]:
                    raise Refused("Bron na starten gewijzigd; actieve uitvoering niet als kandidaat bevestigd")
                if self._activation_read() != self.created_activation:
                    raise Refused("Diagnoseactivatie na starten gewijzigd; absolute deadline niet bevestigd")
                if self.s.invocation() != invocation:
                    raise Refused("Uitvoering na validatie gewijzigd; geen nieuwe start")
            except Exception as err:
                state = self._safe_state()
                if state in {"inactive", "failed"}:
                    actual, _ = self._source()
                    if sha(actual) == self.m["patched_sha"]:
                        self._atomic(self.p.source, base, meta["uid"], meta["gid"], meta["mode"])
                        self._activation_remove(self.created_activation)
                        outcome = "originele bron hersteld; service gestopt; geen tweede start uitgevoerd"
                    else:
                        outcome = "bron gewijzigd; niets overschreven; geen tweede start"
                else:
                    outcome = "patch behouden; service actief of uitkomst onzeker; geen herstel/start herhaald"
                raise Refused("Nieuwe uitvoering niet bevestigd: " + outcome) from err
            return {"status": "applied", "changed": True, "patch_id": PATCH_ID,
                    "source_sha": actual_sha, "source_sha_actual": actual_sha,
                    "expires_at": expires_at, "window_seconds": MAX_WINDOW,
                    "invocation_id": invocation, "fresh_measurement": True,
                    "backup": str(self.p.backup / "gateway.py")}

    def rollback(self):
        self._require_root()
        account = self._service_account()
        with self._lock(account):
            self._guard_clear()
            current, _ = self._source()
            base, meta = self._backup_read()
            expected_activation = self.meta.get("activation")
            if lexists(self.p.activation) and self._activation_read() != expected_activation:
                raise Refused("Rollback bewaart een andere/gewijzigde diagnoseactivatie")
            digest = sha(current)
            if digest == BASE_SHA:
                self._activation_remove(expected_activation)
                return {"status": "already_rolled_back", "changed": False,
                        "note": "Originele bron behouden; service niet gestart/herstart"}
            if digest != self.m["patched_sha"]:
                raise Refused("Rollback weigert een gewijzigde bron te overschrijven")
            prior = self.s.state()
            if prior not in {"active", "inactive", "failed"}:
                raise Refused("Rollback vereist een stabiele servicestatus")
            old_invocation = self.s.invocation()
            if prior == "active":
                try:
                    self.s.stop()
                except Exception as err:
                    outcome = self._resume_exact_source(self.m["patched_sha"])
                    raise Refused("Rollbackstop niet bevestigd; " + outcome) from err
            if self._safe_state() not in {"inactive", "failed"}:
                raise Refused("Rollbackstop onzeker; bron behouden")
            try:
                self._guard_clear()
                actual, _ = self._source()
                if sha(actual) != self.m["patched_sha"]:
                    raise Refused("Bron tijdens rollbackstop gewijzigd; niet overschreven")
                self._atomic(self.p.source, base, meta["uid"], meta["gid"], meta["mode"])
                self._activation_remove(expected_activation)
            except Exception as err:
                try:
                    actual, _ = self._source()
                    expected = sha(actual)
                except Exception:
                    expected = "unknown"
                outcome = self._resume_exact_source(expected)
                raise Refused("Rollback niet voltooid; " + outcome) from err
            try:
                self.s.start()
                invocation = self._wait_ready(old_invocation)
                actual, _ = self._source()
                if sha(actual) != BASE_SHA:
                    raise Refused("Bron na rollbackstart gewijzigd")
            except Exception as err:
                raise Refused("Originele bron teruggezet; start niet bevestigd; geen herhaalde start") from err
            return {"status": "rolled_back", "changed": True, "source_sha": BASE_SHA,
                    "invocation_id": invocation, "fresh_measurement": True}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--apply", action="store_true")
    modes.add_argument("--rollback", action="store_true")
    modes.add_argument("--report", action="store_true")
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        installer = Installer(manifest)
        result = (installer.apply() if args.apply else installer.rollback() if args.rollback
                  else installer.report() if args.report else installer.check())
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except Exception as err:
        # Never dump config, environment, subprocess output, or arbitrary tracebacks.
        message = str(err) if isinstance(err, Refused) else type(err).__name__
        print(json.dumps({"status": "refused", "error": message}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
