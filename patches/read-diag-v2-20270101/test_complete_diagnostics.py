"""Independent passive-diagnostics checks; no device or service is contacted."""
import ast
import copy
from contextlib import contextmanager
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

PACK = Path(__file__).resolve().parent
REPOSITORY = Path(os.environ.get('DUCO_DIAG_REPOSITORY', str(PACK.parents[1])))
BASE_PATH = Path(os.environ.get('DUCO_DIAG_BASELINE', str(REPOSITORY / 'gateway.py')))
BASE_TESTS = Path(os.environ.get('DUCO_DIAG_BASE_TESTS', str(REPOSITORY / 'tests')))
sys.path.append(str(BASE_TESTS))
import gateway
from test_gateway import CONTROL, EXPECTED, FakeSerial, FAN, NETWORK, SAMPLE, SENSOR

spec = importlib.util.spec_from_file_location("diag_v2_baseline", BASE_PATH)
BASELINE = importlib.util.module_from_spec(spec)
spec.loader.exec_module(BASELINE)


def _dump(node):
    return ast.dump(node, include_attributes=False)


_OBSERVED = frozenset((
    'parse', 'parse_box', 'parse_diagnostic', 'parse_service_parameters',
    'parse_manual_profiles', 'SerialLink.measure', 'SerialLink.box',
    'SerialLink.compatible', 'SerialLink.diagnostics',
    'SerialLink.read_manual_profiles', 'SerialLink.read_boost_limit',
    'Controller.inspect', 'Controller.refresh_profiles', 'Controller.command',
    'Controller.restore', 'ServiceInventory.step', 'LiveSetpoints.tick'))
_EXACT_CALLS = [
    "_diag_sample.attach(received)", "_READ_DIAG_V2.port_opened(self.ser)",
    "_READ_DIAG_V2.started()",
    "_READ_DIAG_V2.failure('SerialLink.measure', err, stage='before_retry')",
    "_READ_DIAG_V2.failure('SerialLink.diagnostics', err, stage='core_check')",
    "_READ_DIAG_V2.failure('ServiceInventory.step', err, stage='parameter_read')",
    "_READ_DIAG_V2.failure('Controller.refresh_profiles', err)",
    "_READ_DIAG_V2.comparison('manual_profiles', first, second)",
    "_READ_DIAG_V2.comparison('boost_limits', first, second)",
    """_READ_DIAG_V2.failure('SerialLink.compatible', ValueError('Compatibility mismatch'),
         details={'firmware_ok': firmware.get('firmware') == '14033.5.4.0',
                  'board_ok': board.get('board') == 'DUCO BMB-BASIC 2V3',
                  'serial_count': len(serials)})""",
    """_READ_DIAG_V2.checkpoint({
      'successful_cycles': link.successful_cycles, 'serial_retries': link.retries,
      'failed_cycles': link.failed_cycles, 'service_read_failures': inventory.failures,
      'owned': control.owned, 'verified': control.verified,
      'quiet_remaining_s': max(0, background.quiet_until - time.monotonic()),
      'good_measurements': background.good_measurements,
      'humidity': data['humidity'], 'fan_rpm': data['fan_rpm'],
      'countdown': data['countdown'], 'override_raw': data['override_raw'],
      'mode': data['mode']})""",
    """_READ_DIAG_V2.availability(last_control_avail, available, control.verified,
           control.status, announced, enabled, control.maximum is not None,
           proposals.request is not None)""",
] + ["_READ_DIAG_V2.stage(" + repr(stage) + ")" for stage in (
    'compatibility', 'core_check', 'manual_profiles', 'cache_profiles',
    'first_profile_read', 'second_profile_read', 'compare_profiles',
    'first_limit_read', 'second_limit_read', 'compare_limits',
    'firmware_read', 'board_read', 'parameter_read')]
_CALL_SIGNATURES = {_dump(ast.parse(text).body[0]) for text in _EXACT_CALLS}
_CHECKPOINT_TEXT = _EXACT_CALLS[10]
_CHECKPOINT_TRY = ast.parse(
    'try:\n    if _READ_DIAG_V2.active():\n' +
    '\n'.join('        ' + line for line in _CHECKPOINT_TEXT.splitlines()) +
    '\nexcept BaseException:\n    pass\n').body[0]
_CALL_SIGNATURES.remove(_dump(ast.parse(_CHECKPOINT_TEXT).body[0]))
_WITH_ITEM = _dump(ast.parse(
    "with _READ_DIAG_V2.exchange_scope(ser, command, read_only) as _diag_sample:\n pass"
).body[0].items[0])


