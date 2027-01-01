import unittest
from unittest.mock import Mock, patch
import gateway
from test_gateway import EXPECTED, SAMPLE


class V020Tests(unittest.TestCase):
    def setUp(self):
        gateway.STOP.clear()

    def test_allowed_diagnostics_and_privacy(self):
        self.assertEqual(gateway.parse_diagnostic("SwVersion", "swversion\r  14033.5.4.0\r  built @ Feb 22 2018\r> "), {"firmware": "14033.5.4.0"})
        self.assertEqual(gateway.parse_diagnostic("BoardInfo", "BoardInfo\r Serial : PRIVATE\r Board : DUCO BMB-BASIC   2V3\r DevId : PRIVATE\r> "), {"board": "DUCO BMB-BASIC 2V3"})
        self.assertEqual(gateway.parse_diagnostic("CoreGetError", "coregeterror\r No error\r Done\r> "), {"core_status": "no_error"})
        self.assertEqual(gateway.parse_diagnostic("CoreGetError", "coregeterror\r unexpected content\r> "), {"core_status": "unknown"})
        self.assertEqual(gateway.parse_diagnostic("Help /all", "SensorInfo\r FanSpeed\r Reset\r PRIVATE\r> "), {"read_commands": "SensorInfo, FanSpeed"})

    @patch("gateway.STOP.wait")
    @patch("gateway.read_command", side_effect=SAMPLE * 2)
    def test_serial_reused(self, read, wait):
        serial = Mock()
        factory = Mock(return_value=serial)
        link = gateway.SerialLink("test", factory)
        self.assertEqual(link.measure(), EXPECTED)
        self.assertEqual(link.measure(), EXPECTED)
        factory.assert_called_once()
        link.close()
        serial.close.assert_called_once()

    @patch("gateway.STOP.wait")
    @patch("gateway.read_command", side_effect=[TimeoutError(), *SAMPLE])
    def test_serial_retry_reopens(self, read, wait):
        first, second = Mock(), Mock()
        factory = Mock(side_effect=[first, second])
        link = gateway.SerialLink("test", factory)
        self.assertEqual(link.measure(), EXPECTED)
        first.close.assert_called_once()
        self.assertEqual(factory.call_count, 2)
        self.assertEqual(link.retries, 1)
        self.assertEqual(link.failed_cycles, 0)
        link.close()

    @patch("gateway.STOP.wait")
    @patch("gateway.read_command", side_effect=[TimeoutError(), TimeoutError()])
    def test_two_failures_no_stale_result(self, read, wait):
        first, second = Mock(), Mock()
        link = gateway.SerialLink("test", Mock(side_effect=[first, second]))
        with self.assertRaises(TimeoutError):
            link.measure()
        self.assertEqual(link.failed_cycles, 1)
        self.assertIsNone(link.ser)
        first.close.assert_called_once()
        second.close.assert_called_once()

    @patch("gateway.STOP.wait")
    @patch("gateway.read_command", side_effect=["swversion\r  14033.5.4.0\r> ", TimeoutError()])
    def test_diagnostics_fail_independently(self, read, wait):
        serial = Mock()
        link = gateway.SerialLink("test", Mock(return_value=serial))
        self.assertEqual(link.diagnostics(), {"firmware": "14033.5.4.0"})
        self.assertIsNone(link.ser)
        self.assertEqual(link.failed_cycles, 0)

    def test_discovery_no_command_topic(self):
        original = dict(gateway.discovery_payloads())
        extra = dict(gateway.diagnostic_payloads())
        self.assertEqual(len(original), 8)
        self.assertEqual(len(extra), 8)
        self.assertTrue(set(original).isdisjoint(extra))
        for payload in extra.values():
            self.assertEqual(payload["entity_category"], "diagnostic")
            self.assertEqual(payload["device"]["identifiers"], ["duco_gateway_v1"])
            self.assertNotIn("command_topic", payload)


if __name__ == "__main__":
    unittest.main()

