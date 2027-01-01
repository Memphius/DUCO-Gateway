#!/usr/bin/env python3
"""Exact-source installer for one DUCO read-schedule patch.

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
import os
from pathlib import Path
import pwd
import stat
import subprocess
import tempfile
import time

PATCH_ID = "duco-read-spread-20270101-1"
BASE_SHA = "0db300d5f2d752dfccee2e8a776042629322425f2f46f315eaae09294865818e"
SERVICE = "duco-gateway.service"
READY = "Geldige DUCO meting; HA sensoren online"
SCHEDULE_READY = "DUCO_READ_SCHEDULE patch=duco-read-spread-20270101-1"


class Refused(RuntimeError):
    pass


@dataclass(frozen=True)
class Paths:
    source: Path = Path("/opt/duco-gateway/gateway.py")
    state: Path = Path("/var/lib/duco-gateway")

    @property
    def backup(self):
        return self.source.parent / ".read-spread-20270101"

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
    def _run(self, *args, timeout=70):
        try:
            result = subprocess.run(args, check=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as err:
            raise Refused("systemd-opdracht time-out; uitkomst eerst controleren") from err
        except (OSError, subprocess.CalledProcessError) as err:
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

    def fresh_reading(self, invocation, require_schedule=False):
        # Session-scoped existing journal only; no device query.
        out = self._run("journalctl", "_SYSTEMD_INVOCATION_ID=" + invocation,
                        "--no-pager", "-o", "cat", "-n", "200", timeout=10)
        return READY in out and (not require_schedule or SCHEDULE_READY in out)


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
            raise Refused("Bron is niet de exact bevestigde 1.1.6 met diagnosepatch")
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
        return base, m

    def _atomic(self, path, data, uid, gid, mode):
        fd, tmp = tempfile.mkstemp(prefix=".duco-read-spread-", dir=str(path.parent))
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
            status = "ready"
        elif digest == self.m["patched_sha"]:
            self._backup_read()
            status = "already_applied"
        else:
            raise Refused("Onbekende bronhash; geen wijziging")
        return {"status": status, "source_sha": digest, "service": self.s.state(),
                "patch_id": PATCH_ID, "read_only": True}

    def _require_root(self):
        if self.require_root and os.geteuid() != 0:
            raise Refused("Voer apply/rollback via sudo uit")

    def _safe_state(self):
        try:
            return self.s.state()
        except Exception:
            return "unknown"

    def _wait_ready(self, old_invocation, require_schedule=False):
        end = self.monotonic() + 90
        while self.monotonic() < end:
            state = self.s.state()
            if state in {"inactive", "failed"}:
                raise Refused("Service niet actief na starten")
            invocation = self.s.invocation()
            if (state == "active" and len(invocation) == 32
                    and invocation != "0" * 32 and invocation != old_invocation
                    and self.s.fresh_reading(invocation, require_schedule=require_schedule)):
                return invocation
            self.sleep(1)
        raise Refused("Nog geen nieuwe geldige meting/nieuwe leesplanning bevestigd binnen90s")

    def _recover_before_start(self, expected, base, meta):
        """For a pre-start failure only; restore then one normal existing start."""
        if self._safe_state() not in {"inactive", "failed"}:
            return "uncertain: bron en service ongemoeid; geen dubbele start"
        data, _ = self._source()
        if sha(data) != expected:
            return "uncertain: bron intussen gewijzigd; niet overschreven"
        if expected != BASE_SHA:
            self._atomic(self.p.source, base, meta["uid"], meta["gid"], meta["mode"])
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
                        "note": "Bestaande patch behouden; service niet herstart; oude diagnoseactivatie ongemoeid"}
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
            except Exception as err:
                outcome = self._recover_before_start(expected, base, meta)
                raise Refused("Installatie niet voltooid: " + outcome) from err
            try:
                self.s.start()
                invocation = self._wait_ready(old_invocation, require_schedule=True)
            except Exception as err:
                state = self._safe_state()
                if state in {"inactive", "failed"}:
                    actual, _ = self._source()
                    if sha(actual) == self.m["patched_sha"]:
                        self._atomic(self.p.source, base, meta["uid"], meta["gid"], meta["mode"])
                        outcome = "originele bron hersteld; service gestopt; geen tweede start uitgevoerd"
                    else:
                        outcome = "bron gewijzigd; niets overschreven; geen tweede start"
                else:
                    outcome = "patch behouden; service actief of uitkomst onzeker; geen herstel/start herhaald"
                raise Refused("Nieuwe uitvoering niet bevestigd: " + outcome) from err
            return {"status": "applied", "changed": True, "patch_id": PATCH_ID,
                    "source_sha": self.m["patched_sha"],
                    "invocation_id": invocation, "fresh_measurement": True,
                    "backup": str(self.p.backup / "gateway.py")}

    def rollback(self):
        self._require_root()
        account = self._service_account()
        with self._lock(account):
            self._guard_clear()
            current, _ = self._source()
            base, meta = self._backup_read()
            digest = sha(current)
            if digest == BASE_SHA:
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
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        installer = Installer(manifest)
        result = installer.apply() if args.apply else installer.rollback() if args.rollback else installer.check()
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except Exception as err:
        # Never dump config, environment, subprocess output, or arbitrary tracebacks.
        message = str(err) if isinstance(err, Refused) else type(err).__name__
        print(json.dumps({"status": "refused", "error": message}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