class _InstrumentationOnly(ast.NodeTransformer):
    """Remove a finite, reviewed whitelist, never an arbitrary diagnostic call."""
    def __init__(self):
        self.path = []
        self.removed_calls = []
        self.removed_decorators = []
        self.removed_with = 0
        self.removed_checkpoint_blocks = 0

    def visit_ClassDef(self, node):
        self.path.append(node.name)
        node = self.generic_visit(node)
        self.path.pop()
        return node

    def visit_FunctionDef(self, node):
        qualified = '.'.join(self.path + [node.name])
        keep = []
        expected = _dump(ast.parse("@_READ_DIAG_V2.observe(" + repr(qualified) + ")\ndef f(): pass").body[0].decorator_list[0])
        for decorator in node.decorator_list:
            if qualified in _OBSERVED and _dump(decorator) == expected:
                self.removed_decorators.append(qualified)
            else:
                keep.append(decorator)
        node.decorator_list = keep
        return self.generic_visit(node)

    def visit_Expr(self, node):
        if _dump(node) in _CALL_SIGNATURES:
            self.removed_calls.append(_dump(node))
            return None
        return self.generic_visit(node)

    def visit_With(self, node):
        if len(node.items) == 1 and _dump(node.items[0]) == _WITH_ITEM:
            self.removed_with += 1
            statements = []
            for child in node.body:
                result = self.visit(child)
                if isinstance(result, list):
                    statements.extend(result)
                elif result is not None:
                    statements.append(result)
            return statements
        return self.generic_visit(node)

    def visit_Try(self, node):
        if _dump(node) == _dump(_CHECKPOINT_TRY):
            self.removed_checkpoint_blocks += 1
            return None
        return self.generic_visit(node)


def assert_v2_preserves_baseline(testcase):
    """Strictly compare every pre-existing top-level node, including constants.

    Candidate-only top-level code must match the shipped helper exactly.
    Unknown hooks, changed arguments, control-flow changes and safety constants
    therefore remain visible to the comparison.
    """
    baseline_path = BASE_PATH
    testcase.assertEqual(hashlib.sha256(baseline_path.read_bytes()).hexdigest(),
        '65dcd019fd80d939c7f1a45549c2d110847303a182857a3fb3b22a49615653dd')
    before = ast.parse(baseline_path.read_text())
    after = ast.parse(Path(gateway.__file__).read_text())
    helper = ast.parse((PACK / 'diagnostics_v2_helper.py.txt').read_text())
    helper_nodes = [_dump(node) for node in helper.body]
    baseline_normalizer = _InstrumentationOnly()
    normalized = _InstrumentationOnly()
    candidate = normalized.visit(copy.deepcopy(after))
    remaining = list(candidate.body)
    for helper_node in helper_nodes:
        matches = [index for index, node in enumerate(remaining) if _dump(node) == helper_node]
        testcase.assertEqual(len(matches), 1, 'Helper node must occur exactly once')
        remaining.pop(matches[0])
    testcase.assertEqual(_dump(ast.Module(body=remaining, type_ignores=[])), _dump(before))
    testcase.assertEqual(sorted(normalized.removed_decorators), sorted(_OBSERVED))
    testcase.assertEqual(normalized.removed_with, 1)
    testcase.assertEqual(normalized.removed_checkpoint_blocks, 1)
    testcase.assertCountEqual(normalized.removed_calls, list(_CALL_SIGNATURES))
    # A detector self-check: the normalizer never discards an unknown call or
    # an allowed hook whose arguments have acquired an extra side effect.
    for text in ("_READ_DIAG_V2.stage(dangerous())", "_READ_DIAG_V2.unknown()"):
        node = ast.parse(text).body[0]
        testcase.assertIsNotNone(baseline_normalizer.visit(node))


class Clock:
    def __init__(self):
        self.mono = 50.0
        self.wall = 1700000000.0
    def monotonic(self):
        return self.mono
    def time(self):
        return self.wall
    def advance(self, seconds):
        self.mono += seconds
        self.wall += seconds


class Log:
    def __init__(self, fail=None, callback=None):
        self.lines = []
        self.fail = fail
        self.callback = callback
    def info(self, message, *args):
        if self.fail is not None:
            raise self.fail
        self.lines.append(message % args if args else message)
        if self.callback is not None:
            self.callback()
    @property
    def events(self):
        prefix = 'DUCO_READ_DIAG_V2 '
        return [json.loads(line[len(prefix):]) for line in self.lines if line.startswith(prefix)]


@contextmanager
def active_source(diag):
    # Production decorators retain this exact owner instance at import time.
    # Activate its fields in place rather than replacing the global object.
    owner = gateway._READ_DIAG_V2
    saved = owner.__dict__.copy()
    owner.__dict__.clear()
    owner.__dict__.update(diag.__dict__)
    try:
        yield owner
    finally:
        owner.__dict__.clear()
        owner.__dict__.update(saved)


