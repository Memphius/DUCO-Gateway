"""Offline exact-source installer checks. No systemd, UART or MQTT is used."""
import copy
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import installer_backend as ib

HERE = Path(__file__).resolve().parent
REPOSITORY = Path(os.environ.get('DUCO_DIAG_REPOSITORY', str(HERE.parents[1])))
BASE_PATH = Path(os.environ.get('DUCO_DIAG_BASELINE', str(REPOSITORY / 'gateway.py')))
BASE = BASE_PATH.read_bytes()
MANIFEST_PATH = Path(os.environ.get('DUCO_DIAG_MANIFEST', str(HERE / 'build/build_manifest.json')))
MANIFEST = json.loads(MANIFEST_PATH.read_text())


class Clock:
    def __init__(self):
        self.t = 0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class FakeSystemd:
    def __init__(self):
        self.value = "active"
        self.generation = "a" * 32
        self.calls = []
        self.on_stop = None
        self.on_start = None
        self.on_read = None
        self.report_data = []
        self.report_reads = []
        self.host_data = {"date_iso": "2027-01-01T22:00:00+01:00", "unsupported": []}
        self.start_outcome = None
        self.stop_outcome = None
        self.ready = True
        self.diag = True
        self.new_invocation = True
        self.state_unknown = False
        self.ready_requirements = []

    def state(self):
        if self.state_unknown:
            raise RuntimeError("unknown")
        return self.value

    def user(self):
        return "duco-test"

    def invocation(self):
        return self.generation

    def stop(self):
        self.calls.append("stop")
        if self.stop_outcome == "active_error":
            raise RuntimeError("timeout")
        self.value = "inactive"
        if self.on_stop:
            self.on_stop()
        if self.stop_outcome == "inactive_error":
            raise RuntimeError("timeout after stopping")

    def start(self):
        self.calls.append("start")
        if self.start_outcome == "failed":
            self.value = "failed"
            raise RuntimeError("failed")
        if self.start_outcome == "unknown":
            self.state_unknown = True
            raise RuntimeError("unknown result")
        self.value = "active"
        if self.new_invocation:
            self.generation = "b" * 32
        if self.on_start:
            self.on_start()
        if self.start_outcome == "active_error":
            raise RuntimeError("timeout but active")

    def fresh_reading(self, invocation, require_diag=False):
        self.ready_requirements.append(require_diag)
        if self.on_read:
            self.on_read()
        return self.ready and (self.diag or not require_diag)

    def report_properties(self):
        return {"ActiveState": self.value, "InvocationID": self.generation,
                "NRestarts": "0", "Environment": "secret=do-not-export"}

    def journal_records(self, invocation):
        self.report_reads.append(invocation)
        return self.report_data

    def host_diagnostics(self):
        return self.host_data


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        install = root / "opt/duco-gateway"
        install.mkdir(parents=True, mode=0o750)
        state = root / "var/lib/duco-gateway"
        state.mkdir(parents=True, mode=0o700)
        run = root / "run"
        run.mkdir(mode=0o755)
        self.p = ib.Paths(install / "gateway.py", state,
                          run / "duco-read-diag-20270101-v2.json")
        self.activation = run / "duco-read-diag-20270101.json"
        self.activation.write_text('{"patch_id":"duco-read-diag-20270101-1","expires_at":10500}')
        self.activation.chmod(0o644)
        self.legacy_expected = self.legacy_snapshot()
        self.p.source.write_bytes(BASE)
        self.p.source.chmod(0o640)
        self.sys = FakeSystemd()
        self.clock = Clock()
        self.service_account = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
        self.ins = self.make()

    def tearDown(self):
        self.assertEqual(self.legacy_snapshot(), self.legacy_expected,
                         "Legacy diagnostic activation or its metadata changed")
        self.tmp.cleanup()

    def legacy_snapshot(self):
        if not self.activation.exists():
            return None
        info = self.activation.stat()
        return (self.activation.read_bytes(), info.st_mode, info.st_uid,
                info.st_gid, info.st_mtime_ns)

    def make(self, manifest=None):
        return ib.Installer(manifest or MANIFEST, self.p, self.sys,
                            owner_uid=os.getuid(), owner_gid=os.getgid(), require_root=False,
                            account=lambda name: self.service_account, wall=lambda: 10000,
                            monotonic=self.clock.now, sleep=self.clock.sleep)

    def file(self, path, text="{}"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o600)
        if path == self.activation:
            self.legacy_expected = self.legacy_snapshot()

    def snapshot(self):
        root = Path(self.tmp.name)
        return {str(p.relative_to(root)): (p.read_bytes(), stat.S_IMODE(p.stat().st_mode),
                                         p.stat().st_uid, p.stat().st_gid)
                for p in root.rglob("*") if p.is_file()}

    def apply(self):
        return self.ins.apply()

    def test_check_default_is_strictly_nonmutating(self):
        before = self.snapshot()
        self.assertEqual(self.ins.check()["status"], "ready")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.sys.calls, [])
        self.assertFalse(self.p.lock.exists())

    def test_apply_exact_source_one_stop_one_start_and_legacy_activation_preserved(self):
        result = self.apply()
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.sys.calls, ["stop", "start"])
        self.assertEqual(ib.sha(self.p.source.read_bytes()), MANIFEST["patched_sha"])
        self.assertEqual(self.p.source.stat().st_mode & 0o777, 0o640)
        self.assertEqual((self.p.backup / "gateway.py").read_bytes(), BASE)
        self.assertEqual(json.loads(self.activation.read_text())["expires_at"], 10500)
        self.assertEqual(self.activation.stat().st_mode & 0o777, 0o644)
        self.assertEqual(self.p.lock.stat().st_uid, os.getuid())
        self.assertTrue(all(self.sys.ready_requirements))

    def test_reapply_does_not_restart_or_extend_legacy_diagnostic_deadline(self):
        self.apply()
        activation = self.activation.read_bytes()
        self.sys.calls.clear()
        result = self.apply()
        self.assertEqual(result["status"], "already_applied")
        self.assertEqual(self.sys.calls, [])
        self.assertEqual(self.activation.read_bytes(), activation)

    def test_existing_unexpired_legacy_activation_not_extended(self):
        self.file(self.activation, json.dumps({"patch_id": ib.PATCH_ID, "expires_at": 10500}))
        self.apply()
        self.assertEqual(json.loads(self.activation.read_text())["expires_at"], 10500)

    def test_unknown_source_rejected_without_stop(self):
        self.p.source.write_bytes(BASE + b"# changed\n")
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(self.sys.calls, [])

    def test_plain_original_116_without_diagnostic_patch_is_rejected(self):
        plain = copy.deepcopy(MANIFEST)
        plain["base_sha"] = "e18d3de1ef23aa8490c298ac2a6cc701ec89c4cd571119327f11ea851c64a076"
        with self.assertRaises(ib.Refused):
            self.make(plain)
        self.assertEqual(self.sys.calls, [])

    def test_old_diagnostic_activation_is_not_read_by_any_mode(self):
        original_open = Path.open
        def guarded_open(path, *args, **kwargs):
            if path == self.activation:
                raise AssertionError("Legacy activation must not be accessed")
            return original_open(path, *args, **kwargs)
        with patch.object(Path, "open", guarded_open):
            self.ins.check()
            self.apply()
            self.sys.generation = "c" * 32
            self.ins.rollback()

    def test_absent_legacy_activation_is_not_created(self):
        self.activation.unlink()
        self.legacy_expected = None
        self.apply()
        self.sys.generation = "c" * 32
        self.ins.rollback()
        self.assertFalse(self.activation.exists())

    def test_foreign_legacy_activation_not_read_or_overwritten(self):
        self.file(self.activation, '{"patch_id":"foreign","expires_at":999999}')
        before = self.activation.read_bytes()
        self.apply()
        self.assertEqual(self.activation.read_bytes(), before)
        self.sys.generation = "c" * 32
        self.ins.rollback()
        self.assertEqual(self.activation.read_bytes(), before)

    def test_active_or_pending_journals_all_veto_before_stop(self):
        for path in self.p.guards:
            with self.subTest(path=path):
                self.file(path)
                with self.assertRaises(ib.Refused):
                    self.apply()
                path.unlink()
        self.assertEqual(self.sys.calls, [])

    def test_broken_symlink_marker_vetoes(self):
        self.p.guards[0].symlink_to(self.p.state / "missing")
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(self.sys.calls, [])

    def test_source_symlink_rejected(self):
        actual = self.p.source.with_name("other.py")
        self.p.source.rename(actual)
        self.p.source.symlink_to(actual)
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(self.sys.calls, [])

    def test_writable_source_directory_rejected(self):
        self.p.source.parent.chmod(0o770)
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(self.sys.calls, [])

    def test_existing_lock_metadata_is_preserved(self):
        self.file(self.p.lock)
        before = self.p.lock.stat()
        self.apply()
        after = self.p.lock.stat()
        self.assertEqual((before.st_uid, before.st_gid, before.st_mode),
                         (after.st_uid, after.st_gid, after.st_mode))

    def test_busy_commission_lock_rejected_without_stop(self):
        self.file(self.p.lock)
        with self.p.lock.open("rb") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(ib.Refused):
                self.apply()
        self.assertEqual(self.sys.calls, [])

    def test_new_owned_marker_during_stop_preserves_source_and_resumes_existing(self):
        self.sys.on_stop = lambda: self.file(self.p.guards[0])
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(self.p.source.read_bytes(), BASE)
        self.assertEqual(self.sys.calls, ["stop", "start"])
        self.assertTrue(self.p.guards[0].exists())

    def test_source_changed_during_stop_is_not_clobbered_or_started(self):
        self.sys.on_stop = lambda: self.p.source.write_bytes(b"external change")
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(self.p.source.read_bytes(), b"external change")
        self.assertEqual(self.sys.calls, ["stop"])

    def test_stop_error_while_active_does_not_replace_or_repeat(self):
        self.sys.stop_outcome = "active_error"
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(self.p.source.read_bytes(), BASE)
        self.assertEqual(self.sys.calls, ["stop"])

    def test_stop_error_but_confirmed_inactive_resumes_original_once(self):
        self.sys.stop_outcome = "inactive_error"
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(self.p.source.read_bytes(), BASE)
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_prestart_source_write_failure_restores_base_and_starts_once(self):
        original_atomic = self.ins._atomic
        def fail_candidate(path, data, *args):
            if path == self.p.source and ib.sha(data) == MANIFEST["patched_sha"]:
                raise OSError("disk")
            return original_atomic(path, data, *args)
        before = self.activation.read_bytes()
        with patch.object(self.ins, "_atomic", side_effect=fail_candidate):
            with self.assertRaises(ib.Refused):
                self.apply()
        self.assertEqual(self.p.source.read_bytes(), BASE)
        self.assertEqual(self.sys.calls, ["stop", "start"])
        self.assertEqual(self.activation.read_bytes(), before)

    def test_failed_start_restores_disk_source_but_does_not_start_twice(self):
        self.sys.start_outcome = "failed"
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(self.p.source.read_bytes(), BASE)
        self.assertTrue(self.activation.exists())
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_start_timeout_while_active_keeps_patch_and_never_restarts(self):
        self.sys.start_outcome = "active_error"
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(ib.sha(self.p.source.read_bytes()), MANIFEST["patched_sha"])
        self.assertTrue(self.activation.exists())
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_start_uncertain_keeps_patch_and_never_restarts(self):
        self.sys.start_outcome = "unknown"
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(ib.sha(self.p.source.read_bytes()), MANIFEST["patched_sha"])
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_active_without_diagnostic_marker_is_not_claimed_accepted(self):
        self.sys.diag = False
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(self.clock.t, 90)
        self.assertEqual(self.sys.calls, ["stop", "start"])
        self.assertEqual(ib.sha(self.p.source.read_bytes()), MANIFEST["patched_sha"])

    def test_old_invocation_never_accepts_old_measurement(self):
        self.sys.new_invocation = False
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(self.clock.t, 90)
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_rollback_restores_exact_source_and_does_not_require_diag_marker(self):
        self.apply()
        self.sys.calls.clear()
        self.sys.generation = "c" * 32
        self.sys.diag = False
        self.sys.ready_requirements.clear()
        result = self.ins.rollback()
        self.assertEqual(result["status"], "rolled_back")
        self.assertEqual(self.p.source.read_bytes(), BASE)
        self.assertTrue(self.activation.exists())
        self.assertEqual(self.p.source.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.sys.calls, ["stop", "start"])
        self.assertEqual(self.sys.ready_requirements, [False])

    def test_second_rollback_is_idempotent(self):
        self.apply()
        self.sys.generation = "c" * 32
        self.ins.rollback()
        self.sys.calls.clear()
        self.assertEqual(self.ins.rollback()["status"], "already_rolled_back")
        self.assertEqual(self.sys.calls, [])

    def test_new_owned_marker_during_rollback_stop_keeps_patch_and_resumes_once(self):
        self.apply()
        self.sys.calls.clear()
        activation = self.activation.read_bytes()
        self.sys.on_stop = lambda: self.file(self.p.guards[0])
        with self.assertRaises(ib.Refused):
            self.ins.rollback()
        self.assertEqual(ib.sha(self.p.source.read_bytes()), MANIFEST["patched_sha"])
        self.assertEqual(self.activation.read_bytes(), activation)
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_rollback_stop_timeout_but_inactive_resumes_unchanged_once(self):
        self.apply()
        self.sys.calls.clear()
        self.sys.stop_outcome = "inactive_error"
        with self.assertRaises(ib.Refused):
            self.ins.rollback()
        self.assertEqual(ib.sha(self.p.source.read_bytes()), MANIFEST["patched_sha"])
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_rollback_refuses_external_source_edit(self):
        self.apply()
        self.sys.calls.clear()
        self.p.source.write_bytes(self.p.source.read_bytes() + b"# user edit\n")
        with self.assertRaises(ib.Refused):
            self.ins.rollback()
        self.assertEqual(self.sys.calls, [])

    def test_corrupt_backup_prevents_rollback(self):
        self.apply()
        self.sys.calls.clear()
        (self.p.backup / "gateway.py").write_bytes(b"corrupt")
        with self.assertRaises(ib.Refused):
            self.ins.rollback()
        self.assertEqual(self.sys.calls, [])

    def test_manifest_cannot_select_another_base(self):
        bad = copy.deepcopy(MANIFEST)
        bad["base_sha"] = "0" * 64
        with self.assertRaises(ib.Refused):
            self.make(bad)

    def test_candidate_checks_actual_patch_result_hash(self):
        bad = copy.deepcopy(MANIFEST)
        bad["patched_sha"] = "0" * 64
        with self.assertRaises(ib.Refused):
            self.make(bad).check()
        self.assertEqual(self.sys.calls, [])

    def test_apply_creates_exact_24_hour_root_like_activation(self):
        result = self.apply()
        value = json.loads(self.p.activation.read_text())
        self.assertEqual(value, {"patch_id": ib.PATCH_ID, "expires_at": 96400})
        self.assertEqual(result["expires_at"], 96400)
        self.assertEqual(result["window_seconds"], 86400)
        info = self.p.activation.stat()
        self.assertEqual((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)),
                         (os.getuid(), os.getgid(), 0o644))
        self.assertEqual(result["source_sha_actual"], ib.sha(self.p.source.read_bytes()))
        record = json.loads((self.p.backup / "manifest.json").read_text())
        self.assertEqual(record["activation"], value)

    def test_first_apply_refuses_any_existing_v2_activation_before_stop(self):
        for text in ('{}', '{"patch_id":"foreign"}',
                     json.dumps({"patch_id": ib.PATCH_ID, "expires_at": 9999})):
            with self.subTest(text=text):
                self.file(self.p.activation, text)
                with self.assertRaises(ib.Refused):
                    self.apply()
                self.assertEqual(self.p.activation.read_text(), text)
                self.assertEqual(self.p.source.read_bytes(), BASE)
                self.assertEqual(self.sys.calls, [])
        self.assertFalse(self.p.backup.exists())

    def test_first_apply_refuses_broken_v2_activation_symlink(self):
        self.p.activation.symlink_to(self.p.activation.parent / "missing")
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(self.sys.calls, [])

    def test_apply_idempotence_keeps_expired_v2_deadline_and_inode(self):
        self.apply()
        before = self.p.activation.stat()
        raw = self.p.activation.read_bytes()
        self.ins.wall = lambda: 200000
        self.sys.calls.clear()
        result = self.apply()
        self.assertEqual(result["status"], "already_applied")
        self.assertEqual(result["activation"]["status"], "expired_or_invalid_clock")
        self.assertEqual(self.p.activation.read_bytes(), raw)
        after = self.p.activation.stat()
        self.assertEqual((before.st_ino, before.st_mtime_ns),
                         (after.st_ino, after.st_mtime_ns))
        self.assertEqual(self.sys.calls, [])

    def test_missing_v2_activation_is_not_recreated_by_idempotent_apply(self):
        self.apply()
        self.p.activation.unlink()
        self.sys.calls.clear()
        result = self.apply()
        self.assertEqual(result["activation"]["status"], "absent")
        self.assertFalse(self.p.activation.exists())
        self.assertEqual(self.sys.calls, [])

    def test_activation_create_race_preserves_foreign_file_and_recovers_base_once(self):
        original = self.ins._activation_create
        def race():
            self.file(self.p.activation, "foreign")
            return original()
        with patch.object(self.ins, "_activation_create", side_effect=race):
            with self.assertRaises(ib.Refused):
                self.apply()
        self.assertEqual(self.p.activation.read_text(), "foreign")
        self.assertEqual(self.p.source.read_bytes(), BASE)
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_failure_after_own_activation_removes_it_and_recovers_base_once(self):
        original = self.ins._activation_create
        def fail_after_create():
            original()
            raise OSError("after activation")
        with patch.object(self.ins, "_activation_create", side_effect=fail_after_create):
            with self.assertRaises(ib.Refused):
                self.apply()
        self.assertFalse(self.p.activation.exists())
        self.assertEqual(self.p.source.read_bytes(), BASE)
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_pending_action_after_activation_recovers_base_and_own_flag(self):
        original = self.ins._activation_create
        def pending_after_create():
            result = original()
            self.file(self.p.guards[-1])
            return result
        with patch.object(self.ins, "_activation_create", side_effect=pending_after_create):
            with self.assertRaises(ib.Refused):
                self.apply()
        self.assertFalse(self.p.activation.exists())
        self.assertTrue(self.p.guards[-1].exists())
        self.assertEqual(self.p.source.read_bytes(), BASE)
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_failed_start_removes_only_own_v2_activation(self):
        self.sys.start_outcome = "failed"
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertFalse(self.p.activation.exists())
        self.assertEqual(self.p.source.read_bytes(), BASE)
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_uncertain_start_preserves_v2_activation_and_patched_source(self):
        self.sys.start_outcome = "unknown"
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertTrue(self.p.activation.exists())
        self.assertEqual(ib.sha(self.p.source.read_bytes()), MANIFEST["patched_sha"])
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_actual_poststart_source_hash_race_cannot_claim_success(self):
        self.sys.on_read = lambda: self.p.source.write_bytes(b"external after start")
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(self.p.source.read_bytes(), b"external after start")
        self.assertEqual(self.sys.calls, ["stop", "start"])
        self.assertTrue(self.p.activation.exists())

    def test_postvalidation_natural_restart_cannot_claim_success(self):
        def restart():
            self.sys.generation = "c" * 32
        self.sys.on_read = restart
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_v2_activation_changed_after_start_cannot_claim_success_or_be_removed(self):
        def replace():
            self.file(self.p.activation, json.dumps({"patch_id": ib.PATCH_ID, "expires_at": 96401}))
            self.p.activation.chmod(0o644)
        self.sys.on_read = replace
        with self.assertRaises(ib.Refused):
            self.apply()
        self.assertEqual(json.loads(self.p.activation.read_text())["expires_at"], 96401)
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_invalid_activation_metadata_is_preserved_in_report(self):
        self.file(self.p.activation, '{"patch_id":"foreign"}')
        before = self.snapshot()
        result = self.ins.report()
        self.assertEqual(result["activation"]["status"], "unconfirmed")
        self.assertEqual(self.snapshot(), before)

    def test_rollback_removes_exact_own_v2_activation(self):
        self.apply()
        self.sys.generation = "c" * 32
        result = self.ins.rollback()
        self.assertEqual(result["status"], "rolled_back")
        self.assertFalse(self.p.activation.exists())

    def test_rollback_preserves_changed_v2_activation_without_stopping(self):
        self.apply()
        self.sys.calls.clear()
        self.file(self.p.activation, json.dumps({"patch_id": ib.PATCH_ID, "expires_at": 96401}))
        self.p.activation.chmod(0o644)
        with self.assertRaises(ib.Refused):
            self.ins.rollback()
        self.assertEqual(json.loads(self.p.activation.read_text())["expires_at"], 96401)
        self.assertEqual(self.sys.calls, [])

    def test_missing_v2_activation_does_not_block_safe_rollback(self):
        self.apply()
        self.p.activation.unlink()
        self.sys.generation = "c" * 32
        self.assertEqual(self.ins.rollback()["status"], "rolled_back")
        self.assertFalse(self.p.activation.exists())

    def test_rollback_activation_replacement_during_stop_is_never_deleted(self):
        self.apply()
        self.sys.calls.clear()
        def replace():
            self.file(self.p.activation, "foreign")
        self.sys.on_stop = replace
        with self.assertRaises(ib.Refused):
            self.ins.rollback()
        self.assertEqual(self.p.activation.read_text(), "foreign")
        self.assertEqual(self.sys.calls, ["stop", "start"])

    def test_report_is_readonly_and_scoped_to_current_invocation(self):
        self.sys.report_data = [{"MESSAGE": "WARNING Serial read retry: TimeoutError",
                                "__REALTIME_TIMESTAMP": "123456", "__MONOTONIC_TIMESTAMP": "456",
                                "_HOSTNAME": "private-host", "_UID": "1000", "SERIAL": "private"}]
        before = self.snapshot()
        result = self.ins.report()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.sys.calls, [])
        self.assertFalse(self.p.lock.exists())
        self.assertEqual(self.sys.report_reads, ["a" * 32])
        self.assertEqual(result["journal"], [{"message": "WARNING Serial read retry: TimeoutError",
                                              "realtime_us": "123456", "monotonic_us": "456"}])
        self.assertTrue(result["invocation_still_current"])
        self.assertNotIn("Environment", result["service"])

    def test_report_does_not_open_configuration_or_journal_flag_contents(self):
        self.file(self.p.source.parent / "config.json", '{"password":"do-not-read"}')
        self.file(self.p.guards[0], '{"board":"do-not-read"}')
        original = Path.open
        banned = {self.p.source.parent / "config.json", *self.p.guards, self.activation}
        def guarded(path, *args, **kwargs):
            if path in banned:
                raise AssertionError("private content read")
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", guarded):
            result = self.ins.report()
        self.assertTrue(result["state_flags"]["owned-boost.json"])
        self.assertNotIn("do-not-read", json.dumps(result))

    def test_report_filters_unrelated_messages_and_redacts_identifiers(self):
        self.sys.report_data = [
            {"MESSAGE": "MQTT password secret"},
            {"MESSAGE": "WARNING Serial read retry: RS0012345678 192.0.2.10 http://private.example/"},
            {"MESSAGE": "WARNING DUCO_READ_V2 {}", "OTHER": "secret"}]
        result = self.ins.report()
        text = json.dumps(result)
        self.assertEqual(len(result["journal"]), 2)
        for private in ("RS0012345678", "192.0.2.10", "private.example", "secret"):
            self.assertNotIn(private, text)

    def test_report_output_is_bounded_even_for_large_messages(self):
        self.sys.report_data = [{"MESSAGE": "WARNING DUCO_READ_V2 " + "\u0101" * 10000,
                                 "__REALTIME_TIMESTAMP": str(i)} for i in range(1200)]
        result = self.ins.report()
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), ib.MAX_REPORT_BYTES)
        self.assertGreater(result["journal_entries_dropped_for_size"], 0)
        self.assertLessEqual(len(result["journal"]), 1000)

    def test_report_marks_missing_optional_host_commands_without_mutation(self):
        self.sys.host_data = {"unsupported": ["throttled", "kernel_events"]}
        result = self.ins.report()
        self.assertIn("host.throttled", result["unsupported"])
        self.assertIn("host.kernel_events", result["unsupported"])
        self.assertEqual(self.sys.calls, [])

    def test_report_handles_unknown_source_and_invalid_invocation_readonly(self):
        self.p.source.write_bytes(b"unknown source")
        self.sys.generation = "0" * 32
        before = self.snapshot()
        result = self.ins.report()
        self.assertEqual(result["source_sha_actual"], ib.sha(b"unknown source"))
        self.assertIn("current_invocation_journal", result["unsupported"])
        self.assertEqual(self.sys.report_reads, [])
        self.assertEqual(self.snapshot(), before)

    def test_report_does_not_extend_or_create_v2_activation(self):
        before = self.snapshot()
        self.ins.report()
        self.assertEqual(self.snapshot(), before)
        self.apply()
        raw = self.p.activation.read_bytes()
        info = self.p.activation.stat()
        self.ins.report()
        self.assertEqual(self.p.activation.read_bytes(), raw)
        self.assertEqual(self.p.activation.stat().st_mtime_ns, info.st_mtime_ns)

    def test_report_keeps_complete_valid_v2_event_over_2048_characters(self):
        event = {"patch": ib.PATCH_ID, "event": "read_failure",
                 "previous_reads": [{"command": "SensorInfo", "outcome": "ok"}] * 12,
                 "head_hex": "ab" * 256, "tail_hex": "cd" * 128,
                 "head_escaped": "\\xab" * 256, "tail_escaped": "\\xcd" * 128}
        message = "INFO DUCO_READ_DIAG_V2 " + json.dumps(event)
        self.assertGreater(len(message), 2048)
        self.assertLessEqual(len(message.encode()), 8192)
        self.sys.report_data = [{"MESSAGE": message}]
        result = self.ins.report()
        self.assertEqual(result["journal"][0]["message"], message)
        self.assertEqual(ib.v2_event(message), event)
        self.assertFalse(result["report_truncated"])

    def test_report_prefers_v2_failure_context_over_repeated_legacy_messages(self):
        failures = [{"MESSAGE": "INFO DUCO_READ_DIAG_V2 " + json.dumps(
            {"patch": ib.PATCH_ID, "event": "read_failure", "context": "f" * 7600, "index": i})}
                    for i in range(192)]
        legacy = [{"MESSAGE": "WARNING Serial read retry: " + "\u0101" * 2020} for _ in range(808)]
        self.sys.report_data = failures + legacy
        result = self.ins.report()
        messages = [row["message"] for row in result["journal"]]
        self.assertTrue(all(row["MESSAGE"] in messages for row in failures))
        self.assertEqual(result["v2_events_dropped_for_size"], 0)
        self.assertTrue(result["report_truncated"])
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), ib.MAX_REPORT_BYTES)

    def test_report_explicitly_marks_invalid_or_oversize_v2_event_omitted(self):
        self.sys.report_data = [
            {"MESSAGE": "INFO DUCO_READ_DIAG_V2 " + json.dumps({"patch": "other", "event": "read_failure"})},
            {"MESSAGE": "INFO DUCO_READ_DIAG_V2 " + json.dumps({"patch": ib.PATCH_ID, "huge": "x" * 9000})},
            {"MESSAGE": "INFO DUCO_READ_DIAG_V2 {invalid}"}]
        result = self.ins.report()
        self.assertTrue(all(row.get("message_omitted") for row in result["journal"]))

    def test_report_marks_natural_invocation_change_without_following_new_session(self):
        original = self.sys.journal_records
        def changing(invocation):
            self.sys.generation = "c" * 32
            return original(invocation)
        self.sys.journal_records = changing
        result = self.ins.report()
        self.assertFalse(result["invocation_still_current"])
        self.assertEqual(self.sys.report_reads, ["a" * 32])
        self.assertEqual(self.sys.calls, [])


