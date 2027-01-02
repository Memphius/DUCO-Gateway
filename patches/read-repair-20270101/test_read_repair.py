"""Synthetic offline safety/transport checks for the targeted read repair.

All input frames below are constructed test data. These tests do not replay
private household logs or claim to reconstruct an unrecorded real reply.

Use the repair candidate first on PYTHONPATH. Every serial port and clock here
is synthetic; no production serial, MQTT or service object is opened.
"""
from collections import deque
from contextlib import contextmanager, ExitStack
import json
import unittest
from unittest.mock import patch

import gateway as gw


class Clock:
    def __init__(self):
        self.value = 100.0

    def now(self):
        return self.value

    def advance(self, seconds):
        self.value += max(0.0, seconds)


class ScriptPort:
    """Emit prescribed chunks only after a full command has been transmitted."""
    def __init__(self, clock, responses):
        self.clock = clock
        self.responses = deque((command, list(chunks)) for command, chunks in responses)
        self.pending = deque()
        self.command_bytes = bytearray()
        self.writes = bytearray()
        self.commands = []
        self.read_calls = 0
        self.resets = 0
        self.closed = False
        self.on_read = None

    def reset_input_buffer(self):
        self.resets += 1
        self.pending.clear()

    def reset_output_buffer(self):
        pass

    @property
    def in_waiting(self):
        return len(self.pending[0]) if self.pending else 0

    def write(self, data):
        if self.closed:
            raise AssertionError('The gateway wrote to a closed fake port')
        self.writes.extend(data)
        self.command_bytes.extend(data)
        if self.command_bytes.endswith(b'\r\n'):
            command = bytes(self.command_bytes[:-2]).decode('ascii')
            self.command_bytes.clear()
            self.commands.append(command)
            if not self.responses:
                raise AssertionError('Unplanned serial command: ' + command)
            expected, chunks = self.responses.popleft()
            if command != expected:
                raise AssertionError('Unexpected command: ' + command)
            self.pending.extend(bytes(chunk) for chunk in chunks)
        return len(data)

    def read(self, size):
        self.read_calls += 1
        self.clock.advance(0.025)
        if self.on_read:
            self.on_read(self)
        if not self.pending:
            self.clock.advance(0.1)
            return b''
        chunk = self.pending.popleft()
        if isinstance(chunk, BaseException):
            raise chunk
        result, remainder = chunk[:size], chunk[size:]
        if remainder:
            self.pending.appendleft(remainder)
        return result

    def close(self):
        self.closed = True


@contextmanager
def offline_time(clock):
    with ExitStack() as stack:
        stack.enter_context(patch.object(gw.time, 'monotonic', clock.now))
        stack.enter_context(patch.object(gw.time, 'sleep', clock.advance))
        stack.enter_context(patch.object(gw.STOP, 'wait', side_effect=clock.advance))
        yield