class DiagnosticTools:
    def setUp(self):
        gateway.STOP.clear()
        self.clock = Clock()
        self.log = Log()
        self.diag = gateway.ReadDiagnosticsV2(self.clock.wall + 86400,
                    self.clock.monotonic, self.clock.time, self.log)
        self.port = object()
        self.diag.port_opened(self.port)

    def tearDown(self):
        gateway.STOP.clear()

    def sample(self, command='SensorInfo', frame=b'sensorinfo\rpartial', error=None, read_only=True):
        with self.diag.exchange_scope(self.port, command, read_only) as sample:
            sample.attach(bytearray(frame))
            if error is not None:
                raise error

    def fail_read(self, command='SensorInfo', frame=b'sensorinfo\rpartial', error=None):
        error = TimeoutError('not safe to emit this arbitrary message') if error is None else error
        with self.assertRaises(type(error)) as caught:
            self.sample(command, frame, error)
        self.assertIs(caught.exception, error)


class HelperTests(DiagnosticTools, unittest.TestCase):
    def test_strict_source_invariance(self):
        assert_v2_preserves_baseline(self)

    def test_default_disabled_observer_does_not_read_any_clock(self):
        bad = Mock(side_effect=AssertionError('inactive clock was touched'))
        diag = gateway.ReadDiagnosticsV2(clock=bad, wall_time=bad, logger=self.log)
        self.assertFalse(diag.active())
        fn = diag.observe('parse')(lambda: 7)
        self.assertEqual(fn(), 7)
        with diag.exchange_scope(object(), 'SensorInfo', True) as sample:
            sample.attach(bytearray(b'private'))
        self.assertEqual(bad.call_count, 0)
        self.assertEqual(self.log.lines, [])

    def test_exact_24_hour_window_and_invalid_expiry(self):
        self.assertTrue(self.diag.active())
        for expiry in (0, True, float('nan'), float('inf'), self.clock.wall,
                       self.clock.wall + 86400.001, 'tomorrow'):
            with self.subTest(expiry=expiry):
                diag = gateway.ReadDiagnosticsV2(expiry, self.clock.monotonic, self.clock.time, self.log)
                self.assertFalse(diag.active())

    def test_monotonic_and_wall_expiry_are_both_exclusive(self):
        for axis in ('mono', 'wall'):
            clock = Clock()
            diag = gateway.ReadDiagnosticsV2(clock.wall + 86400, clock.monotonic, clock.time, self.log)
            setattr(clock, axis, getattr(clock, axis) + 86400)
            self.assertFalse(diag.active())

    def test_backward_wall_clock_cannot_extend_original_monotonic_ttl(self):
        self.clock.wall -= 3600
        self.clock.mono += 86400
        self.assertFalse(self.diag.active())

    def test_backward_monotonic_clock_disables_later_reactivation(self):
        self.clock.mono -= 1
        self.assertFalse(self.diag.active())
        self.clock.mono += 2
        self.assertFalse(self.diag.active())

    def test_restart_reuses_absolute_expiry_instead_of_granting_new_day(self):
        expiry = self.diag.expires_at
        self.clock.advance(86000)
        restarted = gateway.ReadDiagnosticsV2(expiry, self.clock.monotonic, self.clock.time, self.log)
        self.assertEqual(restarted.deadline - self.clock.mono, 400)
        self.clock.advance(400)
        self.assertFalse(restarted.active())

    def test_startup_marker_and_event_emit_once(self):
        for _ in range(10):
            self.diag.started()
        self.assertEqual(len([line for line in self.log.lines if line.startswith('DUCO_READ_DIAG_V2_ACTIVE ')]), 1)
        self.assertEqual(len([event for event in self.log.events if event['event'] == 'startup']), 1)
        event = self.log.events[0]
        self.assertEqual(event['maximum_window_s'], 86400)
        self.assertEqual((event['head_byte_limit'], event['tail_byte_limit']), (256, 128))
        self.assertFalse(event['raw_profile_included'])

    def test_scope_return_and_nested_stage_restore(self):
        @self.diag.observe('parse')
        def inner():
            self.diag.stage('parameter_read')
            self.diag.failure('parse', ValueError('secret'))
            return sentinel
        @self.diag.observe('SerialLink.measure')
        def outer():
            self.diag.stage('measurement_parse')
            result = inner()
            self.diag.failure('SerialLink.measure', ValueError('secret'))
            return result
        sentinel = object()
        self.assertIs(outer(), sentinel)
        events = self.log.events
        self.assertEqual(events[0]['scope'], 'parse')
        self.assertEqual(events[0]['stage'], 'parameter_read')
        self.assertEqual(events[1]['scope'], 'SerialLink.measure')
        self.assertEqual(events[1]['stage'], 'measurement_parse')
        self.assertEqual(self.diag._scope, 'other')
        self.assertEqual(self.diag._stage, 'entry')

    def test_scope_original_exception_object_and_chain_preserved(self):
        error = OSError('UNIQUE_SECRET')
        @self.diag.observe('parse')
        def inner():
            raise error
        @self.diag.observe('SerialLink.measure')
        def outer():
            return inner()
        with self.assertRaises(OSError) as caught:
            outer()
        self.assertIs(caught.exception, error)
        self.assertEqual([event['scope'] for event in self.log.events], ['parse', 'SerialLink.measure'])
        self.assertNotIn('UNIQUE_SECRET', '\n'.join(self.log.lines))
        self.assertEqual(self.diag._scope, 'other')

    def test_scope_chain_is_bounded_and_restored_after_deep_recursion(self):
        @self.diag.observe('parse')
        def nested(depth):
            if depth:
                return nested(depth - 1)
            self.diag.failure('parse', ValueError('not public'))
        nested(20)
        event = self.log.events[0]
        self.assertEqual(len(event['scope_chain']), 6)
        self.assertEqual(event['scope_chain'], ['parse'] * 6)
        self.assertEqual(self.diag._scope_chain, [])

    def test_observer_failure_handler_exception_cannot_replace_original_exception(self):
        error = ValueError('original validation')
        @self.diag.observe('parse')
        def original():
            raise error
        with patch.object(self.diag, 'failure', side_effect=RuntimeError('observer broke')):
            with self.assertRaises(ValueError) as caught:
                original()
        self.assertIs(caught.exception, error)

    def test_read_scope_exception_does_not_replace_original(self):
        error = InterruptedError('original interruption')
        with patch.object(self.diag, '_exchange_finished', side_effect=SystemExit('observer broke')):
            with self.assertRaises(InterruptedError) as caught:
                self.sample(error=error)
        self.assertIs(caught.exception, error)

    def test_successful_reads_keep_only_last_12_metadata_records(self):
        for index in range(15):
            self.sample(frame=b'sensorinfo\r' + str(index).encode() + b'\r> ')
        self.fail_read(frame=b'sensorinfo\r97')
        event = self.log.events[-1]
        self.assertEqual(len(event['previous_reads']), 12)
        self.assertEqual(len(self.diag._history), 12)
        for record in event['previous_reads']:
            self.assertNotIn('head_hex', record)
            self.assertNotIn('tail_hex', record)
            self.assertNotIn('raw', record)
        self.assertEqual(len([event for event in self.log.events if event['event'] == 'read_failure']), 1)

    def test_frame_capture_is_raw_exact_bounded_and_hashes_full_frame(self):
        frame = b'SensorInfo\r' + bytes(range(256)) * 3
        self.fail_read(frame=frame)
        event = self.log.events[-1]
        self.assertEqual(event['bytes'], len(frame))
        self.assertEqual(event['head_hex'], frame[:256].hex())
        self.assertEqual(event['tail_hex'], frame[-128:].hex())
        self.assertEqual(event['head_bytes'], 256)
        self.assertEqual(event['tail_bytes'], 128)
        self.assertEqual(event['frame_sha256'], hashlib.sha256(frame).hexdigest())
        self.assertFalse(event['complete_frame_in_head'])
        self.assertNotIn('\x1b', '\n'.join(self.log.lines))

    def test_sensitive_read_frames_and_free_exception_details_are_never_raw_logged(self):
        secret = b'UNIQUE_SECRET_ID_OR_NETWORK_VALUE'
        for command in ('BoardInfo', 'SwVersion', 'Network', 'Help /all', 'NodeConfigGet 1'):
            self.fail_read(command, command.encode() + b'\r' + secret)
            event = self.log.events[-1]
            self.assertNotIn('head_hex', event)
            self.assertNotIn('tail_hex', event)
        self.diag.failure('UNIQUE_SECRET_SCOPE', ValueError(secret.decode()),
                          stage='UNIQUE_SECRET_STAGE', details={'raw': secret.decode(), 'count': 2})
        encoded = '\n'.join(self.log.lines)
        self.assertNotIn(secret.decode(), encoded)
        self.assertNotIn(secret.hex(), encoded)
        self.assertNotIn('UNIQUE_SECRET_SCOPE', encoded)
        self.assertNotIn('UNIQUE_SECRET_STAGE', encoded)
        self.assertEqual(self.log.events[-1]['details'], {'count': 2})

    def test_unallowlisted_or_write_scope_does_not_capture_frame(self):
        for command, read_only in [('password UNIQUE_SECRET', True), ('SensorInfo', False)]:
            with self.assertRaises(ValueError):
                self.sample(command, b'UNIQUE_SECRET', ValueError('UNIQUE_SECRET'), read_only)
        self.assertEqual(self.log.lines, [])

    def test_numeric_comparison_exposes_only_changed_allowed_numbers(self):
        self.diag.comparison('manual_profiles',
            {'manual_low': 20, 'manual_high': 80, 'raw': 'UNIQUE_SECRET'},
            {'manual_low': 30, 'manual_high': 80, 'raw': 'UNIQUE_SECRET'})
        self.assertEqual(self.log.events[-1]['differences'], {'manual_low': {'left': 20, 'right': 30}})
        before = len(self.log.events)
        self.diag.comparison('manual_profiles', {'manual_low': True}, {'manual_low': float('nan')})
        self.diag.comparison('UNIQUE_SECRET', {'raw': 1}, {'raw': 2})
        self.assertEqual(len(self.log.events), before)
        self.assertNotIn('UNIQUE_SECRET', '\n'.join(self.log.lines))

    def test_checkpoint_is_hourly_numeric_whitelisted_and_includes_counters(self):
        self.diag.checkpoint({'serial_retries': 3, 'owned': False, 'mode': 'AUTO', 'raw': 'UNIQUE_SECRET'})
        self.diag.checkpoint({'serial_retries': 4})
        self.clock.advance(3599)
        self.diag.checkpoint({'serial_retries': 5})
        self.assertEqual(len(self.log.events), 1)
        self.clock.advance(1)
        self.diag.checkpoint({'serial_retries': 6})
        self.assertEqual(len(self.log.events), 2)
        self.assertEqual(self.log.events[-1]['serial_retries'], 6)
        self.assertIn('scoped_counters', self.log.events[-1])
        self.assertNotIn('UNIQUE_SECRET', '\n'.join(self.log.lines))

    def test_real_control_statuses_remain_visible_unknown_status_is_redacted(self):
        for status in ('checking', 'boost', 'recovering', 'recovery_pending',
                       'unsupported_hardware', 'external_override', 'external_mode'):
            self.diag.availability('online', 'offline', False, status, True, True, True, False)
            self.assertEqual(self.log.events[-1]['status'], status)
        self.diag.availability(False, True, True, 'UNIQUE_SECRET', True, True, True, False)
        self.assertEqual(self.log.events[-1]['status'], 'other')
        self.assertNotIn('UNIQUE_SECRET', '\n'.join(self.log.lines))

    def test_all_category_caps_and_global_cap_are_enforced(self):
        self.diag.started()
        for _ in range(70):
            self.fail_read()
        for _ in range(55):
            self.diag.failure('parse', ValueError('not public'))
        for _ in range(20):
            self.diag.comparison('manual_profiles', {'manual_low': 1}, {'manual_low': 2})
        for _ in range(40):
            self.diag.availability(False, True, True, 'idle', True, True, True, False)
        for hour in range(24):
            self.clock.mono = 50 + hour * 3600
            self.clock.wall = 1700000000 + hour * 3600
            self.diag.checkpoint({'serial_retries': hour})
        counts = {name: 0 for name in ('read_failure', 'operation_failure', 'comparison', 'availability', 'checkpoint', 'startup')}
        for event in self.log.events:
            counts[event['event']] += 1
        self.assertEqual(counts, {'read_failure': 64, 'operation_failure': 48,
            'comparison': 16, 'availability': 32, 'checkpoint': 24, 'startup': 1})
        self.assertLessEqual(len(self.log.lines), 192)

    def test_oversized_event_cannot_exceed_8k_or_consume_unbounded_budget(self):
        self.assertFalse(self.diag._emit('operation_failure', {'oversized': 'x' * 20000}))
        self.assertEqual(self.log.lines, [])
        self.assertEqual(self.diag._total, 0)
        self.fail_read(frame=b'sensorinfo\r' + bytes(range(256)) * 300)
        self.assertTrue(self.log.events[-1]['frame_inspection_truncated'])
        self.assertTrue(all(len(line.encode()) <= 8192 for line in self.log.lines))

    def test_reentrant_and_broken_logging_cannot_escape_or_exceed_quotas(self):
        self.log.callback = lambda: self.diag.failure('parse', ValueError('recursive'))
        self.diag.failure('parse', ValueError('first'))
        self.assertEqual(len(self.log.events), 48)
        self.log.callback = None
        for error in (RuntimeError('logger broken'), KeyboardInterrupt(), SystemExit()):
            bad = gateway.ReadDiagnosticsV2(self.clock.wall + 60,
                        self.clock.monotonic, self.clock.time, Log(fail=error))
            self.assertEqual(bad.observe('parse')(lambda: 9)(), 9)
            bad.failure('parse', ValueError('original'))
            bad.started()


