"""Independent offline loop traces and exact-scope checks for idle read reduction."""
import ast
from contextlib import ExitStack
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
BASE_PATH = Path(os.environ.get('DUCO_LOW_RATE_BASELINE', str(HERE.parent / 'read-repair-20270101/build/candidate/gateway.py')))
CANDIDATE_PATH = Path(os.environ.get('DUCO_LOW_RATE_CANDIDATE', str(HERE / 'build/candidate/gateway.py')))
SPEC = importlib.util.spec_from_file_location("low_rate_independent_gateway", CANDIDATE_PATH)
gateway = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gateway)
EXPECTED = dict(humidity=47.32, temperature=18.8, fan_rpm=349, fan_rpm_filtered=348,
                target_percent=10, humidity_request=10, mode="AUTO", countdown=0, override_raw=255)
DIAG = dict(firmware="14033.5.4.0", board="DUCO BMB-BASIC 2V3", core_status="no_error")
MARKER = "DUCO_READ_LOW_RATE patch=duco-low-rate-20270102-1 idle=60 verifying=25 active=5 release=1 fault=5"

class RunTrace:
    """Run the actual gateway loop with mock devices and deterministic time.

    Controllers/inventories are stateful mocks; the production main-loop
    ordering, ownership/queue guards and scheduler execute unchanged.
    """
    def __init__(self, *, until=230, enabled=True, owned=False,
                 queue_on_measure=None, failed_measure=None, reopened_measure=None,
                 fail_first_diag=False, stop_on_observe=None, partial_priority=False,
                 raw_mode="AUTO", override=255, proposal_pending=False,
                 queue_count=1, command_owns=True, inject_at=None, command_name=None, release_at=None, inspect_fails=False):
        self.inspect_fails = inspect_fails
        self.inject_at = inject_at
        self.command_name = command_name
        self.release_at = release_at
        self.injected = False
        self.now = 0.0
        self.until = until
        self.enabled = enabled
        self.initial_owned = owned
        self.queue_on_measure = queue_on_measure
        self.failed_measure = failed_measure
        self.reopened_measure = reopened_measure
        self.fail_first_diag = fail_first_diag
        self.stop_on_observe = stop_on_observe
        self.partial_priority = partial_priority
        self.raw_mode = raw_mode
        self.override = override
        self.proposal_pending = proposal_pending
        self.queue_count = queue_count
        self.command_owns = command_owns
        self.trace = []
        self.messages = []
        self.stopped = False
        self.log = Mock()
        self.client = Mock()
        self.client.publish.side_effect = self.publish
        self.client.loop_start.side_effect = lambda: self.client.on_connect(self.client, None, None, 0)

    def event(self, kind, **fields):
        self.trace.append(dict(time=self.now, kind=kind, **fields))

    def publish(self, topic, payload, **kwargs):
        self.messages.append((self.now, topic, payload))
        return SimpleNamespace(rc=0, wait_for_publish=lambda **kw: None, is_published=lambda: True)

    def wait(self, seconds):
        self.now += seconds
        if self.inject_at is not None and not self.injected and self.now >= self.inject_at:
            self.injected = True
            self.inject()
        if self.now >= self.until:
            self.stopped = True

    def inject(self):
        for _ in range(self.queue_count):
            name, payload = ("start", b"START") if self.command_owns else ("percent", b"30")
            if self.command_name == "auto":
                name, payload = "auto", b"AUTO"
            self.client.on_message(self.client, None,
                SimpleNamespace(topic=gateway.CONTROL_BASE + "/set/" + name,
                                payload=payload, retain=False))

    def run(self):
        world = self
        class Link:
            def __init__(self, *args, **kwargs):
                world.link = self
                self.ser = None
                self.identity = "a" * 64
                self.retries = self.failed_cycles = self.successful_cycles = 0
                self.diag_calls = 0
            def measure(self):
                if self.ser is None:
                    self.ser = object()
                world.event("measure", owned=world.control.owned)
                if world.now == world.failed_measure:
                    world.failed_measure = None
                    self.retries += 1
                    self.failed_cycles += 1
                    self.ser = None
                    raise TimeoutError("mock natural failed measurement")
                if world.now == world.reopened_measure:
                    self.ser = object()
                    self.retries += 1
                    world.event("reopened")
                self.successful_cycles += 1
                if world.now == world.queue_on_measure:
                    world.inject()
                return dict(EXPECTED, mode=world.raw_mode, override_raw=world.override)
            def diagnostics(self, cancelled=lambda: False):
                world.event("diagnostics", cancelled=cancelled())
                self.diag_calls += 1
                if world.fail_first_diag and self.diag_calls == 1:
                    self.ser = None
                    return {}
                return dict(DIAG)
            def close(self):
                self.ser = None
        class Control:
            def __init__(self, link, marker, enabled, settings=None):
                world.control = self
                self.link, self.enabled = link, enabled
                self.owned = world.initial_owned
                self.verified = self.owned
                self.status = "boost" if self.owned else "disabled"
                self.maximum = 80
                self.next_profile = 0
                self.last_result = ""
            def check_deadline(self, *args):
                world.event("deadline", owned=self.owned)
                if self.owned and world.release_at is not None and world.now >= world.release_at:
                    self.owned = False
                    world.event("deadline_release")
            def inspect(self):
                world.event("inspect")
                if world.inspect_fails:
                    raise TimeoutError("offline verification incomplete")
                if self.link.ser is None:
                    self.link.ser = object()
                self.verified = True
                self.status = "checking"
            def observe(self, data):
                if self.owned and world.stop_on_observe is not None and world.now >= world.stop_on_observe:
                    self.owned = False
                    world.event("observed_stop")
                if self.enabled and self.verified:
                    self.status = ("boost" if self.owned else "external_mode" if world.raw_mode != "AUTO"
                                   else "external_override" if world.override != 255 else "idle")
            def state(self):
                return {}
            def profile_refresh_due(self):
                return world.now >= self.next_profile
            def refresh_profiles(self, cancelled=lambda: False):
                world.event("profiles", cancelled=cancelled())
                self.next_profile = world.now + 900
                return True
            def command(self, name, value, epoch, still_online):
                world.event("command", name=name, valid=still_online())
                if name == "auto":
                    self.owned = False
                    self.status = "idle"
                elif world.command_owns:
                    self.owned = True
                    self.status = "boost"
            def restore(self, reason, **kwargs):
                world.event("restore", reason=reason)
                self.owned = False
        class Inventory:
            def __init__(self):
                world.inventory = self
                self.groups = {}
                self.next_read = 0
                self.failures = 0
                self.steps = 0
            def abort(self):
                self.groups = {}
            def invalidate(self):
                self.abort()
            def reconcile_identity(self, identity):
                pass
            def display_state(self):
                return {}
            def step(self, link, data, diag, busy):
                if busy:
                    return False
                world.event("service", group=len(self.groups), diag=dict(diag))
                self.steps += 1
                self.groups[str(self.steps)] = True
                if world.partial_priority:
                    world.control.next_profile = 0
                if len(self.groups) == 3:
                    self.groups = {}
                    self.next_read = world.now + 900
                return True
        proposals = Mock()
        proposals.request = object() if self.proposal_pending else None
        proposals.tick.return_value = False
        proposals.blocking.return_value = False
        proposals.available.return_value = False
        proposals.state.return_value = {}
        flag = Mock()
        flag.is_file.return_value = self.enabled
        flag.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0)
        flag.read_text.return_value = ""
        stop = SimpleNamespace(is_set=lambda: self.stopped, wait=self.wait)
        with ExitStack() as stack:
            for name, value in {
                "SerialLink": Link, "Controller": Control, "ServiceInventory": Inventory,
                "LiveSetpoints": Mock(return_value=proposals), "Marker": Mock(),
                "PresetSettings": Mock(), "make_client": Mock(return_value=self.client),
                "CONTROL_FLAG": flag, "Path": Mock(return_value=SimpleNamespace(exists=lambda: False)),
                "STOP": stop, "LOG": self.log, "_READ_DIAG": Mock(),
                "_READ_DIAG_V2": Mock(active=lambda: False),
            }.items():
                stack.enter_context(patch.object(gateway, name, value))
            stack.enter_context(patch.object(gateway.time, "monotonic", side_effect=lambda: self.now))
            stack.enter_context(patch.object(gateway.logging, "basicConfig"))
            gateway.run(dict(serial="mock", username="mock", password="mock", broker="mock", port=1883))
        unexpected = [call for call in self.log.warning.call_args_list
                      if call.args and str(call.args[0]).startswith("Gateway cycle:")]
        if unexpected:
            raise AssertionError(f"Unexpected exception in real-loop mock trace: {unexpected!r}")
        return self

    def times(self, kind):
        return [item["time"] for item in self.trace if item["kind"] == kind]

    def optional(self):
        return [item for item in self.trace if item["kind"] in ("diagnostics", "profiles", "service")]