class ReadRepairTests(unittest.TestCase):
    def setUp(self):
        gw.STOP.clear()
        self.clock = Clock()

    def tearDown(self):
        gw.STOP.clear()

    def exchange(self, chunks, command='SensorInfo', **options):
        port = ScriptPort(self.clock, [(command, chunks)])
        with offline_time(self.clock):
            value = gw.exchange(port, command, char_delay=0, read_only=True, **options)
        return value, port

    def lost_error(self):
        error = getattr(gw, 'ReadDataLostError', None)
        self.assertIsNotNone(error, 'Repair must define ReadDataLostError')
        self.assertTrue(issubclass(error, ValueError))
        return error

    def test_loss_marker_fails_before_timeout_without_waiting_for_counter_or_prompt(self):
        error_type = self.lost_error()
        port = ScriptPort(self.clock, [('SensorInfo', [
            b'SensorInfo\r  RH : 5000\r  LOG DATA ', b'LOST',
            b' (1)\r  ', b'\r> ',
        ])])
        started = self.clock.now()
        with offline_time(self.clock), self.assertRaises(error_type):
            gw.read_command(port, 'SensorInfo')
        self.assertLess(self.clock.now() - started, 1.0)
        self.assertEqual(port.read_calls, 2)
        self.assertEqual(port.commands, ['SensorInfo'])
        self.assertEqual(b''.join(port.pending), b' (1)\r  \r> ')

    def test_marker_detection_survives_every_split_and_preserves_no_prompt_guard(self):
        error_type = self.lost_error()
        for marker in (b'LOG DATA LOST', b'LOGDATA LOST'):
            for split in range(1, len(marker)):
                with self.subTest(marker=marker, split=split):
                    self.clock = Clock()
                    with self.assertRaises(error_type):
                        self.exchange([b'SensorInfo\r  ' + marker[:split], marker[split:]])
                    self.assertLess(self.clock.now(), 101.0)

    def test_case_insensitive_loss_rejection_matches_existing_cli_policy(self):
        error_type = self.lost_error()
        for marker in (b'LOG DATA LOST', b'log data lost', b'LoG DaTa LoSt',
                       b'LOGDATA LOST', b'logdata lost'):
            with self.subTest(marker=marker), self.assertRaises(error_type):
                self.exchange([b'SensorInfo\r  ' + marker])

    def test_prompt_does_not_make_loss_marked_frame_acceptable(self):
        error_type = self.lost_error()
        for command in ('SensorInfo', 'SensorCtrlInfo', 'VentCtrlParaGet', 'NodeConfigGet 1'):
            with self.subTest(command=command), self.assertRaises(error_type):
                self.exchange([(command + '\r  normal body\r  LOG DATA LOST (1)\r> ').encode()],
                              command=command)

    def test_incomplete_marker_still_requires_prompt_and_uses_original_timeout(self):
        error_type = self.lost_error()
        started = self.clock.now()
        try:
            self.exchange([b'SensorInfo\r  LOG DATA LOS'], timeout=0.5)
        except BaseException as error:
            self.assertIs(type(error), TimeoutError)
            self.assertNotIsInstance(error, error_type)
        else:
            self.fail('An incomplete response was accepted')
        self.assertGreaterEqual(self.clock.now() - started, 0.5)

    def test_valid_reply_still_accepts_leading_prompt_and_indented_final_prompt(self):
        value, port = self.exchange([b'\r> \r', b'SensorInfo\r  RH : 5000\r  ', b'\r \t> '])
        self.assertIn('RH : 5000', value)
        self.assertEqual(port.commands, ['SensorInfo'])

    def test_bad_echo_duplicate_echo_and_interior_prompt_remain_rejected(self):
        cases = (
            b'OtherCommand\r body\r> ',
            b'SensorInfo\r body\rSensorInfo\r> ',
            b'SensorInfo\r first\r>\r second\r> ',
            b'SensorInfo\r body\r Unknown Cmd\r> ',
            b'SensorInfo\r body\r Incorrect Cmd Arguments\r> ',
        )
        for frame in cases:
            with self.subTest(frame=frame), self.assertRaises(ValueError):
                self.exchange([frame])

    def test_ascii_suffix_after_prompt_is_not_accepted_as_complete_reply(self):
        with self.assertRaises(TimeoutError):
            self.exchange([b'SensorInfo\r body\r> \x1b[0m'], timeout=0.5)

    def test_received_io_error_object_is_not_replaced_or_replayed(self):
        error = OSError('synthetic receive failure')
        port = ScriptPort(self.clock, [('SensorInfo', [])])
        port.on_read = lambda _port: (_ for _ in ()).throw(error)
        with offline_time(self.clock), self.assertRaises(OSError) as caught:
            gw.read_command(port, 'SensorInfo')
        self.assertIs(caught.exception, error)
        self.assertEqual(port.commands, ['SensorInfo'])

    def test_short_write_does_not_repeat_or_read_a_response(self):
        port = ScriptPort(self.clock, [])
        writes = []
        port.write = lambda data: writes.append(data) or 0
        with offline_time(self.clock), self.assertRaises(OSError):
            gw.read_command(port, 'SensorInfo')
        self.assertEqual(writes, [b'S'])
        self.assertEqual(port.read_calls, 0)

    def test_stopping_during_partial_frame_never_turns_it_into_a_valid_reply(self):
        port = ScriptPort(self.clock, [('SensorInfo', [b'SensorInfo\r incomplete', b'\r> '])])
        port.on_read = lambda _port: gw.STOP.set()
        with offline_time(self.clock), self.assertRaises(TimeoutError):
            gw.read_command(port, 'SensorInfo')
        self.assertEqual(port.read_calls, 1)
        self.assertEqual(port.commands, ['SensorInfo'])

    def test_cleanup_path_keeps_existing_stop_override(self):
        gw.STOP.set()
        value, port = self.exchange([b'SensorInfo\r body\r> '], cleanup=True)
        self.assertIn('body', value)
        self.assertEqual(port.read_calls, 1)

    def test_console_setter_cannot_enter_either_read_only_api(self):
        commands = ('CoreLogLevel', 'CoreLogLevel 0x10', 'CoreLogLevel 0xFF',
                    'CoreLogLevel 16', 'SensorInfo\rCoreLogLevel 0x10')
        for command in commands:
            with self.subTest(command=command):
                port = ScriptPort(self.clock, [])
                with self.assertRaises(ValueError):
                    gw.read_command(port, command)
                self.assertEqual(port.writes, b'')
                with self.assertRaises(ValueError):
                    gw.exchange(port, command, read_only=True)
                self.assertEqual(port.writes, b'')


