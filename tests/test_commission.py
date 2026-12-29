import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

import gateway as gw
import commission as c
from test_service_inventory import FAN, SENSOR, VENT

BASE = {cmd: gw.parse_service_parameters(cmd, raw)
        for cmd, raw in zip(gw.SERVICE_COMMANDS, (FAN, SENSOR, VENT))}

class CommissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "test"
        self.live = copy.deepcopy(BASE)
        self.writes = []
        self.link = Mock()
        self.link.box.return_value = {"stat": "AUTO", "ovrl": "255", "cntdwn": "0"}
        for name, effect in [
            ("inspect_box", lambda *a: "board-test"),
            ("stable_groups", lambda *a: copy.deepcopy(self.live)),
            ("check_idle", lambda *a: None),
            ("done_reply", self.write),
        ]:
            p = patch.object(c, name, side_effect=effect)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(gw, "save_service_snapshot")
        p.start()
        self.addCleanup(p.stop)

    def write(self, link, cmd):
        self.assertTrue((self.directory / c.PENDING).is_file())
        self.writes.append(cmd)
        if cmd.startswith("FanParaSet"):
            self.live[c.FAN][c.LIMIT] = int(cmd.split()[-1])

    def set(self, target=70):
        c.run(self.link, self.directory, "set", target, lambda _: f"SET {target}")

    def restore(self, target=62):
        c.run(self.link, self.directory, "restore", confirm=lambda _: f"RESTORE {target}")

    def test_set_and_restore(self):
        self.set()
        self.assertEqual(self.writes, ["FanParaSet 1 70", "NodeSaveData 1"])
        self.assertEqual(self.live, c.with_limit(BASE, 70))
        self.assertFalse((self.directory / c.PENDING).exists())
        self.restore()
        self.assertEqual(self.live, BASE)
        self.assertEqual(self.writes[-2:], ["FanParaSet 1 62", "NodeSaveData 1"])
        self.assertEqual(len(c.history(self.directory)), 2)

    def test_stacked_restore(self):
        self.set()
        self.set(80)
        self.restore(70)
        self.restore(62)
        self.assertEqual(self.live, BASE)

    def test_no_large_jump(self):
        with self.assertRaises(RuntimeError):
            self.set(80)
        self.assertEqual(self.writes, [])

    def test_no_confirmation(self):
        with self.assertRaises(RuntimeError):
            c.run(self.link, self.directory, "set", 70, lambda _: "NO")
        self.assertFalse((self.directory / c.PENDING).exists())
        self.assertEqual(self.writes, [])

    def test_bad_readback(self):
        def wrong(link, cmd):
            self.write(link, cmd)
            self.live[c.FAN]["MIN FAN SPEED"] = 401
        c.done_reply.side_effect = wrong
        with self.assertRaises(RuntimeError):
            self.set()
        self.assertEqual(self.writes, ["FanParaSet 1 70"])
        self.assertTrue((self.directory / c.PENDING).is_file())
        with self.assertRaises(RuntimeError):
            self.restore()
        self.assertEqual(len(self.writes), 1)

    def test_missing_ack_then_restore(self):
        def lost(link, cmd):
            self.write(link, cmd)
            raise TimeoutError()
        c.done_reply.side_effect = lost
        with self.assertRaises(TimeoutError):
            self.set()
        self.assertEqual(self.writes, ["FanParaSet 1 70"])
        with self.assertRaises(RuntimeError):
            self.set(75)
        c.done_reply.side_effect = self.write
        self.restore()
        self.assertEqual(self.live, BASE)

    def test_readback_unstable_after_confirmation(self):
        def confirm(_):
            self.live[c.FAN]["MIN FAN SPEED"] = 401
            return "SET 70"
        with self.assertRaises(RuntimeError):
            c.run(self.link, self.directory, "set", 70, confirm)
        self.assertEqual(self.writes, [])

    def test_restore_refuses_other_board(self):
        self.set()
        c.inspect_box.side_effect = lambda *a: "different"
        with self.assertRaises(RuntimeError):
            self.restore()
        self.assertEqual(len(self.writes), 2)

    def test_inspect_no_write(self):
        c.run(self.link, self.directory, "inspect")
        self.assertEqual(self.writes, [])

class ProtocolTests(unittest.TestCase):
    def test_only_exact_commands_and_done(self):
        link = Mock()
        with patch.object(gw, "exchange", return_value="fanparaset 1 70\rDone\r> ") as exchange:
            c.done_reply(link, "FanParaSet 1 70")
            exchange.assert_called_once()
            for cmd in ["FanParaSet 3 70", "FanParaSet 1 100", "DataDefaults",
                        "FanParaSet 1 70\rDataSave", "NodeSaveData 2"]:
                with self.assertRaises(RuntimeError):
                    c.done_reply(link, cmd)
            exchange.assert_called_once()
        with patch.object(gw, "exchange", return_value="fanparaset 1 70\rError\r> "):
            with self.assertRaises(RuntimeError):
                c.done_reply(link, "FanParaSet 1 70")

    def test_no_idle_with_override(self):
        link = Mock()
        link.box.return_value = {"stat": "AUTO", "ovrl": "40", "cntdwn": "0"}
        from test_gateway import NETWORK
        with patch.object(gw, "read_command", side_effect=["coregeterror\rNo error\r> ", NETWORK.replace("|6|0|255|", "|25|0|40|")]):
            with self.assertRaises(RuntimeError):
                c.check_idle(link)

