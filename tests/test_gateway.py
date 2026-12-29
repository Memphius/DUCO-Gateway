import json
import unittest
from unittest.mock import patch
import gateway

SENSOR = 'sensorinfo\r  RH : 4732 [.01%] (0)\r  TEMP : 188 [.1°C] (0)\r  \r> '
FAN = 'fanspeed\r  FanSpeed: Actual 349 [rpm] - Filtered 348 [rpm]\r  Done\r  \r> '
NETWORK = ('network\r  --- start list ---\r'
           'node|netw|addr|sub|type|ptcl|cerr|prnt|asso|stts|stat|cntdwn|%dbt|trgt|cval|snsr|ovrl|capin|capout|tree|temp|info\r'
           '1|VIRT|1|1|BOX|16|0|0|0|0x00|AUTO|0|10|10|6|0|255|0|5600|0x01|0|AUTO:0(0)\r'
           '2|RF|2|1|UCBAT|255|0|1|1|0x00|-|0|-|-|-|0|-|-|-|-|0|-\r'
           '--- end list ---\r  \r> ')
CONTROL = 'sensorctrlinfo\r  Hum output req : 10 [%]\r  Co2 output req : 0 [%]\r  \r> '
SAMPLE = (SENSOR, FAN, NETWORK, CONTROL)
EXPECTED = dict(humidity=47.32, temperature=18.8, fan_rpm=349, fan_rpm_filtered=348,
                target_percent=10, humidity_request=10, mode='AUTO', countdown=0, override_raw=255)


class FakeSerial:
    def __init__(self, response):
        self.response = response
        self.writes = bytearray()

    def reset_input_buffer(self):
        pass

    @property
    def in_waiting(self):
        return len(self.response)

    def write(self, data):
        self.writes.extend(data)

    def read(self, size):
        result = self.response[:size]
        self.response = self.response[size:]
        return result


class ParserTests(unittest.TestCase):
    def test_silent_cr_reply(self):
        self.assertEqual(gateway.parse(*SAMPLE), EXPECTED)

    def test_lf_reply(self):
        self.assertEqual(gateway.parse(*(s.replace('\r', '\n') for s in SAMPLE)), EXPECTED)

    def test_crlf_reply(self):
        self.assertEqual(gateway.parse(*(s.replace('\r', '\r\n') for s in SAMPLE)), EXPECTED)

    def test_invalid_humidity(self):
        with self.assertRaises(ValueError):
            gateway.parse(SENSOR.replace('4732', '99999'), FAN, NETWORK, CONTROL)

    def test_missing_humidity(self):
        with self.assertRaises(ValueError):
            gateway.parse(SENSOR.replace('RH', 'XX'), FAN, NETWORK, CONTROL)

    def test_bad_rpm(self):
        with self.assertRaises(ValueError):
            gateway.parse(SENSOR, FAN.replace('349', '10001'), NETWORK, CONTROL)

    def test_missing_box(self):
        with self.assertRaises(ValueError):
            gateway.parse(SENSOR, FAN, NETWORK.replace('1|VIRT|1|1|BOX', '9|VIRT|1|1|BOX'), CONTROL)

    def test_bad_target(self):
        with self.assertRaises(ValueError):
            gateway.parse(SENSOR, FAN, NETWORK.replace('|10|10|6|', '|10|101|6|'), CONTROL)

    def test_read_only(self):
        self.assertEqual(gateway.SAFE_COMMANDS, {'SensorInfo', 'FanSpeed', 'Network', 'SensorCtrlInfo'})
        for command in ('Reset', 'NodeSetOverrule 1 50', 'FanParaSet 1 62', 'SensorInfo\rReset'):
            with self.subTest(command=command), self.assertRaises(ValueError):
                gateway.read_command(FakeSerial(b''), command)

    @patch('gateway.time.sleep')
    def test_command_echo(self, _sleep):
        fake = FakeSerial(SENSOR.encode('ascii', 'replace'))
        self.assertIn('sensorinfo', gateway.read_command(fake, 'SensorInfo'))
        self.assertEqual(fake.writes, b'SensorInfo\r\n')

    @patch('gateway.time.sleep')
    def test_echo_mismatch(self, _sleep):
        with self.assertRaises(ValueError):
            gateway.read_command(FakeSerial(SENSOR.replace('sensorinfo', 'sensoinfo').encode()), 'SensorInfo')

    @patch('gateway.time.sleep')
    def test_lost_data(self, _sleep):
        with self.assertRaises(ValueError):
            gateway.read_command(FakeSerial(SENSOR.replace('RH', 'LOG DATA LOST\rRH').encode()), 'SensorInfo')

    @patch('gateway.time.sleep')
    def test_unknown_command(self, _sleep):
        with self.assertRaises(ValueError):
            gateway.read_command(FakeSerial(b'sensorinfo\r  Unknown Cmd\r> '), 'SensorInfo')

    def test_discovery_matches_state(self):
        messages = dict(gateway.discovery_payloads())
        self.assertEqual(len(messages), 8)
        self.assertEqual(set(gateway.SENSORS), set(EXPECTED) - {'override_raw'})
        ids = set()
        for topic, payload in messages.items():
            json.dumps(payload)
            self.assertTrue(topic.startswith('homeassistant/sensor/duco_gateway/'))
            self.assertEqual(payload['device']['identifiers'], ['duco_gateway_v1'])
            self.assertEqual(payload['availability_topic'], 'duco/gateway/availability')
            self.assertEqual(payload['state_topic'], 'duco/gateway/state')
            self.assertEqual(payload['expire_after'], 120)
            self.assertNotIn('command_topic', payload)
            ids.add(payload['unique_id'])
        self.assertEqual(len(ids), 8)