MEASUREMENT_FRAMES = {
    'SensorInfo': b'SensorInfo\r  RH : 5000\r  TEMP : 200\r> ',
    'FanSpeed': b'FanSpeed\r  FanSpeed: Actual 500 - Filtered 490\r> ',
    'Network': b'Network\rnode|type|ovrl|stat|trgt|cntdwn\r1|BOX|255|AUTO|10|0\r> ',
    'SensorCtrlInfo': b'SensorCtrlInfo\r  Hum output req : 10\r> ',
}
EXPECTED_MEASUREMENT = dict(humidity=50.0, temperature=20.0, fan_rpm=500,
    fan_rpm_filtered=490, target_percent=10, humidity_request=10, mode='AUTO',
    countdown=0, override_raw=255)


class MeasurementRecoveryTests(unittest.TestCase):
    setUp = ReadRepairTests.setUp
    tearDown = ReadRepairTests.tearDown
    lost_error = ReadRepairTests.lost_error

    def fake_open(self, link, ports):
        remaining = deque(ports)
        opens = []
        def open_existing_fake():
            if link.ser is None:
                self.assertTrue(remaining, 'Unexpected additional serial reconnect')
                link.ser = remaining.popleft()
                opens.append(link.ser)
            return link.ser
        return open_existing_fake, remaining, opens

    def test_loss_then_late_prompt_is_discarded_before_fresh_full_cycle(self):
        self.lost_error()
        failed = ScriptPort(self.clock, [('SensorInfo', [
            b'SensorInfo\r  RH : 5000\r  LOG DATA LOST',
            b' (1)\r> \rNetwork\rSTALE BODY\r> ',
        ])])
        good = ScriptPort(self.clock, [(c, [MEASUREMENT_FRAMES[c]]) for c in gw.MEASURE_COMMANDS])
        # Model late bytes already queued by the bridge when the new handle opens.
        good.pending.append(b' (1)\r> \rNetwork\rSTALE BODY\r> ')
        link = gw.SerialLink('/unused-offline-test-port')
        opened, remaining, opens = self.fake_open(link, [failed, good])
        with patch.object(link, 'open', side_effect=opened), offline_time(self.clock):
            result = link.measure()
        self.assertEqual(result, EXPECTED_MEASUREMENT)
        self.assertEqual(opens, [failed, good])
        self.assertFalse(remaining)
        self.assertTrue(failed.closed)
        self.assertEqual(failed.commands, ['SensorInfo'])
        self.assertEqual(good.commands, list(gw.MEASURE_COMMANDS))
        self.assertEqual((link.retries, link.successful_cycles, link.failed_cycles), (1, 1, 0))
        self.assertIs(link.ser, good)

    def test_late_old_reply_after_reset_cannot_be_accepted_as_retry_measurement(self):
        self.lost_error()
        failed = ScriptPort(self.clock, [('SensorInfo', [b'SensorInfo\rLOG DATA LOST'])])
        stale = ScriptPort(self.clock, [('SensorInfo', [
            b' (1)\r> ', MEASUREMENT_FRAMES['SensorInfo'],
        ])])
        link = gw.SerialLink('/unused-offline-test-port')
        opened, remaining, opens = self.fake_open(link, [failed, stale])
        with patch.object(link, 'open', side_effect=opened), offline_time(self.clock):
            with self.assertRaises(ValueError):
                link.measure()
        self.assertEqual(opens, [failed, stale])
        self.assertFalse(remaining)
        self.assertIsNone(link.ser)
        self.assertEqual(stale.commands, ['SensorInfo'])
        self.assertTrue(stale.closed)
        self.assertEqual((link.retries, link.failed_cycles, link.successful_cycles), (1, 1, 0))

    def test_two_loss_frames_keep_existing_one_retry_and_fail_cycle(self):
        error_type = self.lost_error()
        ports = [ScriptPort(self.clock, [('SensorInfo', [b'SensorInfo\rLOG DATA LOST'])])
                 for _ in range(2)]
        link = gw.SerialLink('/unused-offline-test-port')
        opened, remaining, opens = self.fake_open(link, ports)
        with patch.object(link, 'open', side_effect=opened), offline_time(self.clock):
            with self.assertRaises(error_type):
                link.measure()
        self.assertFalse(remaining)
        self.assertEqual(opens, ports)
        self.assertIsNone(link.ser)
        self.assertTrue(all(port.closed for port in ports))
        self.assertEqual([port.commands for port in ports], [['SensorInfo'], ['SensorInfo']])
        self.assertEqual((link.retries, link.failed_cycles, link.successful_cycles), (1, 1, 0))

    def test_stop_before_measurement_opens_no_port(self):
        gw.STOP.set()
        link = gw.SerialLink('/unused-offline-test-port')
        with patch.object(link, 'open') as opened:
            with self.assertRaises(InterruptedError):
                link.measure()
        opened.assert_not_called()

    def test_stop_after_loss_prevents_second_attempt(self):
        self.lost_error()
        port = ScriptPort(self.clock, [('SensorInfo', [b'SensorInfo\rLOG DATA LOST'])])
        port.on_read = lambda _port: gw.STOP.set()
        link = gw.SerialLink('/unused-offline-test-port')
        opened, remaining, opens = self.fake_open(link, [port])
        with patch.object(link, 'open', side_effect=opened), offline_time(self.clock):
            with self.assertRaises(InterruptedError):
                link.measure()
        self.assertEqual(opens, [port])
        self.assertEqual(port.commands, ['SensorInfo'])
        self.assertTrue(port.closed)
        self.assertIsNone(link.ser)