class V116SerialTests(unittest.TestCase):
    def setUp(self):
        gateway.STOP.clear()

    @patch('gateway.exchange', return_value='sensorinfo\r> ')
    def test_read_pacing_is_allowlisted_only(self, exchange):
        gateway.read_command(object(), 'SensorInfo')
        self.assertEqual(exchange.call_args.kwargs, {'char_delay': 0.008, 'read_only': True})
        with self.assertRaises(ValueError):
            gateway.read_command(object(),'DataSave')
        self.assertEqual(exchange.call_count, 1)

    @patch('gateway.time.sleep')
    def test_indented_read_prompt_remains_complete_frame(self, sleep):
        from test_gateway import FakeSerial, SENSOR
        reply = SENSOR.replace('\r> ', '\r  > \r\n').encode('ascii', 'replace')
        result = gateway.read_command(FakeSerial(reply), 'SensorInfo')
        self.assertIn('RH : 4732', result)
        self.assertIn('TEMP : 188', result)

    @patch('gateway.time.sleep')
    def test_extra_prompt_with_following_body_rejected(self, sleep):
        from test_gateway import FakeSerial, SENSOR
        reply = SENSOR.replace('  TEMP', '> \r  TEMP').encode('ascii', 'replace')
        with self.assertRaises(ValueError):
            gateway.read_command(FakeSerial(reply), 'SensorInfo')

    @patch('gateway.time.sleep')
    def test_incomplete_response_never_accepted(self, sleep):
        from test_gateway import FakeSerial, SENSOR
        with patch('gateway.time.monotonic', side_effect=[0, 0, 9]):
            with self.assertRaises(TimeoutError):
                gateway.read_command(FakeSerial(SENSOR.replace('\r> ', '').encode('ascii','replace')),'SensorInfo')

    @patch('gateway.time.sleep')
    def test_read_only_mode_cannot_be_used_for_write(self, sleep):
        from test_gateway import FakeSerial
        fake = FakeSerial(b'')
        with self.assertRaises(ValueError):
            gateway.exchange(fake, 'DataSave', read_only=True)
        self.assertEqual(fake.writes, b'')

    @patch('gateway.STOP.wait')
    @patch('gateway.read_command', side_effect=SAMPLE + (TimeoutError(),) + SAMPLE)
    def test_success_and_retry_denominator(self, read, wait):
        link = gateway.SerialLink('test', Mock(side_effect=[Mock(), Mock()]))
        self.assertEqual(link.measure(), EXPECTED)
        self.assertEqual(link.measure(), EXPECTED)
        self.assertEqual((link.successful_cycles, link.retries, link.failed_cycles), (2,1,0))

    @patch('gateway.STOP.wait')
    @patch('gateway.read_command', side_effect=['swversion\r14033.5.4.0\r> ',
        'boardinfo\rBoard : DUCO BMB-BASIC 2V3\r> ', 'coregeterror\rNo error\r> '])
    def test_periodic_diagnostics_skip_long_help(self, read, wait):
        link = gateway.SerialLink('test', Mock(return_value=Mock()))
        self.assertEqual(link.diagnostics(), {'firmware':'14033.5.4.0','board':'DUCO BMB-BASIC 2V3','core_status':'no_error'})
        self.assertEqual([x.args[1] for x in read.call_args_list], list(gateway.CORE_DIAGNOSTIC_COMMANDS))

    def test_reset_aware_diagnostic_counters(self):
        actual = dict(gateway.diagnostic_payloads())
        for key in ('serial_retries','failed_cycles','successful_cycles','service_read_failures'):
            payload=actual[f'homeassistant/sensor/duco_gateway/{key}/config']
            self.assertEqual(payload['unique_id'], 'duco_gateway_'+key)
            self.assertEqual(payload['state_class'],'total_increasing')
            self.assertNotIn('command_topic', payload)

    @patch('gateway.time.sleep')
    def test_write_acknowledgement_does_not_use_relaxed_read_prompt(self, sleep):
        from test_gateway import FakeSerial
        fake = FakeSerial(b'datasave\rDone\r  > ')
        with patch('gateway.time.monotonic', side_effect=[0, 0, 9]):
            with self.assertRaises(TimeoutError):
                gateway.exchange(fake, 'DataSave', char_delay=0.012, timeout=8)
        self.assertEqual(fake.writes, b'DataSave\r\n')
