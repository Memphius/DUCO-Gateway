#!/usr/bin/env python3
"""Local supervised commissioning; never invoked by MQTT."""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from datetime import datetime, timezone

import gateway as gw

DIRECTORY = Path("/var/lib/duco-gateway/commissioning")
PENDING = "pending.json"
FAN = "FanParaGet"
LIMIT = "MAX HIGH LEVEL"
MAX_COMMISSION_LIMIT = 98
SERVICE = "duco-gateway.service"

def require(condition, message):
    if not condition:
        raise RuntimeError(message)

def sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def save_new(path, payload):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump(payload, file, sort_keys=True, indent=2)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())
    sync_dir(path.parent)

def now():
    return datetime.now(timezone.utc).isoformat()

def with_limit(groups, value):
    out = copy.deepcopy(groups)
    out[FAN][LIMIT] = value
    return out

def validate_groups(groups):
    require(set(groups) == set(gw.SERVICE_LABELS), "Incomplete saved parameter groups")
    for key, labels in gw.SERVICE_LABELS.items():
        require(set(groups[key]) == set(labels), "Unexpected saved parameter labels")
        require(all(type(v) is int for v in groups[key].values()), "Non-integer saved value")

def retry_read(link, command, parse=lambda raw: raw):
    for attempt in range(1, 4):
        try:
            result = parse(gw.read_command(link.open(), command))
            print(f"{command}: OK", flush=True)
            return result
        except (OSError, ValueError, KeyError) as exc:
            print(f"{command}: {attempt}/3 - {type(exc).__name__}", flush=True)
            link.close()
            if attempt == 3:
                raise RuntimeError(f"{command}: unreliable read") from None
            gw.STOP.wait(1)


def inspect_box(link, identity=None):
    fw = gw.parse_diagnostic("SwVersion", retry_read(link, "SwVersion"))
    raw = retry_read(link, "BoardInfo")
    board = gw.parse_diagnostic("BoardInfo", raw)
    require(fw == {"firmware": "14033.5.4.0"} and
            board == {"board": "DUCO BMB-BASIC 2V3"}, "Unsupported board/firmware")
    serials = re.findall(r"^\s*Serial\s*:\s*([A-Za-z0-9_-]+)\s*$", raw.replace("\r", "\n"), re.M)
    require(len(serials) == 1, "Board identity unavailable")
    boot = re.findall(r"(?m)^[ \t]*BootCnt[ \t]*:[ \t]*(\d+)[ \t]*$", raw.replace("\r", "\n"))
    print("BootCnt:", boot[0] if len(boot) == 1 else "unknown")
    fingerprint = hashlib.sha256(serials[0].encode("ascii")).hexdigest()
    require(identity is None or fingerprint == identity, "Different physical board")
    check_idle(link)
    return fingerprint

def check_idle(link):
    error = gw.parse_diagnostic("CoreGetError", retry_read(link, "CoreGetError"))
    require(error == {"core_status": "no_error"}, "Core reports error or uncertain status")
    box = retry_read(link, "Network", gw.parse_box)
    require(box["stat"].upper() == "AUTO" and int(box["ovrl"]) == 255 and
            int(box["cntdwn"]) == 0, "Not in AUTO without override/timer")

def read_groups(link):
    return {cmd: retry_read(link, cmd, lambda raw: gw.parse_service_parameters(cmd, raw))
            for cmd in gw.SERVICE_COMMANDS}

def stable_groups(link):
    a = read_groups(link)
    b = read_groups(link)
    require(a == b, "Two inventories differ; no reliable readback")
    return a

def done_reply(link, command):
    # No generic user-entered serial commands. Caller selects one of two
    # fixed forms. Never retry a write if its reply was lost.
    require(re.fullmatch(r"FanParaSet 1 (?:[1-8][0-9]|9[0-8]|[1-9])", command)
            or command == "NodeSaveData 1", "Write outside commissioning allowlist")
    # Slow pacing and longer response window only for service writes.
    # No resend: even an unacknowledged command may have changed the hardware.
    print(f"Sending {command} once", flush=True)
    try:
        reply = gw.exchange(link.open(), command, char_delay=0.012, timeout=15)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"{command}: uncertain acknowledgement ({type(exc).__name__}); inspect") from None
    body = [line.strip().lower() for line in reply.splitlines()
            if line.strip().lower() not in ("", ">", command.lower())]
    # Known asynchronous save log is allowed only alongside explicit Done,
    # never as a replacement for the exact command echo / acknowledgement.
    if command == "NodeSaveData 1":
        body = [line for line in body
                if not re.fullmatch(r"\[datamngr\] save - crc 0x[0-9a-f]{1,8}", line)]
    require(body == ["done"], f"{command}: acknowledgement uncertain; inspect before recovery")
    print(f"{command}: acknowledged", flush=True)

