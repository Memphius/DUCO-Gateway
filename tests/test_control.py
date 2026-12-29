import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

import gateway
from test_gateway import EXPECTED, NETWORK, FakeSerial


class FakeLink:
    def __init__(self):
        self.raw = 255
        self.mode = "AUTO"
        self.target = 10
        self.humidity = 10
        self.countdown = 0
        self.supported = True
        self.identity = "a" * 64
        self.limit = 60
        self.retries = 0
        self.fail_restore = False
        self.fail_start_after_write = False
        self.ignore_start = False
        self.calls = []
        self.before_write = lambda: None
        self.ser = object()

    def compatible(self, cleanup=False):
        return self.supported

    def read_boost_limit(self):
        return self.limit

    def close(self):
        self.ser = None

    def open(self):
        self.ser = object()
        return self.ser

    def measure(self):
        return dict(EXPECTED, mode=self.mode, target_percent=self.target,
                    humidity_request=self.humidity, countdown=self.countdown,
                    override_raw=self.raw)

    def box(self, cleanup=False):
        return {"stat": self.mode, "ovrl": str(self.raw),
                "cntdwn": str(self.countdown), "trgt": str(self.target)}

    def set_override(self, value, cleanup=False):
        self.before_write()
        self.calls.append(value)
        if value == 255 and self.fail_restore:
            raise TimeoutError("serial lost")
        if value != 255 and self.ignore_start:
            return
        self.raw = value
        self.target = 10 if value == 255 else value
        if value != 255 and self.fail_start_after_write:
            raise TimeoutError("lost confirmation")


