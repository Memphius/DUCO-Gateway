import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import gateway
from test_gateway import EXPECTED, FakeSerial

FAN = """fanparaget
 0. AUTO CALIB       : ON (1)
 1. MAX HIGH LEVEL   : 62 [%]
 2. MIN FAN SPEED    : 400 [rpm]
 3. MAX FAN OUT      : 100 [%]
 4. CALIB ON MAN2    : FALSE (0)
 5. GROUND BOUND     : TRUE (1)
 6. HEAD COUNT       : 4 [ppl]
 7. FAN CURVE        : 1 [0-1]
 Done
> """
SENSOR_VALUES = (7000, 0, 0, 15, 2, 4, 6, 12, 24, 300, 300, 400, 600, 800,
                 800, 0, 1, 120, 160, 40, 160, 180, 220, 240, 300, 0, 20, 40, 4, 30, 2, 100)
def frame(command, vals):
    return command.lower() + "\r" + "\r".join(
        f" {i}. {label} : {val}" for i, (label, val) in enumerate(zip(gateway.SERVICE_LABELS[command], vals))
    ) + "\rDone\r> "
SENSOR = frame("SensorCtrlParaGet", SENSOR_VALUES).replace("7000", "7000 [.01%]", 1).replace("HUM DELTA ACTIVE : 0", "HUM DELTA ACTIVE : 0 (FALSE)")
VENT = frame("VentCtrlParaGet", (10, 1, 160, 240, 20)).replace("CTRL TEMP LOW : 160", "CTRL TEMP LOW : 160 [.1�C]")
DIAG = dict(firmware="14033.5.4.0", board="DUCO BMB-BASIC 2V3", core_status="no_error")
class InventoryTests(unittest.TestCase):
    def setUp(self):
        gateway.STOP.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "inventory"
        self.t = 10
        self.inv = gateway.ServiceInventory(self.path, lambda: self.t)
        self.link = Mock()
    def test_strict_fan(self):
        params = gateway.parse_service_parameters("FanParaGet", FAN)
        self.assertEqual(params["MAX HIGH LEVEL"], 62)
        self.assertEqual(params["MAX FAN OUT"], 100)
        self.assertEqual(len(params), 8)
        for reply in (FAN.replace(" 7. FAN CURVE        : 1 [0-1]", ""),
                      FAN.replace("62 [%]", "162 [%]"),
                      FAN.replace("MAX HIGH LEVEL", "OTHER PARAM"),
                      FAN.replace("2. MIN FAN SPEED", "1. MIN FAN SPEED")):
            with self.assertRaises(ValueError):
                gateway.parse_service_parameters("FanParaGet", reply)
    def test_three_groups(self):
        with patch("gateway.read_command", side_effect=[FAN, SENSOR, VENT]) as read:
            self.inv.step(self.link, EXPECTED, DIAG, False)
            self.assertIsNone(self.inv.state())
            self.inv.step(self.link, EXPECTED, DIAG, False)
            self.inv.step(self.link, EXPECTED, DIAG, False)
            self.assertEqual([call.args[1] for call in read.call_args_list], list(gateway.SERVICE_COMMANDS))
        self.assertEqual(self.inv.state()["parameter_count"], 45)
        self.assertEqual(self.inv.state()["humidity_setpoint"], 70)
        files = list(self.path.glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        content = json.loads(files[0].read_text())
        self.assertEqual(content["groups"]["FanParaGet"]["MAX HIGH LEVEL"], 62)
        self.assertEqual(gateway.save_service_snapshot(content["groups"], self.path), content["captured_at"])
        self.assertEqual(len(list(self.path.glob("*.json"))), 1)
        content["groups"]["FanParaGet"]["MAX HIGH LEVEL"] = 80
        gateway.save_service_snapshot(content["groups"], self.path)
        self.assertEqual(len(list(self.path.glob("*.json"))), 2)
        self.assertEqual(json.loads(files[0].read_text())["groups"]["FanParaGet"]["MAX HIGH LEVEL"], 62)
        self.t += gateway.SERVICE_MAX_AGE + 1
        self.assertIsNone(self.inv.state())
    def test_busy_or_unverified_skips(self):
        with patch("gateway.read_command") as read:
            for data, diag, busy in (
                 (EXPECTED, DIAG, True), (dict(EXPECTED, override_raw=40), DIAG, False),
                 (EXPECTED, {}, False), (dict(EXPECTED, countdown=30), DIAG, False)):
                self.inv.step(self.link, data, diag, busy)
            read.assert_not_called()
        self.assertFalse(self.path.exists())
    def test_incomplete_no_backup(self):
        with patch("gateway.read_command", side_effect=[FAN, TimeoutError()]):
            self.inv.step(self.link, EXPECTED, DIAG, False)
            self.inv.step(self.link, EXPECTED, DIAG, False)
        self.assertIsNone(self.inv.state())
        self.assertFalse(self.path.exists())
        self.link.close.assert_called_once()
    def test_interrupted_partial_discarded(self):
        with patch("gateway.read_command", return_value=FAN) as read:
            self.inv.step(self.link, EXPECTED, DIAG, False)
            self.inv.step(self.link, EXPECTED, DIAG, True)
            self.inv.step(self.link, EXPECTED, DIAG, False)
        self.assertEqual([c.args[1] for c in read.call_args_list], ["FanParaGet", "FanParaGet"])
    @patch("gateway.time.sleep")
    def test_read_only_and_discovery(self, _sleep):
        fake = FakeSerial(FAN.replace("\n", "\r").encode())
        gateway.read_command(fake, "FanParaGet")
        self.assertEqual(fake.writes, b"FanParaGet\r\n")
        for cmd in ("FanParaSet 1 80", "FanCalibStart", "DataSave"):
            with self.assertRaises(ValueError):
                gateway.read_command(fake, cmd)
        discovery = dict(gateway.service_payloads())
        self.assertEqual(len(discovery), len(gateway.SERVICE_FIELDS))
        for p in discovery.values():
            self.assertNotIn("command_topic", p)
            self.assertEqual(p["entity_category"], "diagnostic")
            self.assertEqual(p["device"]["child_device"], gateway.SERVICE_CHILD)

if __name__ == "__main__":
    unittest.main()

class V116InventoryTests(unittest.TestCase):
    def setUp(self):
        gateway.STOP.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "inventory"
        self.t = 10
        self.inv = gateway.ServiceInventory(self.path, lambda: self.t)
        self.link = Mock()

    def test_backoff_bounded_and_reset_on_complete_snapshot(self):
        with patch('gateway.read_command', side_effect=[TimeoutError(), TimeoutError(), TimeoutError(), TimeoutError(), FAN, SENSOR, VENT]) as read:
            for i, delay in enumerate((30,60,120,120),1):
                self.assertTrue(self.inv.step(self.link, EXPECTED, DIAG, False))
                self.assertEqual(self.inv.failures,i)
                self.assertEqual(self.inv.next_read,self.t+delay)
                self.inv.invalidate()
                self.assertEqual(self.inv.next_read,self.t+delay)
                self.t+=delay-1
                self.assertFalse(self.inv.step(self.link, EXPECTED, DIAG, False))
                self.t+=1
            for _ in range(3):
                self.assertTrue(self.inv.step(self.link, EXPECTED, DIAG, False))
            self.assertEqual(read.call_count,7)
        self.assertEqual(self.inv.failures,4)
        self.assertEqual(self.inv.consecutive_failures,0)
        self.assertEqual(self.inv.state()['parameter_count'],45)
        self.assertEqual(self.inv.next_read,self.t+gateway.SERVICE_INTERVAL)

    def test_reconnect_discards_partial_snapshot_and_never_promotes_stale(self):
        self.link.identity='a'*64
        first=object(); second=object()
        self.link.ser=first; self.link.open.return_value=first
        with patch('gateway.read_command',side_effect=[FAN,FAN,SENSOR,VENT]) as read:
            self.assertTrue(self.inv.step(self.link, EXPECTED, DIAG, False))
            self.link.ser=second; self.link.open.return_value=second
            self.assertFalse(self.inv.proposal_ready(self.link))
            for _ in range(3):
                self.assertTrue(self.inv.step(self.link, EXPECTED, DIAG, False))
            self.assertEqual([r.args[1] for r in read.call_args_list],['FanParaGet','FanParaGet','SensorCtrlParaGet','VentCtrlParaGet'])
        self.assertTrue(self.inv.proposal_ready(self.link))
        self.link.ser=object()
        self.inv.invalidate()
        self.assertFalse(self.inv.proposal_ready(self.link))
        self.assertEqual(self.inv.display_state()['humidity_setpoint'],70)

    def test_busy_aborts_partial_snapshot_no_command(self):
        with patch('gateway.read_command',return_value=FAN) as read:
            self.assertTrue(self.inv.step(self.link, EXPECTED, DIAG, False))
            self.assertFalse(self.inv.step(self.link, EXPECTED, DIAG, True))
            self.assertEqual(self.inv.groups,{})
            self.assertFalse(self.inv.proposal_ready(self.link))
            self.assertEqual(read.call_count,1)

    def test_optional_reads_wait_for_inventory_or_backoff(self):
        self.assertTrue(self.inv.background_allowed(False))
        with patch('gateway.read_command',side_effect=[FAN,SENSOR,VENT]):
            for i in range(3):
                attempted = self.inv.step(self.link, EXPECTED, DIAG, False)
                self.assertFalse(self.inv.background_allowed(attempted))
                self.assertEqual(self.inv.background_allowed(False),i==2)
        self.t += gateway.SERVICE_INTERVAL
        with patch('gateway.read_command',side_effect=TimeoutError()):
            attempted = self.inv.step(self.link, EXPECTED, DIAG, False)
        self.assertFalse(self.inv.background_allowed(attempted))
        self.assertTrue(self.inv.background_allowed(False))