class JournalAcceptanceTests(unittest.TestCase):
    def test_original_ready_message_suffices_only_for_rollback(self):
        system = ib.Systemd()
        with patch.object(system, "_run", return_value=ib.READY):
            self.assertTrue(system.fresh_reading("a" * 32))
            self.assertFalse(system.fresh_reading("a" * 32, require_diag=True))

    def test_apply_requires_matching_v2_diagnostic_startup_marker(self):
        system = ib.Systemd()
        with patch.object(system, "_run", return_value=ib.READY + "\nINFO " + ib.DIAG_READY):
            self.assertTrue(system.fresh_reading("a" * 32, require_diag=True))
        for marker in ["DUCO_READ_DIAG enabled", "DUCO_READ_DIAG_V2_ACTIVE patch=other", "DUCO_READ_SCHEDULE patch=duco-read-spread-20270101-1"]:
            with self.subTest(marker=marker), patch.object(system, "_run", return_value=ib.READY + "\n" + marker):
                self.assertFalse(system.fresh_reading("a" * 32, require_diag=True))

    def test_startup_marker_must_be_exact_not_a_matching_prefix(self):
        system = ib.Systemd()
        with patch.object(system, "_run", return_value=ib.READY + "\nINFO " + ib.DIAG_READY + "-other"):
            self.assertFalse(system.fresh_reading("a" * 32, require_diag=True))

    def test_report_journal_query_uses_only_current_invocation_and_last1000(self):
        system = ib.Systemd()
        with patch.object(system, "_run", return_value='{"MESSAGE":"INFO Control ready: ok","_HOSTNAME":"private"}') as run:
            records = system.journal_records("a" * 32)
        self.assertEqual(len(run.call_args_list), 3)
        for call in run.call_args_list:
            args = call.args
            self.assertIn("_SYSTEMD_INVOCATION_ID=" + "a" * 32, args)
            self.assertTrue(any(arg.startswith("--grep=") for arg in args))
            self.assertNotIn("-u", args)
        self.assertIn("1000", run.call_args_list[0].args)
        self.assertIn("1000", run.call_args_list[1].args)
        self.assertIn("10", run.call_args_list[2].args)
        self.assertEqual(len(records), 1)

    def test_prefiltered_queries_keep_all192_early_v2_events_amid_long_day(self):
        system = ib.Systemd()
        own = [{"MESSAGE": "INFO DUCO_READ_DIAG_V2 " + json.dumps({"patch": ib.PATCH_ID,
                "event": "read_failure", "i": i}), "__MONOTONIC_TIMESTAMP": str(i)} for i in range(192)]
        legacy = [{"MESSAGE": "WARNING Serial read retry: TimeoutError",
                   "__MONOTONIC_TIMESTAMP": str(i)} for i in range(3000, 4000)]
        normal = [{"MESSAGE": "INFO " + ib.READY, "__MONOTONIC_TIMESTAMP": str(i)}
                  for i in range(5000, 5010)]
        with patch.object(system, "_json_journal", side_effect=[own, legacy, normal]):
            records = system.journal_records("a" * 32)
        self.assertEqual(len(records), 1000)
        self.assertTrue(all(row in records for row in own))
        self.assertTrue(all(row in records for row in normal))

    def test_empty_filtered_journal_is_normal_but_unsupported_grep_is_explicit(self):
        system = ib.Systemd()
        empty = subprocess.CalledProcessError(1, "journalctl", output="", stderr="")
        with patch.object(ib.subprocess, "run", side_effect=empty):
            self.assertEqual(system._json_journal("--grep=sample", "-n", "1000"), [])
        unsupported = subprocess.CalledProcessError(1, "journalctl", output="", stderr="unrecognized option --grep")
        with patch.object(ib.subprocess, "run", side_effect=unsupported):
            with self.assertRaises(ib.Refused):
                system._json_journal("--grep=sample", "-n", "1000")

    def test_report_properties_do_not_request_environment_or_credentials(self):
        system = ib.Systemd()
        with patch.object(system, "property", return_value="value") as prop:
            result = system.report_properties()
        self.assertEqual(set(result), set(ib.REPORT_PROPERTIES))
        self.assertEqual({call.args[0] for call in prop.call_args_list}, set(ib.REPORT_PROPERTIES))

    def test_optional_host_failures_are_reported_without_any_mutation_command(self):
        system = ib.Systemd()
        with patch.object(system, "_run", side_effect=ib.Refused("unsupported")) as run:
            result = system.host_diagnostics()
        self.assertEqual(set(result["unsupported"]), {"date_iso", "clock", "throttled", "kernel_events"})
        commands = [call.args for call in run.call_args_list]
        self.assertFalse(any("restart" in args or "stop" in args or "start" in args for args in commands))

    def test_kernel_records_export_only_bounded_selected_event_text(self):
        system = ib.Systemd()
        sample = [{"MESSAGE": "usb 1-1: cp210x converter now attached to ttyUSB0", "_HOSTNAME": "secret"},
                  {"MESSAGE": "unrelated private data"}]
        with patch.object(system, "_run", return_value="throttled=0x0"), \
             patch.object(system, "_json_journal", return_value=sample):
            result = system.host_diagnostics()
        self.assertEqual(len(result["kernel_events"]), 1)
        self.assertEqual(set(result["kernel_events"][0]), {"message"})


if __name__ == "__main__":
    unittest.main()