class ControlTests(unittest.TestCase):
    def setUp(self):
        gateway.STOP.clear()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.marker = gateway.Marker(Path(self.temp.name) / "pending.json")
        self.link = FakeLink()
        self.now = 100
        self.c = gateway.Controller(self.link, self.marker, True, lambda: self.now)
        self.c.inspect()
        self.c.observe(self.link.measure())
        self.read = patch("gateway.read_command", return_value="CoreGetError\rNo error\rDone\r> ")
        self.read.start()
        self.addCleanup(self.read.stop)
        self.wait = patch("gateway.STOP.wait", return_value=False)
        self.wait.start()
        self.addCleanup(self.wait.stop)
        self.sleep = patch("gateway.time.sleep")
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def start(self):
        self.c.command("start", "START", 1, lambda: True)

    def test_start_marks_ownership_before_write_and_verifies(self):
        self.link.before_write = lambda: self.assertEqual(self.marker.read(), 40)
        self.start()
        self.assertEqual(self.link.calls, [40])
        self.assertEqual(self.c.state()["boost_seconds"], 900)
        self.assertEqual(self.c.status, "boost")
        self.assertTrue(self.marker.exists())

    def test_delayed_target_confirms_without_repeat_write(self):
        original = self.link.box
        frames = iter([
            {"stat": "AUTO", "ovrl": "255", "cntdwn": "0", "trgt": "10"},
            {"stat": "AUTO", "ovrl": "40", "cntdwn": "0", "trgt": "10"},
            {"stat": "AUTO", "ovrl": "40", "cntdwn": "0", "trgt": "40"},
        ])
        def box(cleanup=False):
            if self.link.raw == 40:
                return next(frames)
            return original(cleanup)
        self.link.box = box
        self.start()
        self.assertEqual(self.link.calls, [40])
        self.assertEqual(self.c.status, "boost")
        self.assertTrue(self.marker.exists())

    def test_target_never_converges_rolls_back(self):
        original = self.link.box
        def box(cleanup=False):
            b = original(cleanup)
            if self.link.raw == 40:
                b["trgt"] = "10"
            return b
        self.link.box = box
        self.start()
        self.assertEqual(self.link.calls, [40, 255])
        self.assertFalse(self.marker.exists())
        self.assertNotEqual(self.c.status, "boost")

    def test_higher_target_cancels_confirmation(self):
        original = self.link.box
        def box(cleanup=False):
            b = original(cleanup)
            if self.link.raw == 40:
                b["trgt"] = "50"
            return b
        self.link.box = box
        self.start()
        self.assertEqual(self.link.calls, [40, 255])
        self.assertFalse(self.marker.exists())

    def test_mode_change_during_confirmation_cancels(self):
        original = self.link.box
        def box(cleanup=False):
            b = original(cleanup)
            if self.link.raw == 40:
                b["stat"] = "MAN3"
            return b
        self.link.box = box
        self.start()
        self.assertEqual(self.link.calls, [40, 255])
        self.assertNotEqual(self.c.status, "boost")

    def test_recovery_waits_for_two_consecutive_clear_feedbacks(self):
        self.start()
        original = self.link.box
        # The release is acknowledged but the measured raw value settles late.
        delayed = iter([40, 255, 40, 255, 255])
        n = []
        def box(cleanup=False):
            b = original(cleanup)
            if self.link.raw == 255:
                self.assertTrue(self.marker.exists())
                raw = next(delayed)
                n.append(raw)
                b["ovrl"] = str(raw)
            return b
        self.link.box = box
        self.c.restore("test")
        self.assertEqual(n, [40, 255, 40, 255, 255])
        self.assertEqual(self.link.calls, [40, 255])
        self.assertFalse(self.marker.exists())

    def test_recovery_marker_kept_if_release_confirmation_fails(self):
        self.start()
        original = self.link.box
        def box(cleanup=False):
            b = original(cleanup)
            b["ovrl"] = "40"
            return b
        self.link.box = box
        self.assertFalse(self.c.restore("test"))
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.c.status, "recovery_pending")

    def test_cancel_during_confirmation_releases(self):
        def online():
            return self.link.raw == 255
        self.c.command("start", "START", 1, online)
        self.assertEqual(self.link.calls, [40, 255])
        self.assertFalse(self.marker.exists())

    def test_expiry_runs_without_remote_command(self):
        self.start()
        self.now += 900
        self.c.check_deadline(True, 1)
        self.assertEqual(self.link.calls, [40, 255])
        self.assertFalse(self.marker.exists())

    def test_disconnect(self):
        self.start()
        self.c.check_deadline(False, 2)
        self.assertEqual(self.link.raw, 255)
        self.assertFalse(self.marker.exists())

    def test_fast_reconnect_still_releases(self):
        self.start()
        self.c.check_deadline(True, 3)
        self.assertEqual(self.link.calls, [40, 255])

    def test_restart_recovers_without_broker_even_when_disabled(self):
        self.start()
        new = gateway.Controller(self.link, self.marker, False, lambda: self.now)
        new.check_deadline(False, 0)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.link.raw, 255)
        self.assertEqual(new.status, "disabled")

    def test_usb_failure_does_not_forget_ownership(self):
        self.start()
        self.link.fail_restore = True
        self.c.check_deadline(False, 2)
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.c.status, "recovery_pending")
        self.link.fail_restore = False
        self.now += 11
        self.c.check_deadline(False, 2)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.link.raw, 255)

    def test_uncertain_start_is_reversed(self):
        self.link.fail_start_after_write = True
        self.start()
        self.assertEqual(self.link.calls, [40, 255])
        self.assertFalse(self.marker.exists())

    def test_unconfirmed_start_explicitly_cancels_pending_override(self):
        self.link.ignore_start = True
        self.start()
        self.assertEqual(self.link.calls, [40, 255])
        self.assertFalse(self.marker.exists())
        self.assertNotEqual(self.c.status, "boost")

    def test_external_override_not_changed(self):
        self.link.raw = 50
        self.start()
        self.assertEqual(self.link.calls, [])
        self.link.raw = 255
        self.start()
        self.link.raw = 55
        self.c.observe(self.link.measure())
        self.assertEqual(self.link.calls, [40])
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.c.status, "external_override")

    def test_auto_does_not_clear_unowned_override(self):
        self.link.raw = 35
        self.c.command("auto", "AUTO", 1, lambda: True)
        self.assertEqual(self.link.calls, [])

    def test_manual_mode_blocks_start(self):
        self.link.mode = "MAN3"
        self.start()
        self.assertEqual(self.link.calls, [])

    def test_humidity_demand_blocks_and_cancels(self):
        self.link.humidity = 50
        self.start()
        self.assertFalse(self.marker.exists())
        self.link.humidity = 10
        self.start()
        self.link.humidity = 60
        self.c.observe(self.link.measure())
        self.assertEqual(self.link.calls, [40, 255])

    def test_no_extension_or_setting_changes_during_boost(self):
        self.start()
        self.now += 30
        for name, val in (("percent", "60"), ("duration", "60"), ("start", "START")):
            self.c.command(name, val, 1, lambda: True)
        self.assertEqual(self.link.calls, [40])
        self.assertEqual((self.c.percent, self.c.minutes, self.c.deadline), (40, 15, 1000))

    def test_auto_button_releases(self):
        self.start()
        self.c.command("auto", "AUTO", 1, lambda: True)
        self.assertFalse(self.marker.exists())

    def test_unsupported_hardware_no_writes(self):
        self.link.supported = False
        self.c.inspect()
        self.start()
        self.assertEqual(self.link.calls, [])

    def test_wrong_hardware_does_not_clear_pending_marker(self):
        self.start()
        self.link.supported = False
        self.c.restore("test")
        self.assertEqual(self.link.calls, [40])
        self.assertTrue(self.marker.exists())

    def test_bad_values_and_offline(self):
        for value in ("0", "100", "255", "60;reset", "19", "40.5"):
            self.c.command("percent", value, 1, lambda: True)
        self.assertEqual(self.c.percent, 40)
        self.c.command("percent", "55.0", 1, lambda: True)
        self.assertEqual(self.c.percent, 55)
        self.c.command("start", "START", 1, lambda: False)
        self.assertEqual(self.link.calls, [])

    def test_disabled_default(self):
        self.c.enabled = False
        self.start()
        self.assertEqual(self.link.calls, [])

    def test_no_write_when_marker_cannot_be_created(self):
        with patch.object(self.marker, "create", side_effect=OSError()):
            self.start()
        self.assertEqual(self.link.calls, [])

    def test_shutdown_cleanup(self):
        self.start()
        gateway.STOP.set()
        try:
            self.assertTrue(self.c.restore("shutdown", cleanup=True))
        finally:
            gateway.STOP.clear()
        self.assertEqual(self.link.raw, 255)

    def test_core_error_blocks_boost(self):
        with patch("gateway.read_command", return_value="CoreGetError\rError\rDone\r> "):
            self.start()
        self.assertEqual(self.link.calls, [])


