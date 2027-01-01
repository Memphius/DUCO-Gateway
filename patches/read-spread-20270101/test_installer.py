"""Offline exact-source installer checks. No systemd, UART or MQTT is used."""
import copy
import fcntl
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import installer_backend as ib

HERE = Path(__file__).resolve().parent
BASE_PATH = HERE / "gateway-original.py"
BASE = BASE_PATH.read_bytes()
MANIFEST = json.loads((HERE / "build_manifest.json").read_text())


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
        self.start_outcome = None
        self.stop_outcome = None
        self.ready = True
        self.schedule = True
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
        if self.start_outcome == "active_error":
            raise RuntimeError("timeout but active")

    def fresh_reading(self, invocation, require_schedule=False):
        self.ready_requirements.append(require_schedule)
        return self.ready and (self.schedule or not require_schedule)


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
        self.p = ib.Paths(install / "gateway.py", state)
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

    def test_active_without_schedule_marker_is_not_claimed_accepted(self):
        self.sys.schedule = False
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

    def test_rollback_restores_exact_source_and_does_not_require_schedule_marker(self):
        self.apply()
        self.sys.calls.clear()
        self.sys.generation = "c" * 32
        self.sys.schedule = False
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


class JournalAcceptanceTests(unittest.TestCase):
    def test_original_ready_message_suffices_only_for_rollback(self):
        system = ib.Systemd()
        with patch.object(system, "_run", return_value=ib.READY):
            self.assertTrue(system.fresh_reading("a" * 32))
            self.assertFalse(system.fresh_reading("a" * 32, require_schedule=True))

    def test_apply_requires_matching_read_schedule_startup_marker(self):
        system = ib.Systemd()
        with patch.object(system, "_run", return_value=ib.READY + "\nINFO " + ib.SCHEDULE_READY):
            self.assertTrue(system.fresh_reading("a" * 32, require_schedule=True))
        for marker in ["DUCO_READ_DIAG enabled", "DUCO_READ_SCHEDULE patch=other", "DUCO_READ_SCHEDULE version=1.1.7"]:
            with self.subTest(marker=marker), patch.object(system, "_run", return_value=ib.READY + "\n" + marker):
                self.assertFalse(system.fresh_reading("a" * 32, require_schedule=True))


if __name__ == "__main__":
    unittest.main()