class LowRateIndependentTests(unittest.TestCase):
    def test_exact_frozen_base_and_reversible_two_line_scope(self):
        base = BASE_PATH.read_bytes()
        candidate = CANDIDATE_PATH.read_bytes()
        self.assertEqual(hashlib.sha256(base).hexdigest(),
                         "763128fce3f38e20847800bcad42268083e2b74723e48529455d8a4047924a49")
        marker_lines = [line for line in candidate.splitlines(keepends=True) if MARKER.encode() in line]
        self.assertEqual(len(marker_lines), 1)
        tree = ast.parse(marker_lines[0].strip())
        call = tree.body[0].value
        self.assertIsInstance(call, ast.Call)
        self.assertEqual(ast.unparse(call.func), "LOG.info")
        self.assertEqual(ast.literal_eval(call.args[0]), MARKER)
        changed = b"next_measure = time.monotonic() + (5 if control.owned else (1 if was_owned else (60 if control.verified and control.status == 'idle' else 25)))"
        original = b"next_measure = time.monotonic() + (5 if control.owned else (1 if was_owned else 25))"
        self.assertEqual(candidate.count(changed), 1)
        restored = candidate.replace(marker_lines[0], b"", 1).replace(changed, original, 1)
        self.assertEqual(restored, base,
                         "Low-rate candidate changes source beyond one idle delay and one startup marker")

    def test_idle_uses_sixty_seconds_and_every_optional_follows_new_measure(self):
        run = RunTrace(until=371).run()
        self.assertEqual(run.times("measure"), list(range(0, 371, 60)))
        self.assertEqual([(event["time"], event["kind"]) for event in run.optional()],
                         [(60, "diagnostics"), (120, "profiles"),
                          (180, "service"), (240, "service"), (300, "service")])
        for event in run.optional():
            self.assertIn(event["time"], run.times("measure"))
        self.assertTrue(any(call.args == (MARKER,) for call in run.log.info.call_args_list))

    def test_active_boost_remains_five_seconds_without_optional_reads(self):
        run = RunTrace(until=36, owned=True).run()
        self.assertEqual(run.times("measure"), list(range(0, 36, 5)))
        self.assertEqual(run.optional(), [])

    def test_observed_owned_release_keeps_one_second_tail(self):
        run = RunTrace(until=70, owned=True, stop_on_observe=60).run()
        self.assertEqual(run.times("observed_stop"), [60])
        self.assertEqual(run.times("measure")[-2:], [60, 61])
        self.assertEqual(run.optional(), [])

    def test_deadline_is_checked_each_loop_and_releases_without_waiting_for_poll(self):
        run = RunTrace(until=20, owned=True, release_at=12.3).run()
        self.assertEqual(run.times("deadline_release"), [13])
        self.assertEqual(run.times("measure"), [0, 5, 10, 13])
        self.assertEqual(sorted(set(run.times("deadline"))), list(range(20)))

    def test_start_between_idle_polls_is_processed_at_once_then_forces_new_measure(self):
        run = RunTrace(until=35, inject_at=21).run()
        self.assertEqual(run.times("command"), [21])
        self.assertEqual(run.times("measure"), [0, 22, 27, 32])
        self.assertEqual(run.optional(), [])
        command = next(event for event in run.trace if event["kind"] == "command")
        self.assertTrue(command["valid"])

    def test_auto_between_active_polls_is_processed_without_waiting_for_poll(self):
        run = RunTrace(until=30, owned=True, inject_at=21, command_name="auto").run()
        self.assertEqual(run.times("command"), [21])
        self.assertEqual(run.times("measure"), [0, 5, 10, 15, 20, 22])
        self.assertEqual(run.optional(), [])

    def test_failed_measure_retries_after_five_seconds_and_requires_fresh_quiet_window(self):
        run = RunTrace(until=250, failed_measure=60).run()
        self.assertEqual(run.times("measure")[:4], [0, 60, 65, 125])
        self.assertTrue(run.optional())
        self.assertGreaterEqual(run.optional()[0]["time"], 125)

    def test_new_port_retains_quiet_and_good_measurement_guards(self):
        run = RunTrace(until=370, reopened_measure=120).run()
        self.assertEqual(run.times("reopened"), [120])
        events = [event for event in run.optional() if event["time"] >= 120]
        self.assertTrue(events)
        self.assertGreaterEqual(events[0]["time"], 180)
        self.assertNotIn(120, [event["time"] for event in events])

    def test_checking_unverified_and_external_modes_retain_twentyfive_second_cadence(self):
        for options in (dict(inspect_fails=True), dict(raw_mode="MANUAL"), dict(override=40)):
            with self.subTest(options=options):
                run = RunTrace(until=126, **options).run()
                self.assertEqual(run.times("measure"), [0, 25, 50, 75, 100, 125])

    def test_successful_retry_new_port_uses_shorter_reverification_cadence(self):
        run = RunTrace(until=180, reopened_measure=60).run()
        self.assertEqual(run.times("measure"), [0, 60, 85, 145])
        self.assertIn(61, run.times("inspect"))
        self.assertNotIn(120, run.times("measure"))

    def test_queued_command_preempts_optional_slot_and_remaining_queue(self):
        run = RunTrace(until=150, queue_on_measure=60).run()
        self.assertEqual(run.times("command"), [60])
        self.assertEqual(run.optional(), [])
        run = RunTrace(until=150, queue_on_measure=60, queue_count=2, command_owns=False).run()
        self.assertEqual(run.times("command"), [60, 61])
        self.assertFalse(any(event["time"] in (60, 61) for event in run.optional()))

    def test_monitoring_only_retains_measurements_and_passive_inventory(self):
        run = RunTrace(until=371, enabled=False).run()
        self.assertEqual(run.times("measure"), list(range(0, 371, 25)))
        self.assertEqual(run.times("inspect"), [])
        self.assertEqual(run.times("command"), [])
        self.assertTrue(run.times("diagnostics"))
        self.assertTrue(run.times("profiles"))
        self.assertEqual(run.times("service")[:3], [125, 150, 175])

    def test_pending_proposal_blocks_optional_but_not_regular_telemetry(self):
        run = RunTrace(until=241, proposal_pending=True).run()
        self.assertEqual(run.times("measure"), [0, 60, 120, 180, 240])
        self.assertEqual(run.optional(), [])

    def test_telemetry_expiry_cache_ages_and_safety_windows_are_unchanged(self):
        self.assertTrue(all(payload["expire_after"] == 120 for _, payload in gateway.discovery_payloads()))
        self.assertTrue(all(payload["expire_after"] == 120 for _, payload in gateway.service_payloads()))
        self.assertEqual(gateway.PROFILE_REFRESH_INTERVAL, 900)
        self.assertEqual(gateway.PROFILE_MAX_AGE, 1200)
        self.assertEqual(gateway.SERVICE_INTERVAL, 900)
        self.assertEqual(gateway.SERVICE_MAX_AGE, 1200)
        self.assertEqual(gateway.DIAGNOSTIC_INTERVAL, 900)
        self.assertEqual((gateway.BACKGROUND_QUIET, gateway.BACKGROUND_GOOD_MEASUREMENTS,
                          gateway.BACKGROUND_MIN_GAP), (60, 2, 10))
        self.assertEqual((gateway.START_PREFLIGHT_ATTEMPTS, gateway.START_PREFLIGHT_WINDOW), (2, 35.0))
        self.assertEqual(gateway.CONFIRM_DELAY, 0.8)
        run = RunTrace(until=181).run()
        telemetry = [at for at, topic, payload in run.messages if topic == gateway.BASE + "/state"]
        self.assertEqual(telemetry, [0, 60, 120, 180])
        control_state = [at for at, topic, payload in run.messages if topic == gateway.CONTROL_BASE + "/state"]
        self.assertIn(25, control_state)
        self.assertIn(50, control_state)

    def test_stop_cleanup_remains_at_next_loop_boundary(self):
        run = RunTrace(until=22, owned=True).run()
        restore = [event for event in run.trace if event["kind"] == "restore"]
        self.assertEqual(restore, [dict(time=22, kind="restore", reason="service stopping")])
        self.assertLessEqual(run.times("measure")[-1], 20)


