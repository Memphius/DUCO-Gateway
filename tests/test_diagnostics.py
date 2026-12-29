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
        self.assertEqual(len(extra), 6)
        self.assertTrue(set(original).isdisjoint(extra))
        for payload in extra.values():
            self.assertEqual(payload["entity_category"], "diagnostic")
            self.assertEqual(payload["device"]["identifiers"], ["duco_gateway_v1"])
            self.assertNotIn("command_topic", payload)


if __name__ == "__main__":
    unittest.main()