class IntegrationTests(DiagnosticTools, unittest.TestCase):
    """Real current exchange/parser/methods, deterministic serial and clocks."""
    def exchange(self, module, frame, command='SensorInfo', error=None, read_only=True):
        clock = self.clock
        class Serial(FakeSerial):
            def read(self, size):
                clock.advance(8.08)
                if error is not None:
                    raise error
                return super().read(size)
        ser = Serial(frame)
        result = raised = None
        with patch.object(module.time, 'sleep'), patch.object(module.time, 'monotonic', side_effect=[0, 0, 9]):
            try:
                result = module.exchange(ser, command, read_only=read_only)
            except BaseException as exc:
                raised = exc
        return result, raised, bytes(ser.writes)

    def test_real_missing_prompt_frames_97_37_58_preserve_original_uart_and_errors(self):
        frames = [b'SensorInfo\r' + b'x' * (97-len(b'SensorInfo\r')),
                  b'SensorCtrlInfo\r  LOG DATA LOST (4)\r  ',
                  b'SensorCtrlInfo\r  [SENSOR CTRL] INFO\r  LOG DATA LOST (3)\r  ']
        for frame in frames:
            with self.subTest(length=len(frame)):
                self.setUp()
                command = 'SensorInfo' if len(frame) == 97 else 'SensorCtrlInfo'
                expected = self.exchange(BASELINE, frame, command)
                self.clock = Clock()
                self.diag = gateway.ReadDiagnosticsV2(self.clock.wall+86400,
                    self.clock.monotonic, self.clock.time, self.log)
                with active_source(self.diag):
                    actual = self.exchange(gateway, frame, command)
                self.assertEqual(type(actual[1]), type(expected[1]))
                self.assertEqual(str(actual[1]), str(expected[1]))
                self.assertEqual(actual[2], expected[2])
                event = [item for item in self.log.events if item['event'] == 'read_failure'][-1]
                self.assertEqual(event['bytes'], len(frame))
                self.assertEqual(event['head_hex'], frame.hex())
                self.assertEqual(event['frame_sha256'], hashlib.sha256(frame).hexdigest())
                self.assertFalse(event['prompt_at_end'])
                self.assertAlmostEqual(event['duration_s'], 8.08)

    def test_real_read_io_exception_object_survives_all_observers(self):
        error = OSError('UNIQUE_SECRET_IO')
        with active_source(self.diag):
            actual = self.exchange(gateway, b'', error=error)
        self.assertIs(actual[1], error)
        self.assertEqual(actual[2], b'SensorInfo\r\n')
        self.assertNotIn('UNIQUE_SECRET_IO', '\n'.join(self.log.lines))

    def test_real_success_with_leading_zero_values_and_normal_headers_is_unchanged(self):
        value = SENSOR.replace('4732', '004732').replace('sensorinfo\r', 'sensorinfo\r  [SENSOR] INFO\r')
        with active_source(self.diag), patch.object(gateway.time, 'sleep'):
            actual = gateway.read_command(FakeSerial(value.encode('ascii', 'replace')), 'SensorInfo')
            parsed = gateway.parse(actual, FAN, NETWORK, CONTROL)
        self.assertEqual(parsed, EXPECTED)
        self.assertEqual(self.log.events, [])

    def test_real_bad_echo_interrupted_frame_and_ui_suffix_keep_original_rejection(self):
        cases = [('wrongcommand\r  RH : 4732\r> ', ValueError),
                 (SENSOR.replace('  TEMP', '> \r  TEMP'), ValueError),
                 (SENSOR.rstrip() + '\x1b[0m', TimeoutError)]
        for text, error_type in cases:
            with self.subTest(case=error_type.__name__):
                self.setUp()
                frame = text.encode('ascii', 'replace')
                expected = self.exchange(BASELINE, frame)
                self.clock = Clock()
                self.diag = gateway.ReadDiagnosticsV2(self.clock.wall+86400,
                    self.clock.monotonic, self.clock.time, self.log)
                with active_source(self.diag):
                    actual = self.exchange(gateway, frame)
                self.assertIsInstance(actual[1], error_type)
                self.assertEqual(type(actual[1]), type(expected[1]))
                self.assertEqual(str(actual[1]), str(expected[1]))
                self.assertEqual(actual[2], expected[2])

    def test_real_oversized_response_and_broken_logger_preserve_original_errors(self):
        frame = b'SensorInfo\r' + b'x' * 17000
        # Feed the oversized response in one existing read call.
        class Serial(FakeSerial):
            def read(self, size):
                result, self.response = self.response, b''
                return result
        self.log.fail = SystemExit('diagnostic logger broke')
        with active_source(self.diag), patch.object(gateway.time, 'sleep'):
            with self.assertRaisesRegex(ValueError, 'Te groot antwoord'):
                gateway.read_command(Serial(frame), 'SensorInfo')

    def test_real_profile_comparison_records_changed_number_and_exact_failure_stage(self):
        from test_control import PROFILE
        link = gateway.SerialLink('offline')
        link.ser = Mock()
        link.identity = 'a' * 64
        marker = Mock()
        marker.exists.return_value = False
        control = gateway.Controller(link, marker, True, self.clock.monotonic, Mock())
        changed = PROFILE.replace('50 %    [15', '55 %    [15')
        with active_source(self.diag), patch.object(link, 'compatible', return_value=True), \
             patch.object(gateway, 'read_command', side_effect=['CoreGetError\rNo error\r> ', PROFILE, changed]) as read:
            self.assertFalse(control.refresh_profiles())
        self.assertEqual(read.call_count, 3)
        self.assertTrue(control.profiles_failed)
        self.assertFalse(control.verified)
        self.assertEqual(control.profiles_retry_at, self.clock.mono + gateway.PROFILE_RETRY_INTERVAL)
        comparison = next(event for event in self.log.events if event['event'] == 'comparison')
        self.assertEqual(comparison['differences'], {'manual_middle': {'left': 50, 'right': 55}})
        failed = [event for event in self.log.events if event['event'] == 'operation_failure']
        self.assertTrue(any(event['scope'] == 'SerialLink.read_manual_profiles' and
                            event['stage'] == 'compare_profiles' and
                            event['reason'] == 'profile_reads_inconsistent' for event in failed))
        self.assertTrue(any(event['operation'] == 'Controller.refresh_profiles' and
                            event['stage'] == 'manual_profiles' for event in failed))

    def test_real_profile_refresh_localizes_compatibility_core_and_manual_errors(self):
        cases = [('compatibility', False, 'CoreGetError\rNo error\r> ', None, 'profile_board_unsupported'),
                 ('core_check', True, 'CoreGetError\rError\r> ', None, 'profile_core_unhealthy'),
                 ('manual_profiles', True, 'CoreGetError\rNo error\r> ',
                  ValueError('Invalid manual profile values'), 'profile_values_invalid')]
        for stage, compatible, core, error, reason in cases:
            with self.subTest(stage=stage):
                self.setUp()
                link = Mock(ser=object(), identity='a' * 64)
                link.compatible.return_value = compatible
                link.read_manual_profiles.side_effect = error
                marker = Mock()
                marker.exists.return_value = False
                control = gateway.Controller(link, marker, True, self.clock.monotonic, Mock())
                with active_source(self.diag), patch.object(gateway, 'read_command', return_value=core):
                    self.assertFalse(control.refresh_profiles())
                event = [event for event in self.log.events if event['event'] == 'operation_failure'][-1]
                self.assertEqual(event['operation'], 'Controller.refresh_profiles')
                self.assertEqual(event['stage'], stage)
                self.assertEqual(event['reason'], reason)
                link.close.assert_called_once()

    def test_real_limit_comparison_keeps_two_reads_and_same_validation_error(self):
        from test_service_inventory import FAN as PARAMETERS
        link = gateway.SerialLink('offline')
        with active_source(self.diag), patch.object(link, 'open'), \
             patch.object(gateway, 'read_command', side_effect=[PARAMETERS, PARAMETERS.replace('62 [%]', '80 [%]')]) as read:
            with self.assertRaisesRegex(ValueError, 'Fan limits inconsistent'):
                link.read_boost_limit()
        self.assertEqual(read.call_count, 2)
        event = next(event for event in self.log.events if event['event'] == 'comparison')
        self.assertEqual(event['differences'], {'MAX HIGH LEVEL': {'left': 62, 'right': 80}})
        self.assertEqual(event['stage'], 'compare_limits')

    def test_real_manual_second_read_still_defers_to_queued_command(self):
        from test_control import PROFILE
        link = gateway.SerialLink('offline')
        cancelled = Mock(side_effect=[False, True])
        with active_source(self.diag), patch.object(link, 'open'), \
             patch.object(gateway, 'read_command', return_value=PROFILE) as read:
            with self.assertRaises(InterruptedError):
                link.read_manual_profiles(cancelled=cancelled)
        self.assertEqual(read.call_count, 1)
        self.assertEqual([event for event in self.log.events if event['event'] == 'comparison'], [])