class LowRateInstallerIndependentTests(unittest.TestCase):
    def fixture(self):
        import test_installer
        fixture = test_installer.InstallerTests(methodName="runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        return fixture

    def test_consumed_console_probe_record_is_preserved_through_apply_and_rollback(self):
        fixture = self.fixture()
        private = fixture.p.source.parent / ".console-probe-20270101"
        private.mkdir(mode=0o700)
        record = private / "transaction.json"
        record.write_text(json.dumps({"patch_id": "duco-console-probe-20270101-1",
                                      "attempt_consumed": True, "mask_verified": False}))
        record.chmod(0o600)
        snapshot = lambda: (record.read_bytes(), record.stat().st_mode,
                            record.stat().st_uid, record.stat().st_gid, record.stat().st_mtime_ns)
        before = snapshot()
        applied = fixture.ins.apply()
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(snapshot(), before)
        fixture.sys.generation = "c" * 32
        rolled_back = fixture.ins.rollback()
        self.assertEqual(rolled_back["status"], "rolled_back")
        self.assertEqual(snapshot(), before)
        self.assertEqual(fixture.p.source.read_bytes(), BASE_PATH.read_bytes())
        self.assertEqual(fixture.sys.calls, ["stop", "start", "stop", "start"])
        self.assertTrue(fixture.sys.ready_requirements[0])
        self.assertFalse(fixture.sys.ready_requirements[-1])

    def test_report_redacts_signed_urls_and_excludes_environment_without_side_effects(self):
        fixture = self.fixture()
        fixture.sys.report_data = [{
            # Deliberately fake signed URL and reserved documentation address.
            "MESSAGE": "WARNING Serial read retry: TimeoutError https://test.invalid/file?sig=UNIQUE_SIGNATURE&key=secret " + ".".join(map(str, (192, 0, 2, 14))) + " RS123456789",
            "_HOSTNAME": "PRIVATE_HOST", "_UID": "PRIVATE_UID", "__REALTIME_TIMESTAMP": "123456789"}]
        before = fixture.snapshot()
        report = fixture.ins.report()
        output = json.dumps(report)
        for secret in ("UNIQUE_SIGNATURE", "https://", ".".join(map(str, (192, 0, 2, 14))), "RS123456789",
                       "PRIVATE_HOST", "PRIVATE_UID", "secret=do-not-export"):
            self.assertNotIn(secret, output)
        self.assertIn("[url-redacted]", output)
        self.assertEqual(fixture.snapshot(), before)
        self.assertEqual(fixture.sys.calls, [])



if __name__ == "__main__":
    unittest.main()