class WireTests(unittest.TestCase):
    def test_retained_and_disconnected_request_discarded(self):
        i = gateway.Inbox()
        topic = gateway.CONTROL_BASE + "/set/start"
        i.receive(topic, b"START", False)
        i.connection(True)
        i.receive(topic, b"START", True)
        self.assertIsNone(i.pop())
        i.receive(topic, b"START", False)
        i.connection(False)
        i.connection(True)
        self.assertIsNone(i.pop())

    def test_auto_prioritized(self):
        i = gateway.Inbox()
        i.connection(True)
        i.receive(gateway.CONTROL_BASE + "/set/start", b"START", False)
        i.receive(gateway.CONTROL_BASE + "/set/auto", b"AUTO", False)
        self.assertEqual(i.pop()[:2], ("auto", "AUTO"))
        self.assertIsNone(i.pop())

    def test_control_discovery_nonretained_commands_and_lwt(self):
        messages = dict(gateway.control_payloads())
        self.assertEqual(len(messages), 4)
        for payload in messages.values():
            self.assertFalse(payload["retain"])
            self.assertEqual(payload["qos"], 0)
            self.assertEqual(payload["device"]["identifiers"], ["duco_gateway_v1"])
            self.assertEqual(payload["availability_mode"], "all")
            self.assertIn({"topic": gateway.BASE + "/availability"}, payload["availability"])

    @patch("gateway.time.sleep")
    def test_cleanup_path_only_allows_auto(self, _sleep):
        fake = FakeSerial(b"nodesetoverrule 1 255\r Done\r> ")
        link = gateway.SerialLink("test")
        link.ser = fake
        gateway.STOP.set()
        try:
            link.set_override(255, cleanup=True)
            self.assertEqual(fake.writes, b"NodeSetOverrule 1 255\r\n")
            with self.assertRaises(ValueError):
                link.set_override(40, cleanup=True)
        finally:
            gateway.STOP.clear()

    def test_serial_overrides_reject_arbitrary_and_low_values(self):
        link = gateway.SerialLink("test")
        for value in (0, 10, 100, -1, True, "40", "40\rReset"):
            with self.assertRaises(ValueError):
                link.set_override(value)

    def test_parser_observes_override_even_with_AUTO_mode(self):
        box = gateway.parse_box(NETWORK.replace("|6|0|255|", "|25|0|40|"))
        self.assertEqual((box["stat"], box["ovrl"]), ("AUTO", "40"))