class CheckpointBlockTests(unittest.TestCase):
    def execute_block(self, active, **overrides):
        # Execute the actual production block; do not reproduce its decisions.
        tree = ast.parse(Path(gateway.__file__).read_text())
        matches = [node for node in ast.walk(tree) if isinstance(node, ast.Try)
                   and _dump(node) == _dump(_CHECKPOINT_TRY)]
        self.assertEqual(len(matches), 1)
        function = ast.FunctionDef(name='execute', args=ast.arguments(posonlyargs=[], args=[],
            kwonlyargs=[], kw_defaults=[], defaults=[]), body=[copy.deepcopy(matches[0]),
            ast.Return(value=ast.Constant(True))], decorator_list=[])
        module = ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[]))
        diag = Mock()
        diag.active.side_effect = active if isinstance(active, BaseException) else None
        diag.active.return_value = active
        forbidden = Mock()
        forbidden.monotonic.side_effect = AssertionError('checkpoint clock touched')
        class NoAttributes:
            def __getattribute__(self, name):
                raise AssertionError('checkpoint argument touched')
        environment = dict(_READ_DIAG_V2=diag, time=forbidden, max=max,
            link=NoAttributes(), inventory=NoAttributes(), control=NoAttributes(),
            background=NoAttributes(), data={})
        environment.update(overrides)
        exec(compile(module, '<actual-checkpoint-block>', 'exec'), environment)
        self.assertTrue(environment['execute']())
        return diag, forbidden

    def test_inactive_checkpoint_does_not_evaluate_any_clock_or_data_argument(self):
        diag, timer = self.execute_block(False)
        timer.monotonic.assert_not_called()
        diag.checkpoint.assert_not_called()

    def test_active_bad_observer_or_argument_cannot_escape_into_control_loop(self):
        self.execute_block(True)
        self.execute_block(SystemExit('observer failed'))

    def test_active_missing_measurement_field_or_clock_failure_cannot_escape(self):
        values = SimpleNamespace(successful_cycles=1, retries=0, failed_cycles=0,
            failures=0, owned=False, verified=True, quiet_until=60, good_measurements=2)
        timer = SimpleNamespace(monotonic=lambda: 50)
        self.execute_block(True, link=values, inventory=values, control=values,
            background=values, time=timer, data={})
        timer = Mock()
        timer.monotonic.side_effect = OSError('clock failed')
        self.execute_block(True, link=values, inventory=values, control=values,
            background=values, time=timer, data=dict(EXPECTED))


