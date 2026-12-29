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
SENSOR = "SensorCtrlParaGet"

def journal_key(journal):
    return "fan" if journal["schema"] == 1 else journal["key"]

def group_field(key):
    return (FAN, LIMIT) if key == "fan" else (SENSOR, gw.SERVICE_SETPOINTS[key][1])

def with_setting(groups, key, value):
    out = copy.deepcopy(groups)
    group, label = group_field(key)
    out[group][label] = value
    return out

def setting_value(groups, key):
    group, label = group_field(key)
    return groups[group][label]

def service_target_text(key, value):
    return str(value) if key == "fan" else str(value // gw.SERVICE_SETPOINTS[key][5])

def setting_command(key, value):
    if key == "fan":
        require(type(value) is int and 1 <= value <= MAX_COMMISSION_LIMIT, "Invalid fan target")
        return f"FanParaSet 1 {value}"
    index, _, _, _, _, factor, _ = gw.SERVICE_SETPOINTS[key]
    # Restore may require the actual original value, including fractional RH.
    # Absolute raw bounds also constrain backups. A new target uses narrower policy.
    require(type(value) is int and (0 <= value <= 10000 if key == "humidity" else 300 <= value <= 2000),
            "Original service value outside supported recovery bounds")
    return f"SensorCtrlParaSet {index} {value}"

def validate_sensor_change(key, original, target):
    require(key in gw.SERVICE_SETPOINTS and type(original) is int and type(target) is int,
            "Unsupported service setting")
    _, _, _, _, _, factor, delta = gw.SERVICE_SETPOINTS[key]
    setting_command(key, original)
    require(target % factor == 0 and
            gw.service_raw_value(key, str(target//factor)) == target and
            0 < abs(target-original) <= delta*factor, "Service proposal outside supported incremental policy")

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

# Exact, observed DATAMNGR layout of Silent 14033.5.4.0, BMB-BASIC 2V3.
# DataSave is global, not an indexed SNSR CTRL save. These checks are a
# compatibility gate, not a byte-for-byte backup of all nonvolatile data.
DATA_LAYOUT = (
    (0, "BOARD", 0, 12, 4, "no"),
    (1, "RF DLL", 12, 55, 2, "yes"),
    (2, "RF NL", 2, 76, 1, "no"),
    (3, "SNSR CTRL", 9, 44, 5, "yes"),
    (4, "VENTCTRL", 41, 168, 5, "yes"),
    (5, "DEVPARA", 43, 324, 5, "no"),
    (6, "FAN CALIB", 42, 20, 1, "yes"),
    (7, "FAN CTRL", 44, 10, 5, "yes"),
)

def parse_storage_info(raw):
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    require(len(lines) == 13 and lines[0].lower() == "datainfo" and
            lines[1] == "[DATAMNGR] INFO (sw14033 - v1 - OK)" and
            [v.strip() for v in lines[2].split("|")] ==
            ["idx", "name", "mid", "size", "ver", "l2d", "state"] and
            lines[-2] == "Use: 8/8" and lines[-1] == ">",
            "Unsupported or incomplete DATAMNGR layout")
    rows = []
    for line in lines[3:-2]:
        fields = [v.strip() for v in line.split("|")]
        require(len(fields) == 7 and fields[-1] == "OK" and
                all(re.fullmatch(r"[0-9]+", fields[i]) for i in (0, 2, 3, 4)),
                "DATAMNGR module not healthy")
        rows.append((int(fields[0]), fields[1], int(fields[2]), int(fields[3]),
                     int(fields[4]), fields[5]))
    require(tuple(rows) == DATA_LAYOUT, "DATAMNGR layout differs from verified board")

def check_storage(link):
    # This read is deliberately local-only, never a gateway/MQTT command.
    for attempt in range(3):
        try:
            raw = gw.exchange(link.open(), "DataInfo")
        except (OSError, ValueError):
            link.close()
            if attempt == 2:
                raise RuntimeError("DataInfo: unreliable read") from None
            gw.STOP.wait(1)
            continue
        parse_storage_info(raw)
        print("DataInfo: 8/8 expected modules OK; SNSR CTRL present")
        return

def done_reply(link, command):
    # No generic user-entered serial commands. Caller selects a narrow
    # allowlisted form. Never retry a write if its reply was lost.
    sensor_write = re.fullmatch(r"SensorCtrlParaSet (0|14) (0|[1-9][0-9]{0,4})", command)
    sensor_ok = (sensor_write and
                 (int(sensor_write[2]) <= 10000 if sensor_write[1] == "0"
                  else 300 <= int(sensor_write[2]) <= 2000))
    require(re.fullmatch(r"FanParaSet 1 (?:[1-8][0-9]|9[0-8]|[1-9])", command)
            or sensor_ok or command in ("NodeSaveData 1", "DataSave"), "Write outside commissioning allowlist")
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
    if command in ("NodeSaveData 1", "DataSave"):
        body = [line for line in body
                if not re.fullmatch(r"\[datamngr\] save - crc 0x[0-9a-f]{1,8}", line)]
    require(body == ["done"], f"{command}: acknowledgement uncertain; inspect before recovery")
    print(f"{command}: acknowledged", flush=True)

def write_verify(link, current, expected, before_save, key="fan"):
    target = setting_value(expected, key)
    require(with_setting(current, key, target) == expected, "Other settings differ")
    check_idle(link)
    if key != "fan":
        check_storage(link)
    if current != expected:
        try:
            done_reply(link, setting_command(key, target))
        except (RuntimeError, OSError, ValueError):
            print("Write acknowledgement uncertain. No resend or save. Run --inspect; use --finish only if TARGET MATCH.")
            raise
    require(stable_groups(link) == expected, "Unexpected readback: no explicit save")
    check_idle(link)
    if key != "fan":
        check_storage(link)
    before_save()
    done_reply(link, "NodeSaveData 1" if key == "fan" else "DataSave")
    require(stable_groups(link) == expected, "Post-save readback differs")
    check_idle(link)
    if key != "fan":
        check_storage(link)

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
    require(journal["schema"] in (1, 2) and journal["identity"] == identity,
            "Journal version or physical board mismatch")
    validate_groups(journal["before"])
    key = journal_key(journal)
    target = journal["target"]
    if journal["schema"] == 1:
        original = journal["before"][FAN][LIMIT]
        require(type(target) is int and 1 <= original < target <= MAX_COMMISSION_LIMIT and target - original <= 10,
                "Invalid saved target")
    else:
        require(key in gw.SERVICE_SETPOINTS, "Unknown service setting")
        validate_sensor_change(key, setting_value(journal["before"], key), target)

def run(link, directory, action, target=None, confirm=input, proposal_path=gw.SERVICE_PROPOSAL_PATH):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(not directory.is_symlink() and (directory.stat().st_mode & 0o077) == 0,
            "Commissioning directory not private")
    pending = directory / PENDING
    fingerprint = inspect_box(link)
    groups = stable_groups(link)
    current = groups[FAN][LIMIT]
    print(f"MAX HIGH LEVEL: {current}% | MAX FAN OUT: {groups[FAN]['MAX FAN OUT']}%")
    print("45 parameters twice read; AUTO/no override/core status checked.")
    print(f"HUM SETPOINT: {groups[SENSOR]['HUM SETPOINT']/100:g}% | CO2 SETPOINT: {groups[SENSOR]['CO2 SETPOINT']} ppm")
    key = "fan"
    if action == "inspect":
        print("Pending recovery:", pending.exists())
        if pending.is_file():
            journal = json.loads(pending.read_text())
            validate_journal(journal, fingerprint)
            key = journal_key(journal)
            expected = with_setting(journal["before"], key, journal["target"])
            print("Pending parameter:", group_field(key)[1])
            status = ("TARGET MATCH" if groups == expected else
                      "BASELINE MATCH" if groups == journal["before"] else "MISMATCH")
            print("Pending comparison:", status)
        gw.save_service_snapshot(groups)
        return
    if action == "accept-baseline":
        require(pending.is_file(), "No pending transaction")
        journal = json.loads(pending.read_text())
        validate_journal(journal, fingerprint)
        key = journal_key(journal)
        expected = journal["before"]
        require(groups == expected, "Not BASELINE MATCH; no changes made")
        phrase = "POWER CYCLE BASELINE"
        print("Confirm actual DUCO power interruption after the last write/save attempt.")
        require(confirm(f"Type {phrase}: ").strip() == phrase, "Cancelled")
        inspect_box(link, fingerprint)
        require(stable_groups(link) == expected, "Baseline changed")
        check_idle(link)
        require(json.loads(pending.read_text()) == journal, "Journal changed")
        if key != "fan":
            check_storage(link)
        record = dict(journal, persistence_evidence="Operator confirmed power cycle; original 45 parameters verified; boot counter inconclusive")
        name = archive(directory, record, "restored", expected)
        gw.save_service_snapshot(expected)
        if key != "fan":
            clear_matching_proposal(proposal_path, journal)
        print(f"BASELINE confirmed | Archive: {name}")
        print("No DUCO write commands sent.")
        return
    if action == "accept":
        require(pending.is_file(), "No pending transaction")
        journal = json.loads(pending.read_text())
        validate_journal(journal, fingerprint)
        target = journal["target"]
        key = journal_key(journal)
        failed_restore = key != "fan" and journal.get("operation") == "restore"
        require(failed_restore or journal.get("save_intent_target") == target,
                "No recorded save attempt for this target; inspect and use --finish first")
        expected = with_setting(journal["before"], key, target)
        if failed_restore:
            print("Original requested target remains active; this closes a FAILED restore, not a successful restore.")
        require(groups == expected, "Unexpected readback")
        label = service_target_text(key, target)
        phrase = f"POWER CYCLE {label}" if key == "fan" else f"POWER CYCLE {key.upper()} {label}"
        print("Confirm actual DUCO power interruption AFTER the last write/save attempt.")
        require(confirm(f"Type {phrase}: ").strip() == phrase, "Cancelled")
        inspect_box(link, fingerprint)
        require(stable_groups(link) == expected, "Settings changed")
        require(json.loads(pending.read_text()) == journal, "Journal changed")
        check_idle(link)
        if key != "fan":
            check_storage(link)
        journal = dict(journal, persistence_evidence="Operator confirmed power cycle after last write/save attempt; 45 settings verified; boot counter inconclusive")
        if failed_restore:
            journal = dict(journal, restore_failed=True, operation="apply")
        name = archive(directory, journal, "applied", expected)
        gw.save_service_snapshot(expected)
        print(f"Accepted {group_field(key)[1]} {service_target_text(key, target)} | Archive: {name}")
        if key != "fan":
            clear_matching_proposal(proposal_path, journal)
        print("No DUCO write commands sent.")
        return
    if action == "finish":
        require(pending.is_file(), "No pending transaction")
        journal = json.loads(pending.read_text())
        validate_journal(journal, fingerprint)
        target = journal["target"]
        key = journal_key(journal)
        if key != "fan":
            require("save_intent_target" not in journal,
                    "Save already attempted; no repeat. Power-cycle, inspect, then accept matching target/baseline.")
            if journal.get("operation") == "restore":
                target = setting_value(journal["before"], key)
        expected = with_setting(journal["before"], key, target)
        require(groups == expected, "Unexpected readback: no save")
        phrase = f"SAVE {target}" if key == "fan" else f"SAVE {key.upper()} {service_target_text(key, target)}"
    elif action == "apply-proposal":
        require(not pending.exists(), "Pending write: use --inspect then --restore")
        proposal = gw.read_service_proposal(proposal_path)
        require(proposal["identity"] == fingerprint and proposal["baseline"] == gw.inventory_digest(groups),
                "Proposal belongs to another or changed inventory; clear and request again")
        key, target = proposal["key"], proposal["target"]
        original = setting_value(groups, key)
        validate_sensor_change(key, original, target)
        journal = {"schema":2, "identity":fingerprint, "before":groups, "key":key,
                   "target":target, "proposal":proposal, "started_at":now(),
                   "operation":"apply", "storage_route":"DataSave"}
        expected = with_setting(groups, key, target)
        phrase = f"SET {key.upper()} {service_target_text(key, target)}"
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
        key = journal_key(journal)
        require(groups in (expected, with_setting(expected, key, journal["target"])),
                "Other or unexpected settings changed: stop, inspect manually")
        target = setting_value(expected, key)
        if key != "fan":
            require(groups != expected, "Original baseline already matches. If pending, power-cycle and use --accept-baseline; no save needed.")
            require(journal.get("operation") != "restore",
                    "Restore already attempted; no repeat. Inspect after power-cycle and accept matching target/baseline.")
            journal = dict(journal, operation="restore", storage_route="DataSave")
            # Deliberately discard the old application intent only when
            # starting a distinct, locally confirmed restore transaction.
            journal.pop("save_intent_target", None)
            journal.pop("save_intent_at", None)
            journal.pop("save_command", None)
        phrase = f"RESTORE {target}" if key == "fan" else f"RESTORE {key.upper()} {target} RAW"
    if action == "finish":
        print(f"Target {group_field(key)[1]} {service_target_text(key, target)} already verified. Only explicit save, no parameter write.")
    else:
        print(f"Only {group_field(key)[1]}: {setting_value(groups,key)} -> {target} (raw). Explicit nonvolatile save follows verified readback.")
    print("Remain at the box; do not disconnect USB or power. This is not a measured airflow calibration.")
    require(confirm(f"Type {phrase} to continue: ").strip() == phrase, "Cancelled; no write")
    if key != "fan":
        print("Experimental DataSave saves the board's data globally, not only SNSR CTRL.")
        print("45 parameters and 8 module descriptors are checked; other unsaved board data is NOT backed up.")
        print("Proceed only if no other service/configuration changes are awaiting save.")
        require(confirm("Type DATASAVE ALL to authorize one global save: ").strip() == "DATASAVE ALL",
                "Cancelled; no write")
    # Re-check all preconditions after the operator has answered.
    inspect_box(link, fingerprint)
    require(stable_groups(link) == groups, "Settings changed while awaiting confirmation")
    if action == "apply-proposal":
        require(gw.read_service_proposal(proposal_path) == proposal, "Proposal changed while awaiting confirmation")
    def replace_pending(record):
        temp = directory / (".pending-save-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
        save_new(temp, record)
        os.replace(temp, pending)
        sync_dir(directory)
    if key != "fan":
        check_storage(link)
    if not pending.exists():
        save_new(pending, journal)
    elif key != "fan" and action == "restore":
        replace_pending(journal)
    def mark_save_intent():
        nonlocal journal
        journal = dict(journal, save_intent_target=target, save_intent_at=now(),
                       save_command="NodeSaveData 1" if key == "fan" else "DataSave")
        # Record intent before the serial write. This is not an acknowledgement.
        replace_pending(journal)
    write_verify(link, groups, expected, mark_save_intent, key)
    if key != "fan":
        # A Done and matching RAM readback do not establish persistent storage.
        journal = dict(journal, save_acknowledged=True, post_save_readback=True)
        replace_pending(journal)
        gw.save_service_snapshot(expected)
        print("DataSave acknowledged; 45 parameters match. Pending until actual DUCO power cycle.")
        print("After power-cycle run --inspect, then --accept for TARGET MATCH or --accept-baseline for BASELINE MATCH.")
        return
    name = archive(directory, journal, "applied" if action in ("set", "finish", "apply-proposal") else "restored", expected)
    gw.save_service_snapshot(expected)
    if key != "fan":
        clear_matching_proposal(proposal_path, journal)
    print(f"Readback verified: {group_field(key)[1]} {target} (raw); all other 44 observed parameters unchanged.")
    print(f"Save acknowledged; archive: {directory / name}. Persistence across box power cycle not yet verified.")

def clear_matching_proposal(path, journal):
    path = Path(path)
    try:
        if path.is_file() and not path.is_symlink() and json.loads(path.read_text()) == journal.get("proposal"):
            path.unlink()
            sync_dir(path.parent)
    except (OSError, ValueError):
        print("Proposal cleanup incomplete; clear from HA. No new firmware write.")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    opts = parser.add_mutually_exclusive_group(required=True)
    opts.add_argument("--inspect", action="store_true")
    opts.add_argument("--set", type=int)
    opts.add_argument("--restore", action="store_true")
    opts.add_argument("--finish", action="store_true")
    opts.add_argument("--accept", action="store_true")
    opts.add_argument("--accept-baseline", action="store_true")
    opts.add_argument("--apply-proposal", action="store_true")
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
        run(link, DIRECTORY, "inspect" if args.inspect else "accept-baseline" if args.accept_baseline else "accept" if args.accept else "finish" if args.finish else "restore" if args.restore else "apply-proposal" if args.apply_proposal else "set", args.set)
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