class DynamicLimitTests(unittest.TestCase):
    setUp = ControlTests.setUp
    start = ControlTests.start
    def config(self, cap):
        self.link.limit = cap
        self.c.inspect()
        self.c.observe(self.link.measure())

    def test_limit_calculation(self):
        for high, output, expected in [(80,100,80),(98,100,80),(77,100,77),(80,65,65),(62,100,62)]:
            self.assertEqual(gateway.bounded_boost_limit({"MAX HIGH LEVEL":high,"MAX FAN OUT":output}), expected)
        with self.assertRaises(ValueError):
            gateway.bounded_boost_limit({"MAX HIGH LEVEL":20,"MAX FAN OUT":100})

    def test_dynamic_80_and_restore(self):
        self.config(80)
        for val in ("85","98","100"):
            self.c.command("percent",val,1,lambda:True)
        self.assertEqual(self.c.percent,40)
        self.c.command("percent","80",1,lambda:True)
        self.start()
        self.assertEqual(self.marker.read(),80)
        self.assertEqual(self.link.calls,[80])
        self.assertEqual(self.c.status,"boost")
        self.c.restore("test")
        self.assertEqual(self.link.calls,[80,255])
        self.assertFalse(self.marker.exists())

    def test_fresh_limit_drop_rejects_start(self):
        self.config(80)
        self.c.command("percent","80",1,lambda:True)
        self.link.limit=60
        self.start()
        self.assertEqual(self.link.calls,[])
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.c.maximum,60)
        self.assertEqual(self.c.percent,60)

    def test_fresh_limit_failure_blocks_write(self):
        self.config(80)
        self.c.command("percent","80",1,lambda:True)
        with patch.object(self.link,"read_boost_limit",side_effect=TimeoutError()):
            self.start()
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.link.calls,[])
        self.assertFalse(self.c.verified)

    def test_above60_max15minutes(self):
        self.config(80)
        self.c.command("percent","75",1,lambda:True)
        self.c.command("duration","30",1,lambda:True)
        self.start()
        self.assertEqual(self.link.calls,[])

    def test_restart_recovers_80_without_limit_read(self):
        self.config(80)
        self.c.command("percent","80",1,lambda:True)
        self.start()
        new=gateway.Controller(self.link,self.marker,False,lambda:self.now)
        with patch.object(self.link,"read_boost_limit",side_effect=TimeoutError()):
            new.check_deadline(False,0)
        self.assertEqual(self.link.calls,[80,255])
        self.assertFalse(self.marker.exists())

    def test_dynamic_discovery(self):
        self.assertEqual(dict(gateway.control_payloads(80))["homeassistant/number/duco_gateway/boost_percent/config"]["max"],80)
        self.assertEqual(dict(gateway.control_payloads(55))["homeassistant/number/duco_gateway/boost_percent/config"]["max"],55)
        with self.assertRaises(ValueError):
            list(gateway.control_payloads(99))