class RecoveryTests(unittest.TestCase):
    setUp = CommissionTests.setUp
    write = CommissionTests.write
    set = CommissionTests.set
    restore = CommissionTests.restore
    def uncertain(self):
        def lost(link, cmd):
            self.write(link, cmd)
            raise TimeoutError()
        c.done_reply.side_effect = lost
        with self.assertRaises(TimeoutError): self.set()
        c.done_reply.side_effect = self.write

    def test_finish_only_saves(self):
        self.uncertain()
        c.run(self.link,self.directory,"finish",confirm=lambda _:"SAVE 70")
        self.assertEqual(self.writes,["FanParaSet 1 70","NodeSaveData 1"])
        self.assertFalse((self.directory/c.PENDING).exists())

    def test_accept_without_box_writes(self):
        self.uncertain()
        with self.assertRaises(RuntimeError):
            c.run(self.link,self.directory,"accept",confirm=lambda _:"POWER CYCLE 70")
        def lost_save(link, cmd):
            self.write(link, cmd)
            raise TimeoutError()
        c.done_reply.side_effect = lost_save
        with self.assertRaises(TimeoutError):
            c.run(self.link,self.directory,"finish",confirm=lambda _:"SAVE 70")
        c.done_reply.side_effect = self.write
        c.run(self.link,self.directory,"accept",confirm=lambda _:"POWER CYCLE 70")
        self.assertEqual(self.writes,["FanParaSet 1 70", "NodeSaveData 1"])
        self.assertFalse((self.directory/c.PENDING).exists())
        self.restore()
        self.assertEqual(self.live,BASE)

    def test_finish_mismatch_refused(self):
        self.uncertain()
        self.live[c.FAN]["MIN FAN SPEED"]=444
        with self.assertRaises(RuntimeError):
            c.run(self.link,self.directory,"finish",confirm=lambda _:"SAVE 70")
        self.assertEqual(self.writes,["FanParaSet 1 70"])
        self.assertTrue((self.directory/c.PENDING).exists())

    def test_accept_unapplied_refused(self):
        self.uncertain()
        self.live=copy.deepcopy(BASE)
        with self.assertRaises(RuntimeError):
            c.run(self.link,self.directory,"accept",confirm=lambda _:"POWER CYCLE 70")
        self.assertEqual(len(self.writes),1)

class SaveReplyTests(unittest.TestCase):
    def test_save_ack_with_known_log(self):
        with patch.object(gw,"exchange",return_value="nodesavedata 1\r[DATAMNGR] SAVE - CRC 0xBF1D\rDone\r> ") as ex:
            c.done_reply(Mock(),"NodeSaveData 1")
            ex.assert_called_once()
            self.assertEqual(ex.call_args.kwargs["char_delay"],.012)
    def test_crc_without_done_is_not_ack(self):
        with patch.object(gw,"exchange",return_value="nodesavedata 1\r[DATAMNGR] SAVE - CRC 0xBF1D\r> ") as ex:
            with self.assertRaises(RuntimeError):
                c.done_reply(Mock(),"NodeSaveData 1")
            ex.assert_called_once()
    def test_timeout_once(self):
        with patch.object(gw,"exchange",side_effect=TimeoutError()) as ex:
            with self.assertRaises(RuntimeError):
                c.done_reply(Mock(),"NodeSaveData 1")
            ex.assert_called_once()

class HighCommissionTests(unittest.TestCase):
    setUp = CommissionTests.setUp
    write = CommissionTests.write

    def test_90_requires_additional_confirmation(self):
        self.live = c.with_limit(BASE, 80)
        with self.assertRaises(RuntimeError):
            c.run(self.link, self.directory, 'set', 90, lambda _: 'SET 90')
        self.assertEqual(self.writes, [])
        answers = iter(['AIRFLOW VERIFIED', 'SET 90'])
        c.run(self.link, self.directory, 'set', 90, lambda _: next(answers))
        self.assertEqual(self.writes, ['FanParaSet 1 90', 'NodeSaveData 1'])
        self.assertEqual(self.live[c.FAN][c.LIMIT], 90)

    def test_98_requires_additional_confirmation(self):
        self.live = c.with_limit(BASE, 90)
        with self.assertRaises(RuntimeError):
            c.run(self.link, self.directory, 'set', 98, lambda _: 'SET 98')
        self.assertEqual(self.writes, [])

    def test_98_commission_verified(self):
        self.live = c.with_limit(BASE, 90)
        answers = iter(['AIRFLOW VERIFIED', 'HIGH LIMIT VERIFIED', 'SET 98'])
        c.run(self.link, self.directory, 'set', 98, lambda _: next(answers))
        self.assertEqual(self.writes, ['FanParaSet 1 98', 'NodeSaveData 1'])
        self.assertEqual(self.live[c.FAN][c.LIMIT], 98)

    def test_99_is_refused(self):
        self.live = c.with_limit(BASE, 90)
        with self.assertRaises(RuntimeError):
            c.run(self.link, self.directory, 'set', 99, lambda _: '')
        self.assertEqual(self.writes, [])