def write_verify(link, current, expected, before_save):
    target = expected[FAN][LIMIT]
    require(with_limit(current, target) == expected, "Other settings differ")
    check_idle(link)
    if current != expected:
        try:
            done_reply(link, f"FanParaSet 1 {target}")
        except (RuntimeError, OSError, ValueError):
            print("Write acknowledgement uncertain. No resend or save. Run --inspect; use --finish only if TARGET MATCH.")
            raise
    require(stable_groups(link) == expected, "Unexpected readback: no explicit save")
    check_idle(link)
    before_save()
    done_reply(link, "NodeSaveData 1")
    require(stable_groups(link) == expected, "Post-save readback differs")
    check_idle(link)

def history(directory):
    return sorted(directory.glob("transaction-*.json"))

def archive(directory, journal, result, after):
    payload = dict(journal, completed_at=now(), result=result, after=after)
    name = datetime.now(timezone.utc).strftime("transaction-%Y%m%dT%H%M%S%fZ.json")
    save_new(directory / name, payload)
    (directory / PENDING).unlink()
    sync_dir(directory)
    return name

def validate_journal(journal, identity):
    require(journal["schema"] == 1 and journal["identity"] == identity,
            "Journal version or physical board mismatch")
    validate_groups(journal["before"])
    original = journal["before"][FAN][LIMIT]
    target = journal["target"]
    require(type(target) is int and 1 <= original < target <= MAX_COMMISSION_LIMIT and target - original <= 10,
            "Invalid saved target")

