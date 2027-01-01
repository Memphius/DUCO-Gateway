"""Offline main-loop traces and invariants for the optional read scheduler."""
import ast
from contextlib import ExitStack
import json
from pathlib import Path
import stat
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

PACK = Path(__file__).resolve().parents[1]
BASEFILE = PACK / "patches/read-spread-20270101/gateway-original.py"
sys.path.append(str(PACK / "tests"))
import gateway
from test_gateway import EXPECTED

DIAG = dict(firmware="14033.5.4.0", board="DUCO BMB-BASIC 2V3", core_status="no_error")


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.schedule = gateway.BackgroundReadSchedule(lambda: self.now)
        self.port = object()

    def measure(self, at, port=None, retries=0, normal=True):
        self.now = at
        port = self.port if port is None else port
        self.schedule.begin_cycle(port, retries)
        self.schedule.measured(port, retries, normal)

    def test_time_alone_does_not_authorize_optional_reads(self):
        self.now = 100
        self.schedule.begin_cycle(self.port, 0)
        self.assertFalse(self.schedule.ready())
        self.assertFalse(self.schedule.claim())

    def test_two_good_reads_and_quiet_period_are_both_required(self):
        self.measure(0)
        self.measure(25)
        self.assertFalse(self.schedule.ready())
        self.measure(59)
        self.assertFalse(self.schedule.ready())
        self.measure(60)
        self.assertTrue(self.schedule.ready())

    def test_first_measure_after_long_idle_still_needs_second_good_read(self):
        self.schedule.begin_cycle(self.port, 0)
        self.measure(100)
        self.assertFalse(self.schedule.ready())
        self.measure(125)
        self.assertTrue(self.schedule.ready())

    def test_unused_slot_does_not_leak_into_next_one_second_loop(self):
        self.measure(0)
        self.measure(75)
        self.assertTrue(self.schedule.ready())
        self.now = 76
        self.schedule.begin_cycle(self.port, 0)
        self.assertFalse(self.schedule.ready())

    def test_one_claim_per_measurement_and_ten_second_minimum_gap(self):
        self.measure(0)
        self.measure(75)
        self.assertTrue(self.schedule.claim())
        self.assertFalse(self.schedule.claim())
        self.measure(80)
        self.assertFalse(self.schedule.claim())
        self.measure(85)
        self.assertTrue(self.schedule.claim())

    def test_new_port_requires_new_quiet_period_and_good_reads(self):
        self.measure(0)
        self.measure(75)
        self.assertTrue(self.schedule.claim())
        replacement = object()
        self.measure(100, replacement)
        self.assertFalse(self.schedule.ready())
        self.measure(125, replacement)
        self.assertFalse(self.schedule.ready())
        self.measure(160, replacement)
        self.assertTrue(self.schedule.ready())

    def test_retry_counter_resets_readiness_even_on_same_port(self):
        self.measure(0)
        self.measure(75)
        self.measure(100, retries=1)
        self.assertFalse(self.schedule.ready())
        self.measure(125, retries=1)
        self.assertFalse(self.schedule.ready())
        self.measure(160, retries=1)
        self.assertTrue(self.schedule.ready())

    def test_failed_frame_resets_readiness_without_needing_reopen(self):
        self.measure(0)
        self.measure(75)
        self.now = 90
        self.schedule.failed(self.port, 0)
        self.measure(100)
        self.measure(125)
        self.assertFalse(self.schedule.ready())
        self.measure(150)
        self.assertTrue(self.schedule.ready())

    def test_owned_frame_never_gives_optional_slot_or_good_read_credit(self):
        self.measure(0)
        self.measure(75)
        self.measure(80, normal=False)
        self.assertFalse(self.schedule.ready())
        self.measure(81)
        self.assertFalse(self.schedule.ready())
        self.measure(106)
        self.assertTrue(self.schedule.ready())

    def test_missing_port_never_authorizes_optional_reads(self):
        self.now = 100
        self.schedule.measured(None, 0)
        self.assertFalse(self.schedule.ready())


class RunTrace:
    """Run the actual gateway loop with mock devices and deterministic time.

    Controllers/inventories are stateful mocks; the production main-loop
    ordering, ownership/queue guards and scheduler execute unchanged.
    """
    def __init__(self, *, until=230, enabled=True, owned=False,
                 queue_on_measure=None, failed_measure=None, reopened_measure=None,
                 fail_first_diag=False, stop_on_observe=None, partial_priority=False,
                 raw_mode="AUTO", override=255, proposal_pending=False,
                 queue_count=1, command_owns=True):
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
        if self.now >= self.until:
            self.stopped = True

    def inject(self):
        for _ in range(self.queue_count):
            name, payload = ("start", b"START") if self.command_owns else ("percent", b"30")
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
            def inspect(self):
                world.event("inspect")
                if self.link.ser is None:
                    self.link.ser = object()
                self.verified = True
                self.status = "checking"
            def observe(self, data):
                if self.owned and world.stop_on_observe is not None and world.now >= world.stop_on_observe:
                    self.owned = False
                    world.event("observed_stop")
                if self.enabled and self.verified:
                    self.status = "boost" if self.owned else "idle"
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
                if world.command_owns:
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