class ActivationTests(unittest.TestCase):
    def load(self, payload, *, uid=0, mode=stat.S_IFREG | 0o600, declared_size=None):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode('ascii')
        info = SimpleNamespace(st_mode=mode, st_uid=uid,
                               st_size=len(raw) if declared_size is None else declared_size)
        with patch.object(gateway.os, 'open', return_value=31) as opened, \
             patch.object(gateway.os, 'fstat', return_value=info), \
             patch.object(gateway.os, 'read', return_value=raw), \
             patch.object(gateway.os, 'close') as closed, \
             patch.object(gateway.time, 'time', return_value=1700000000):
            result = gateway._read_diag_v2_expiry()
        self.assertEqual(opened.call_args.args[0], gateway.READ_DIAG_V2_ACTIVATION)
        self.assertTrue(opened.call_args.args[1] & gateway.os.O_NOFOLLOW)
        self.assertTrue(opened.call_args.args[1] & gateway.os.O_NONBLOCK)
        closed.assert_called_once_with(31)
        return result

    def test_new_private_activation_path_and_old_two_hour_path_stay_distinct(self):
        self.assertEqual(str(gateway.READ_DIAG_V2_ACTIVATION), '/run/duco-read-diag-20270101-v2.json')
        self.assertEqual(str(gateway.READ_DIAG_ACTIVATION), '/run/duco-read-diag-20270101.json')
        self.assertEqual(self.load(dict(patch_id=gateway.READ_DIAG_V2_PATCH,
            expires_at=1700000000+86400)), 1700000000+86400)

    def test_activation_rejects_unsafe_owner_permissions_size_schema_and_expiry(self):
        valid = dict(patch_id=gateway.READ_DIAG_V2_PATCH, expires_at=1700000060)
        for kwargs in (dict(uid=1000), dict(mode=stat.S_IFREG | 0o620),
                       dict(mode=stat.S_IFREG | 0o602), dict(mode=stat.S_IFDIR | 0o700),
                       dict(declared_size=0), dict(declared_size=513), dict(declared_size=1)):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.load(valid, **kwargs), 0)
        for value in (b'not JSON', {}, [], dict(valid, patch_id='wrong'),
                      dict(valid, expires_at=True), dict(valid, expires_at=float('nan')),
                      dict(valid, expires_at=1700000000+86401), dict(valid, expires_at=1700000000)):
            with self.subTest(value=value):
                self.assertEqual(self.load(value), 0)


if __name__ == '__main__':
    unittest.main()
