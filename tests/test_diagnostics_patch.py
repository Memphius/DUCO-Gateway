"""Offline behavioural checks for the temporary passive read diagnostics.

No device, MQTT broker, real clock sleeps or production files are used.
Run from the repository root with PYTHONPATH=.
"""
import ast
import importlib.util
import itertools
import json
from pathlib import Path
import stat
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

PACK = Path(__file__).resolve().parents[1]
BASEFILE = PACK / "patches/read-spread-20270101/gateway-original.py"
BASETESTS = PACK / "tests"
sys.path.append(str(BASETESTS))
import gateway
from test_gateway import EXPECTED, FakeSerial, SAMPLE

spec = importlib.util.spec_from_file_location("unpatched_gateway", BASEFILE)
unpatched = importlib.util.module_from_spec(spec)
spec.loader.exec_module(unpatched)


class Clock:
    def __init__(self):
        self.mono = 50.0
        self.wall = 1000.0
    def monotonic(self):
        return self.mono
    def time(self):
        return self.wall


class Logger:
    def __init__(self, fail=False):
        self.records = []
        self.fail = fail
    def warning(self, fmt, payload):
        if self.fail:
            raise RuntimeError("diagnostic logger unavailable")
        self.records.append((fmt, payload))
    @property
    def events(self):
        return [json.loads(payload) for _, payload in self.records]


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        gateway.STOP.clear()
        self.clock = Clock()
        self.logger = Logger()
        self.diag = gateway.ReadDiagnostics(1120, self.clock.monotonic,
                                             self.clock.time, self.logger)
        self.port = object()
        self.diag.port_opened(self.port)

    def tearDown(self):
        gateway.STOP.clear()

    def timeout(self, frame=b"SensorCtrlInfo\r\npartial", **kwargs):
        args = dict(port=self.port, command="SensorCtrlInfo", received=frame,
                    started_at=42, read_only=True)
        args.update(kwargs)
        self.diag.timeout(**args)

    def available(self, previous="online", current="offline", **kwargs):
        args = dict(previous=previous, current=current, verified=False,
                    status="checking", announced=True, enabled=True,
                    maximum_known=True, proposal_pending=False)
        args.update(kwargs)
        self.diag.availability(**args)

    def test_default_and_invalid_activation_are_disabled(self):
        self.assertFalse(gateway.ReadDiagnostics().active())
        for expiry in (0, 1000, 999, 8200.001, float("nan"), float("inf"), "bad", None):
            with self.subTest(expiry=expiry):
                diag = gateway.ReadDiagnostics(expiry, self.clock.monotonic,
                                               self.clock.time, self.logger)
                self.assertFalse(diag.active())

    def test_exact_two_hour_window_is_accepted(self):
        diag = gateway.ReadDiagnostics(8200, self.clock.monotonic,
                                       self.clock.time, self.logger)
        self.assertTrue(diag.active())
        self.assertEqual(diag.deadline, 7250)

    def test_wall_expiry_boundary_is_exclusive(self):
        self.clock.wall = 1120
        self.timeout()
        self.available()
        self.assertEqual(self.logger.events, [])

    def test_monotonic_expiry_boundary_is_exclusive(self):
        self.clock.mono = 170
        self.timeout()
        self.available()
        self.assertEqual(self.logger.events, [])

    def test_wall_clock_rollback_cannot_extend_monotonic_deadline(self):
        self.clock.wall = 900
        self.clock.mono = 171
        self.timeout()
        self.assertEqual(self.logger.events, [])

    def test_restart_reuses_absolute_expiry(self):
        self.clock.wall = 1110
        self.clock.mono = 0
        restarted = gateway.ReadDiagnostics(1120, self.clock.monotonic,
                                            self.clock.time, self.logger)
        self.assertEqual(restarted.deadline, 10)
        self.clock.wall = 1120
        self.assertFalse(restarted.active())

    def test_metadata_tail_is_exactly_bounded_and_control_safe(self):
        frame = b"prefix-not-in-tail:" + bytes(range(40)) + b"\r\n\x1b>"
        self.timeout(frame)
        event = self.logger.events[0]
        tail = frame[-32:]
        self.assertEqual(event["event"], "read_timeout")
        self.assertEqual(event["command"], "SensorCtrlInfo")
        self.assertEqual(event["bytes"], len(frame))
        self.assertEqual(event["tail_bytes"], 32)
        self.assertEqual(event["tail_hex"], tail.hex())
        self.assertEqual(event["tail_escaped"], repr(tail))
        self.assertNotIn("\x1b", self.logger.records[0][1])
        self.assertNotIn("\n", self.logger.records[0][1])
        self.assertEqual(event["elapsed_s"], 8)
        self.assertEqual(event["port_generation"], 1)
        self.assertTrue(event["has_cr"])
        self.assertTrue(event["has_lf"])
        self.assertEqual(event["gt_count"], 1)
        self.assertFalse(event["prompt_at_end"])
        self.assertTrue(event["utc"].endswith("+00:00"))

    def test_literal_backslashes_are_not_newline_flags(self):
        self.timeout(b"SensorCtrlInfo\\r\\npartial")
        event = self.logger.events[0]
        self.assertFalse(event["has_cr"])
        self.assertFalse(event["has_lf"])

    def test_short_and_empty_tail_are_not_padded(self):
        for frame in (b"", b"ab"):
            self.timeout(frame)
            self.assertEqual(self.logger.events[-1]["tail_bytes"], len(frame))
            self.assertEqual(self.logger.events[-1]["tail_hex"], frame.hex())

    def test_only_exact_target_read_is_logged(self):
        for overrides in ({"command": "SensorInfo"}, {"command": "sensorctrlinfo"},
                          {"read_only": False}, {"command": "NodeSetOverrule 1 50"}):
            self.timeout(**overrides)
        self.assertEqual(self.logger.events, [])
        self.assertEqual(self.diag.timeout_events, 0)

    def test_stop_interruption_is_not_called_uart_timeout(self):
        gateway.STOP.set()
        self.timeout()
        self.assertEqual(self.logger.events, [])

    def test_timeout_budget_is_24_and_not_reset_by_port_reopening(self):
        for index in range(30):
            self.diag.port_opened(object())
            self.timeout()
        self.assertEqual(self.diag.timeout_events, 24)
        self.assertEqual(len(self.logger.events), 24)

    def test_availability_has_independent_48_transition_budget(self):
        for _ in range(60):
            self.available()
        self.assertEqual(self.diag.availability_events, 48)
        self.assertEqual(len(self.logger.events), 48)
        self.timeout()
        self.assertEqual(len(self.logger.events), 49)

    def test_unchanged_availability_is_not_logged(self):
        self.available(previous="online", current="online")
        self.assertEqual(self.logger.events, [])

    def test_availability_contains_bounded_state_not_extra_commands(self):
        self.available(status="x" * 100)
        event = self.logger.events[0]
        self.assertEqual(event["status"], "x" * 32)
        self.assertEqual(event["port_generation"], 1)
        self.assertFalse(event["verified"])
        self.assertTrue(event["announced"])
        self.assertNotIn("command", event)

    def test_unknown_port_is_not_given_false_generation(self):
        self.timeout(port=object())
        self.assertIsNone(self.logger.events[0]["port_generation"])

    def test_logging_failure_is_swallowed_but_consumes_event_budget(self):
        self.logger.fail = True
        self.timeout()
        self.available()
        self.diag.started()
        self.assertEqual(self.diag.timeout_events, 1)
        self.assertEqual(self.diag.availability_events, 1)

    def test_diagnostic_clock_failure_does_not_escape(self):
        self.diag.wall_time = Mock(side_effect=RuntimeError("clock failed"))
        self.timeout()
        self.available()
        self.diag.started()
        self.assertEqual(self.logger.events, [])

    def test_startup_message_reports_fixed_limits_and_expiry(self):
        self.diag.started()
        event = self.logger.events[0]
        self.assertEqual(event["event"], "diagnostics_enabled")
        self.assertEqual((event["timeout_limit"], event["availability_limit"],
                          event["tail_limit"]), (24, 48, 32))
        self.assertEqual(event["expires_at"], 1120)

    def test_inactive_startup_is_silent(self):
        self.clock.wall = 1121
        self.diag.started()
        self.assertEqual(self.logger.events, [])

    def _exchange_timeout(self, module, frame, logger_fail=False):
        port = FakeSerial(frame)
        self.diag.port_opened(port)
        self.logger.fail = logger_fail
        with patch.object(module.time, "sleep"), \
             patch.object(module.time, "monotonic", side_effect=[50, 50, 59]), \
             patch.object(gateway, "_READ_DIAG", self.diag):
            with self.assertRaises(TimeoutError) as caught:
                module.read_command(port, "SensorCtrlInfo")
        return type(caught.exception), str(caught.exception), bytes(port.writes)

    def test_real_timeout_preserves_original_exception_and_serial_writes(self):
        frame = b"SensorCtrlInfo\rpartial"
        expected = self._exchange_timeout(unpatched, frame)
        actual = self._exchange_timeout(gateway, frame)
        self.assertEqual(actual, expected)
        self.assertEqual(actual[1], f"SensorCtrlInfo: incomplete prompt ({len(frame)} bytes)")
        self.assertEqual(actual[2], b"SensorCtrlInfo\r\n")
        self.assertEqual(len(self.logger.events), 1)

    def test_real_timeout_survives_diagnostic_logger_failure(self):
        frame = b"SensorCtrlInfo\rpartial"
        result = self._exchange_timeout(gateway, frame, logger_fail=True)
        self.assertEqual(result[0], TimeoutError)
        self.assertIn("incomplete prompt", result[1])

    def test_successful_exchange_preserves_response_and_writes_without_logging(self):
        results = []
        for module in (unpatched, gateway):
            port = FakeSerial(SAMPLE[3].encode("ascii"))
            with patch.object(module.time, "sleep"), \
                 patch.object(gateway, "_READ_DIAG", self.diag):
                results.append((module.read_command(port, "SensorCtrlInfo"), bytes(port.writes)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.logger.events, [])

    def test_serial_open_hook_tracks_only_real_opens(self):
        first, second = Mock(), Mock()
        link = gateway.SerialLink("offline", factory=Mock(side_effect=[first, second]))
        with patch.object(gateway, "_READ_DIAG", self.diag), patch.object(gateway.STOP, "wait"):
            self.assertIs(link.open(), first)
            self.assertIs(link.open(), first)
            link.close()
            self.assertIs(link.open(), second)
        self.assertEqual(self.diag.port_generation, 3)  # initial fixture + two opens
        self.assertEqual(link.factory.call_count, 2)

    def test_natural_measurement_retry_does_not_add_serial_commands(self):
        class RespondingSerial:
            def __init__(self, incomplete=False):
                self.incomplete = incomplete
                self.pending = bytearray()
                self.response = b""
                self.commands = []
                self.closed = False
            def reset_input_buffer(self):
                self.response = b""
            def write(self, data):
                self.pending.extend(data)
                if self.pending.endswith(b"\r\n"):
                    command = self.pending.decode("ascii").strip()
                    self.pending.clear()
                    self.commands.append(command)
                    raw = SAMPLE[gateway.MEASURE_COMMANDS.index(command)].encode("ascii", "replace")
                    if self.incomplete and command == "SensorCtrlInfo":
                        raw = raw[:-3]
                    self.response = raw
                return len(data)
            @property
            def in_waiting(self):
                return len(self.response)
            def read(self, size):
                result, self.response = self.response[:size], self.response[size:]
                return result
            def close(self):
                self.closed = True
        first, second = RespondingSerial(True), RespondingSerial()
        link = gateway.SerialLink("offline", factory=Mock(side_effect=[first, second]))
        with patch.object(gateway, "_READ_DIAG", self.diag), \
             patch.object(gateway.time, "sleep"), \
             patch.object(gateway.time, "monotonic", side_effect=itertools.count(0, 1)), \
             patch.object(gateway.STOP, "wait"):
            self.assertEqual(link.measure(), EXPECTED)
        self.assertEqual(first.commands + second.commands, list(gateway.MEASURE_COMMANDS) * 2)
        self.assertTrue(first.closed)
        self.assertFalse(second.closed)
        self.assertEqual((link.retries, link.failed_cycles, link.successful_cycles), (1, 0, 1))
        self.assertEqual(len(self.logger.events), 1)


class ActivationTests(unittest.TestCase):
    def load(self, payload, mode=stat.S_IFREG | 0o600, uid=0):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("ascii")
        with patch.object(gateway.os, "open", return_value=29) as opened, \
             patch.object(gateway.os, "fstat", return_value=SimpleNamespace(st_mode=mode, st_uid=uid)), \
             patch.object(gateway.os, "read", return_value=raw) as read, \
             patch.object(gateway.os, "close") as closed:
            result = gateway._read_diag_expiry()
        self.assertTrue(opened.call_args.args[1] & gateway.os.O_NOFOLLOW)
        closed.assert_called_once_with(29)
        return result

    def test_valid_root_owned_activation(self):
        self.assertEqual(self.load(dict(patch_id=gateway.READ_DIAG_PATCH, expires_at=1120)), 1120)

    def test_invalid_activation_never_enables(self):
        cases = [b"not json", b"x" * 513, {},
                 dict(patch_id="other", expires_at=1120),
                 dict(patch_id=gateway.READ_DIAG_PATCH, expires_at=True),
                 dict(patch_id=gateway.READ_DIAG_PATCH, expires_at=float("nan")),
                 dict(patch_id=gateway.READ_DIAG_PATCH, expires_at="1120")]
        for value in cases:
            with self.subTest(value=value):
                self.assertEqual(self.load(value), 0)

    def test_nonroot_or_writable_or_nonregular_activation_is_rejected(self):
        data = dict(patch_id=gateway.READ_DIAG_PATCH, expires_at=1120)
        for mode, uid in ((stat.S_IFREG | 0o600, 1000),
                          (stat.S_IFREG | 0o620, 0), (stat.S_IFREG | 0o602, 0),
                          (stat.S_IFDIR | 0o700, 0)):
            with self.subTest(mode=mode, uid=uid):
                self.assertEqual(self.load(data, mode, uid), 0)


class FunctionalInvarianceTests(unittest.TestCase):
    def test_existing_parsers_and_control_logic_are_byte_for_byte_ast_equal(self):
        base = ast.parse(BASEFILE.read_text())
        candidate = ast.parse(Path(gateway.__file__).read_text())
        names = {"parse", "parse_box", "read_command", "Controller", "ServiceInventory",
                 "ServiceProposal", "LiveSetpoints", "parse_manual_profiles"}
        select = lambda tree: {n.name: ast.dump(n, include_attributes=False)
                               for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))
                               and n.name in names}
        self.assertEqual(select(base), select(candidate))
        self.assertEqual(gateway.VERSION, unpatched.VERSION)
        self.assertEqual(gateway.READ_PROMPT.pattern, unpatched.READ_PROMPT.pattern)
        self.assertEqual(gateway.MEASURE_COMMANDS, unpatched.MEASURE_COMMANDS)
        self.assertEqual(gateway.PREVIEW_CEILING, unpatched.PREVIEW_CEILING)


if __name__ == "__main__":
    unittest.main()