class MainLoopTests(unittest.TestCase):
    def test_normal_cadence_unchanged_and_every_optional_follows_new_measure(self):
        run = RunTrace().run()
        self.assertEqual(run.times("measure"), list(range(0, 230, 25)))
        self.assertTrue(run.optional())
        self.assertGreaterEqual(run.optional()[0]["time"], 60)
        for event in run.optional():
            self.assertIn(event["time"], run.times("measure"))
        times = [event["time"] for event in run.optional()]
        self.assertEqual(len(times), len(set(times)))
        self.assertTrue(all(b - a >= 10 for a, b in zip(times, times[1:])))

    def test_diag_profiles_then_complete_service_without_starvation(self):
        run = RunTrace().run()
        self.assertEqual([(event["time"], event["kind"]) for event in run.optional()],
                         [(75, "diagnostics"), (100, "profiles"),
                          (125, "service"), (150, "service"), (175, "service")])

    def test_partial_service_snapshot_finishes_before_another_profile_batch(self):
        run = RunTrace(partial_priority=True).run()
        self.assertEqual([(event["time"], event["kind"]) for event in run.optional()][:5],
                         [(75, "diagnostics"), (100, "profiles"),
                          (125, "service"), (150, "service"), (175, "service")])

    def test_monitoring_only_mode_retains_passive_diagnostics(self):
        run = RunTrace(enabled=False).run()
        self.assertTrue(run.times("diagnostics"))
        self.assertTrue(run.times("profiles"))
        self.assertTrue(run.times("service"))
        self.assertEqual(run.times("inspect"), [])
        self.assertEqual(run.times("command"), [])

    def test_active_boost_keeps_five_second_measurements_and_no_optional_reads(self):
        run = RunTrace(until=31, owned=True).run()
        self.assertEqual(run.times("measure"), list(range(0, 31, 5)))
        self.assertEqual(run.optional(), [])

    def test_command_arriving_on_optional_slot_takes_priority(self):
        run = RunTrace(until=92, queue_on_measure=75).run()
        self.assertEqual(run.times("command"), [75])
        self.assertEqual(run.optional(), [])
        self.assertEqual(run.times("measure")[:7], [0, 25, 50, 75, 76, 81, 86])

    def test_remaining_nonstarting_command_queue_blocks_optional_slot(self):
        run = RunTrace(until=130, queue_on_measure=75, queue_count=2, command_owns=False).run()
        self.assertEqual(run.times("command"), [75, 76])
        self.assertNotIn(75, [event["time"] for event in run.optional()])
        self.assertNotIn(76, [event["time"] for event in run.optional()])
        self.assertEqual(run.times("diagnostics"), [100])

    def test_observed_stop_keeps_one_second_tail_and_no_stop_frame_optional(self):
        run = RunTrace(until=70, owned=True, stop_on_observe=60).run()
        self.assertEqual(run.times("observed_stop"), [60])
        self.assertIn(61, run.times("measure"))
        self.assertEqual(run.optional(), [])

    def test_failed_measurement_requires_new_quiet_window(self):
        run = RunTrace(until=180, failed_measure=25).run()
        self.assertEqual(run.times("measure")[:4], [0, 25, 30, 55])
        self.assertTrue(run.optional())
        self.assertGreaterEqual(run.optional()[0]["time"], 90)

    def test_successful_retry_with_new_port_restarts_optional_qualification(self):
        run = RunTrace(until=235, reopened_measure=100).run()
        self.assertEqual(run.times("reopened"), [100])
        events = [event for event in run.optional() if event["time"] >= 100]
        self.assertTrue(events)
        self.assertGreaterEqual(events[0]["time"], 160)
        self.assertTrue(all(event["time"] not in (100, 125, 150) for event in events))

    def test_reopened_port_discards_partial_service_groups(self):
        run = RunTrace(until=330, reopened_measure=150).run()
        before = [event for event in run.optional() if event["kind"] == "service" and event["time"] < 150]
        after = [event for event in run.optional() if event["kind"] == "service" and event["time"] > 150]
        self.assertEqual(before[0]["group"], 0)
        self.assertTrue(after)
        self.assertEqual(after[0]["group"], 0)
        self.assertGreaterEqual(after[0]["time"], 210)

    def test_failed_diagnostic_retains_120_second_backoff_after_reopen(self):
        run = RunTrace(until=260, fail_first_diag=True).run()
        calls = run.times("diagnostics")
        self.assertEqual(calls[0], 75)
        self.assertGreaterEqual(calls[1] - calls[0], 120)
        self.assertTrue(all(event["time"] >= 135 for event in run.optional()[1:]))

    def test_nonautomatic_or_external_override_blocks_profile_and_service_reads(self):
        for kwargs in (dict(raw_mode="MANUAL"), dict(override=40)):
            with self.subTest(kwargs=kwargs):
                run = RunTrace(**kwargs).run()
                self.assertEqual([(event["time"], event["kind"]) for event in run.optional()],
                                 [(75, "diagnostics")])
                self.assertEqual(run.times("measure"), list(range(0, 230, 25)))

    def test_pending_parameter_proposal_blocks_optional_batches(self):
        run = RunTrace(proposal_pending=True).run()
        self.assertEqual(run.optional(), [])
        self.assertEqual(run.times("measure"), list(range(0, 230, 25)))


class SafetyInvarianceTests(unittest.TestCase):
    def test_safety_serial_parser_and_controller_code_unchanged(self):
        names = {"parse", "parse_box", "read_command", "exchange", "SerialLink", "Controller",
                 "ServiceInventory", "ServiceProposal", "LiveSetpoints", "ReadDiagnostics"}
        def selected(path):
            tree = ast.parse(path.read_text())
            return {node.name: ast.dump(node, include_attributes=False) for node in tree.body
                    if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names}
        self.assertEqual(selected(BASEFILE), selected(Path(gateway.__file__)))
        self.assertEqual(gateway.VERSION, "1.1.6")
        self.assertEqual((gateway.BACKGROUND_QUIET, gateway.BACKGROUND_GOOD_MEASUREMENTS,
                          gateway.BACKGROUND_MIN_GAP), (60, 2, 10))


if __name__ == "__main__":
    unittest.main()