class LimitReadTests(unittest.TestCase):
    def test_limit_two_equal_reads(self):
        from test_service_inventory import FAN
        link=gateway.SerialLink("test")
        with patch.object(link,"open"), patch("gateway.read_command",return_value=FAN.replace("62 [%]","80 [%]")) as read:
            self.assertEqual(link.read_boost_limit(),80)
            self.assertEqual(read.call_count,2)

    def test_limit_different_reads_refused(self):
        from test_service_inventory import FAN
        link=gateway.SerialLink("test")
        with patch.object(link,"open"), patch("gateway.read_command",side_effect=[FAN,FAN.replace("62 [%]","80 [%]")]):
            with self.assertRaises(ValueError):
                link.read_boost_limit()

class HighPreviewTests(unittest.TestCase):
    setUp = ControlTests.setUp
    start = ControlTests.start

    def test_default_and_explicit_high_ceiling(self):
        fan = {'MAX HIGH LEVEL': 98, 'MAX FAN OUT': 100}
        self.assertEqual(gateway.bounded_boost_limit(fan), 80)
        self.assertEqual(gateway.bounded_boost_limit(fan, 90), 90)
        self.assertEqual(gateway.bounded_boost_limit(dict(fan, **{'MAX FAN OUT': 87}), 90), 87)
        self.assertEqual(gateway.bounded_boost_limit(dict(fan, **{'MAX HIGH LEVEL': 80}), 90), 80)
        self.assertEqual(gateway.bounded_boost_limit(fan, 98), 98)
        with self.assertRaises(ValueError):
            gateway.bounded_boost_limit(fan, 99)

    def test_default_serial_rejects_high_even_if_called_directly(self):
        link = gateway.SerialLink('test')
        for value in (85, 90, 95, 98):
            with self.assertRaises(ValueError):
                link.set_override(value)

    def test_explicit_90_can_recover_when_disabled(self):
        self.link.limit = 90
        self.c.inspect()
        self.c.observe(self.link.measure())
        self.c.command('percent', '90', 1, lambda: True)
        self.start()
        self.assertEqual(self.marker.read(), 90)
        controller = gateway.Controller(self.link, self.marker, False, lambda: self.now)
        controller.check_deadline(False, 0)
        self.assertEqual(self.link.calls, [90, 255])
        self.assertFalse(self.marker.exists())

    def test_uncertain_auto_ack_can_be_confirmed_without_repeat(self):
        self.start()
        original = self.link.set_override
        def uncertain(value, cleanup=False):
            original(value, cleanup=cleanup)
            if value == 255:
                raise TimeoutError('lost AUTO acknowledgement')
        with patch.object(self.link, 'set_override', side_effect=uncertain):
            self.assertTrue(self.c.restore('test'))
        self.assertEqual(self.link.calls, [40, 255])
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.c.status, 'idle')