if __name__ == '__main__':
    unittest.main()

class FrameHardeningTests(unittest.TestCase):
    @patch('gateway.time.sleep')
    def test_leading_prompt_and_echo(self, _sleep):
        reply = ('\r> ' + SENSOR).encode('ascii', 'replace')
        fake = FakeSerial(reply)
        self.assertIn('sensorinfo', gateway.read_command(fake, 'SensorInfo'))
        self.assertEqual(fake.writes, b'SensorInfo\r\n')

    @patch('gateway.time.sleep')
    def test_fragmented_leading_prompt(self, _sleep):
        class ChunkSerial(FakeSerial):
            def read(self, n):
                return super().read(min(n, 3))
        fake = ChunkSerial(('\r> \r' + SENSOR).encode('ascii', 'replace'))
        self.assertIn('sensorinfo', gateway.read_command(fake, 'SensorInfo'))

    @patch('gateway.time.sleep')
    def test_stale_prefix_and_duplicate_echo_rejected(self, _sleep):
        for raw in ('fanspeed\rDone\r> \r' + SENSOR,
                    'sensorinfo\r' + SENSOR):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                gateway.read_command(FakeSerial(raw.encode('ascii', 'replace')), 'SensorInfo')

    @patch('gateway.time.sleep')
    def test_short_write_is_not_replayed(self, _sleep):
        fake = FakeSerial(b'')
        fake.write = unittest.mock.Mock(return_value=0)
        with self.assertRaises(OSError):
            gateway.read_command(fake, 'SensorInfo')
        fake.write.assert_called_once_with(b'S')

class SafeReadDetailTests(unittest.TestCase):
    def test_allowlisted_timeout_detail_only(self):
        self.assertEqual(gateway.safe_read_detail(TimeoutError('FanParaGet: incomplete prompt (37 bytes)')),
                         ' (FanParaGet: incomplete prompt (37 bytes))')
        self.assertEqual(gateway.safe_read_detail(TimeoutError('private raw serial data')), '')
        self.assertEqual(gateway.safe_read_detail(ValueError('FanParaGet: incomplete prompt (37 bytes)')), '')