def run(link, directory, action, target=None, confirm=input):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(not directory.is_symlink() and (directory.stat().st_mode & 0o077) == 0,
            "Commissioning directory not private")
    pending = directory / PENDING
    fingerprint = inspect_box(link)
    groups = stable_groups(link)
    current = groups[FAN][LIMIT]
    print(f"MAX HIGH LEVEL: {current}% | MAX FAN OUT: {groups[FAN]['MAX FAN OUT']}%")
    print("45 parameters twice read; AUTO/no override/core status checked.")
    if action == "inspect":
        print("Pending recovery:", pending.exists())
        if pending.is_file():
            journal = json.loads(pending.read_text())
            validate_journal(journal, fingerprint)
            expected = with_limit(journal["before"], journal["target"])
            status = ("TARGET MATCH" if groups == expected else
                      "BASELINE MATCH" if groups == journal["before"] else "MISMATCH")
            print("Pending comparison:", status)
        gw.save_service_snapshot(groups)
        return
    if action == "accept":
        require(pending.is_file(), "No pending transaction")
        journal = json.loads(pending.read_text())
        validate_journal(journal, fingerprint)
        target = journal["target"]
        require(journal.get("save_intent_target") == target,
                "No recorded save attempt for this target; inspect and use --finish first")
        expected = with_limit(journal["before"], target)
        require(groups == expected, "Unexpected readback")
        print("Confirm actual DUCO power interruption AFTER the save attempt.")
        require(confirm(f"Type POWER CYCLE {target}: ").strip() ==
                f"POWER CYCLE {target}", "Cancelled")
        inspect_box(link, fingerprint)
        require(stable_groups(link) == expected, "Settings changed")
        require(json.loads(pending.read_text()) == journal, "Journal changed")
        journal = dict(journal, persistence_evidence="Operator confirmed power cycle after save attempt; 45 settings verified; boot counter inconclusive")
        name = archive(directory, journal, "applied", expected)
        gw.save_service_snapshot(expected)
        print(f"Accepted {target}% | Archive: {name}")
        print("No DUCO write commands sent.")
        return
    if action == "finish":
        require(pending.is_file(), "No pending transaction")
        journal = json.loads(pending.read_text())
        validate_journal(journal, fingerprint)
        target = journal["target"]
        expected = with_limit(journal["before"], target)
        require(groups == expected, "Unexpected readback: no save")
        phrase = f"SAVE {target}"
    elif action == "set":
        require(not pending.exists(), "Pending write: use --inspect then --restore")
        require(type(target) is int and 1 <= current < target <= MAX_COMMISSION_LIMIT and target-current <= 10,
                "Allowed: increase by at most 10 percentage points, to max 98%")
        require(groups[FAN]["MAX FAN OUT"] >= target, "MAX FAN OUT lower than requested limit")
        if target > 80:
            print("Above 80%: confirm permitted installation limit and measured airflow before proceeding.")
            require(confirm("Type AIRFLOW VERIFIED only after physical verification: ").strip() == "AIRFLOW VERIFIED",
                    "High commissioning requires physical verification")
        if target > 90:
            require(current >= 90, "Complete the 90% commissioning stage first")
            require(confirm("Type HIGH LIMIT VERIFIED after qualified measured verification: ").strip() ==
                    "HIGH LIMIT VERIFIED", "Final high stage requires additional physical verification")
        journal = {"schema": 1, "identity": fingerprint, "before": groups,
                   "target": target, "started_at": now()}
        expected = with_limit(groups, target)
        phrase = f"SET {target}"
    else:
        if pending.exists():
            journal = json.loads(pending.read_text())
        else:
            records = [json.loads(p.read_text()) for p in history(directory)]
            restored = {r["started_at"] for r in records if r.get("result") == "restored"}
            remaining = [r for r in records if r.get("result") == "applied"
                         and r["started_at"] not in restored]
            require(bool(remaining), "No unrestored commissioning backup found")
            journal = remaining[-1]
        validate_journal(journal, fingerprint)
        expected = journal["before"]
        require(groups in (expected, with_limit(expected, journal["target"])),
                "Other or unexpected settings changed: stop, inspect manually")
        target = expected[FAN][LIMIT]
        phrase = f"RESTORE {target}"
    if action == "finish":
        print(f"Target {target}% already verified. Only explicit save, no FanParaSet.")
    else:
        print(f"Only FanParaSet parameter 1: {current}% -> {target}%. Explicit nonvolatile save follows verified readback.")
    print("Remain at the box; do not disconnect USB or power. This is not a measured airflow calibration.")
    require(confirm(f"Type {phrase} to continue: ").strip() == phrase, "Cancelled; no write")
    # Re-check all preconditions after the operator has answered.
    inspect_box(link, fingerprint)
    require(stable_groups(link) == groups, "Settings changed while awaiting confirmation")
    if not pending.exists():
        save_new(pending, journal)
    def mark_save_intent():
        nonlocal journal
        journal = dict(journal, save_intent_target=target, save_intent_at=now())
        # Record intent before the serial write. This is not an acknowledgement.
        temp = directory / (".pending-save-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
        save_new(temp, journal)
        os.replace(temp, pending)
        sync_dir(directory)
    write_verify(link, groups, expected, mark_save_intent)
    name = archive(directory, journal, "applied" if action in ("set", "finish") else "restored", expected)
    gw.save_service_snapshot(expected)
    print(f"Readback verified: {target}%; all other 44 observed parameters unchanged.")
    print(f"Save acknowledged; archive: {directory / name}. Persistence across box power cycle not yet verified.")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    opts = parser.add_mutually_exclusive_group(required=True)
    opts.add_argument("--inspect", action="store_true")
    opts.add_argument("--set", type=int)
    opts.add_argument("--restore", action="store_true")
    opts.add_argument("--finish", action="store_true")
    opts.add_argument("--accept", action="store_true")
    args = parser.parse_args()
    require(os.geteuid() != 0, "Run as service account")
    require(not gw.CONTROL_FLAG.exists() and not gw.MARKER_PATH.exists(),
            "Disable control and confirm owned override released")
    state = subprocess.run(["systemctl", "show", "-p", "ActiveState", "--value", SERVICE],
                           check=True, capture_output=True, text=True).stdout.strip()
    require(state == "inactive", "Stop gateway using commission.sh before serial access")
    cfg = json.loads(Path("/opt/duco-gateway/config.json").read_text())
    link = gw.SerialLink(cfg["serial"])
    try:
        run(link, DIRECTORY, "inspect" if args.inspect else "accept" if args.accept else "finish" if args.finish else "restore" if args.restore else "set", args.set)
    finally:
        link.close()

if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:
        # Never include raw serial response, credentials or board serial.
        print("STOP:", str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__)
        if (DIRECTORY / PENDING).exists():
            print("Pending transaction retained. Write may already have taken effect. Do not enable boost. Inspect and restore locally.")
        sys.exit(1)