class PreflightRetryTests(unittest.TestCase):
    setUp = ControlTests.setUp
    start = ControlTests.start

    def test_one_failed_read_then_full_verified_start(self):
        self.link.limit = 80
        self.c.inspect()
        self.c.observe(self.link.measure())
        self.c.command('percent', '80', 1, lambda: True)
        with patch.object(self.link, 'read_boost_limit', side_effect=[TimeoutError(), 80]) as limit, \
             patch.object(self.link, 'compatible', wraps=self.link.compatible) as compatible, \
             patch.object(self.link, 'measure', wraps=self.link.measure) as measure:
            self.start()
        self.assertEqual(limit.call_count, 2)
        self.assertEqual(compatible.call_count, 2)
        self.assertEqual(measure.call_count, 2)
        self.assertEqual(self.link.retries, 1)
        self.assertEqual(self.link.calls, [80])
        self.assertEqual(self.c.status, 'boost')
        self.assertTrue(self.c.verified)

    def test_invalid_second_baseline_refuses(self):
        initial = self.link.measure()
        with patch.object(self.link, 'read_boost_limit', side_effect=TimeoutError()) as limit, \
             patch.object(self.link, 'measure', side_effect=[initial, dict(initial, override_raw=50)]):
            self.start()
        self.assertEqual(limit.call_count, 1)
        self.assertEqual(self.link.calls, [])
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.c.verified)

    def test_cancel_during_retry(self):
        online = [True]
        def lost():
            online[0] = False
            raise TimeoutError()
        with patch.object(self.link, 'read_boost_limit', side_effect=lost) as limit:
            self.c.command('start', 'START', 1, lambda: online[0])
        self.assertEqual(limit.call_count, 1)
        self.assertEqual(self.link.calls, [])
        self.assertFalse(self.marker.exists())

    def test_preflight_deadline_blocks_write(self):
        def delayed():
            self.now += gateway.START_PREFLIGHT_WINDOW + 1
            return 60
        with patch.object(self.link, 'read_boost_limit', side_effect=delayed):
            self.start()
        self.assertEqual(self.link.calls, [])
        self.assertFalse(self.marker.exists())

    def test_write_timeout_not_retried(self):
        self.link.fail_start_after_write = True
        self.start()
        self.assertEqual(self.link.calls, [40, 255])
        self.assertFalse(self.marker.exists())

    def test_explicit_auto_during_unverified_control(self):
        self.start()
        self.c.verified = False
        self.c.command('auto', 'AUTO', 1, lambda: True)
        self.assertEqual(self.link.calls, [40, 255])
        self.assertFalse(self.marker.exists())

class Release100Tests(unittest.TestCase):
    setUp = ControlTests.setUp
    start = ControlTests.start

    def test_flag_tokens_fail_closed(self):
        for flag, limit in [("", 80), ("HIGH 90\n", 90), ("HIGH 98\n", 98)]:
            self.assertEqual(gateway.parse_control_flag(flag), limit)
        for flag in ("HIGH 99", "HIGH 100", "ENABLE", "HIGH 95", "garbage"):
            with self.assertRaises(ValueError):
                gateway.parse_control_flag(flag)

    def test_98_and_disabled_recovery(self):
        self.link.limit = 98
        self.c.inspect()
        self.c.observe(self.link.measure())
        self.c.command("percent", "98", 1, lambda: True)
        self.start()
        self.assertEqual(self.marker.record()["identity"], self.link.identity)
        self.assertEqual(self.marker.read(), 98)
        self.assertEqual(self.link.calls, [98])
        controller = gateway.Controller(self.link, self.marker, False, lambda: self.now)
        controller.check_deadline(False, 0)
        self.assertEqual(self.link.calls, [98, 255])
        self.assertFalse(self.marker.exists())

    def test_other_physical_board_is_never_written(self):
        self.start()
        self.link.identity = "b" * 64
        self.assertFalse(self.c.restore("other board"))
        self.assertEqual(self.link.calls, [40])
        self.assertTrue(self.marker.exists())

    def test_legacy_marker_requires_local_recovery(self):
        self.marker.path.write_text(json.dumps({"version": 1, "percent": 40}))
        self.assertFalse(self.c.restore("legacy"))
        self.assertEqual(self.link.calls, [])
        self.assertTrue(self.marker.exists())

    def test_high_short_duration_still_enforced(self):
        self.link.limit = 98
        self.c.inspect()
        self.c.observe(self.link.measure())
        self.c.command("percent", "98", 1, lambda: True)
        self.c.command("duration", "30", 1, lambda: True)
        self.start()
        self.assertEqual(self.link.calls, [])
        self.assertFalse(self.marker.exists())

    def test_discovery_matches_full_range(self):
        payload = dict(gateway.control_payloads(98))["homeassistant/number/duco_gateway/boost_percent/config"]
        self.assertEqual((payload["min"], payload["max"], payload["step"]), (20, 98, 1))