class LossReportingTests(unittest.TestCase):
    setUp = ReadRepairTests.setUp
    tearDown = ReadRepairTests.tearDown
    lost_error = ReadRepairTests.lost_error

    def test_dedicated_failure_has_fixed_command_and_received_length(self):
        error_type = self.lost_error()
        frame = b'SensorInfo\r  LOG DATA LOST'
        port = ScriptPort(self.clock, [('SensorInfo', [frame])])
        with offline_time(self.clock), self.assertRaises(error_type) as caught:
            gw.read_command(port, 'SensorInfo')
        self.assertEqual(str(caught.exception), f'SensorInfo: LOG DATA LOST ({len(frame)} bytes)')
        self.assertEqual(gw.safe_read_detail(caught.exception),
                         f' (SensorInfo: LOG DATA LOST ({len(frame)} bytes))')

    def test_safe_detail_refuses_unallowlisted_or_free_text(self):
        error_type = self.lost_error()
        for text in ('CoreLogLevel 0x10: LOG DATA LOST (12 bytes)',
                     'UNIQUE_SECRET: LOG DATA LOST (12 bytes)',
                     'SensorInfo: LOG DATA LOST (12 bytes) UNIQUE_SECRET',
                     'SensorInfo: LOG DATA LOST (-1 bytes)'):
            with self.subTest(text=text):
                self.assertEqual(gw.safe_read_detail(error_type(text)), '')

    def test_write_path_retains_original_rejection_without_early_read_error(self):
        error_type = self.lost_error()
        command = 'NodeSetOverrule 1 25'
        port = ScriptPort(self.clock, [(command, [
            (command + '\rLOG DATA LOST').encode(), b' (1)\r> ',
        ])])
        with offline_time(self.clock), self.assertRaises(ValueError) as caught:
            gw.exchange(port, command, char_delay=0, read_only=False)
        self.assertNotIsInstance(caught.exception, error_type)
        self.assertEqual(port.commands, [command])
        self.assertEqual(port.read_calls, 2)

    def test_v2_keeps_raw_loss_flags_and_does_not_mislabel_as_timeout(self):
        error_type = self.lost_error()
        class Logger:
            def __init__(self):
                self.lines = []
            def info(self, message, *args):
                self.lines.append(message % args if args else message)
        logger = Logger()
        wall = lambda: 1700000000 + self.clock.now()
        diag = gw.ReadDiagnosticsV2(wall() + 60, self.clock.now, wall, logger)
        frame = b'SensorInfo\r  RH : 5000\r  LOG DATA LOST'
        port = ScriptPort(self.clock, [('SensorInfo', [frame, b' (1)\r> '])])
        diag.port_opened(port)
        with patch.object(gw, '_READ_DIAG_V2', diag), \
             patch.object(gw._READ_DIAG, 'timeout') as old_timeout, offline_time(self.clock):
            with self.assertRaises(error_type):
                gw.read_command(port, 'SensorInfo')
        old_timeout.assert_not_called()
        prefix = 'DUCO_READ_DIAG_V2 '
        events = [json.loads(line[len(prefix):]) for line in logger.lines if line.startswith(prefix)]
        failures = [event for event in events if event['event'] == 'read_failure']
        self.assertEqual(len(failures), 1)
        event = failures[0]
        self.assertEqual(event['reason'], 'logdata_lost')
        self.assertTrue(event['logdata_lost'])
        self.assertFalse(event['prompt_at_end'])
        self.assertTrue(event['echo_matches'])
        self.assertEqual(event['bytes'], len(frame))
        self.assertEqual(event['head_hex'], frame.hex())
        self.assertLess(event['duration_s'], 1.0)
        self.assertNotEqual(event['error_type'], 'TimeoutError')


if __name__ == '__main__':
    unittest.main()
