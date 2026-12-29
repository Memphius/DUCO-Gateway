import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import gateway as gw
import commission as c
from test_service_inventory import FAN, SENSOR, VENT, DIAG
from test_gateway import EXPECTED

BASE = {cmd: gw.parse_service_parameters(cmd, raw)
        for cmd, raw in zip(gw.SERVICE_COMMANDS, (FAN, SENSOR, VENT))}
IDENTITY = "a"*64

class ProposalTests(unittest.TestCase):
    def setUp(self):
        gw.STOP.clear()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.t = 10
        self.link = Mock()
        self.link.identity = IDENTITY
        self.link.ser = object()
        self.inv = gw.ServiceInventory(self.root / "inventory", lambda: self.t)
        self.proposal = gw.ServiceProposal(self.root / "proposal.json", self.root / "pending.json")
        with patch.object(gw,"read_command",side_effect=[FAN,SENSOR,VENT]):
            for _ in range(3):
                self.inv.step(self.link,EXPECTED,DIAG,False)

    def test_move_service_entities_preserve_ids(self):
        old = ["max_high_level","max_fan_output","min_fan_speed_setting","auto_calibration",
               "humidity_setpoint","co2_setpoint","parameter_count","captured_at","backup_at"]
        configs = dict(gw.service_payloads())
        for key in old:
            p = configs[f"homeassistant/sensor/duco_gateway/service_{key}/config"]
            self.assertEqual(p["unique_id"],"duco_gateway_service_"+key)
            self.assertEqual(p["device"]["child_device"],gw.SERVICE_CHILD)
        for key in ("manual_low","manual_middle","manual_high","manual_timeout","auto_min","auto_max"):
            p = dict(gw.control_sensors())[f"homeassistant/sensor/duco_gateway/{key}/config"]
            self.assertEqual(p["unique_id"], "duco_gateway_"+key)
            self.assertEqual(p["device"]["child_device"], gw.SERVICE_CHILD)
        for _,p in gw.service_proposal_payloads():
            self.assertEqual(p["device"]["child_device"],gw.SERVICE_CHILD)
            if "command_topic" in p:
                self.assertEqual(p["entity_category"],"config")
                self.assertFalse(p["retain"])

    def test_discovery_uses_child_only_inside_parent_device_mapping(self):
        for topic, p in (*gw.service_payloads(), *gw.service_proposal_payloads(),
                         *gw.control_sensors()):
            self.assertNotIn("child_device", p, topic)
            self.assertEqual(p["device"]["identifiers"], ["duco_gateway_v1"])
            if topic.startswith("homeassistant/sensor/duco_gateway/service_") or "service_proposal" in topic:
                self.assertEqual(p["device"]["child_device"], gw.SERVICE_CHILD)
        for _, p in gw.discovery_payloads():
            self.assertNotIn("child_device", p["device"])

    def test_failure_retains_display_and_blocks_proposal(self):
        self.t += gw.SERVICE_INTERVAL
        with patch.object(gw,"read_command",side_effect=TimeoutError()):
            self.inv.step(self.link,EXPECTED,DIAG,False)
        self.assertIsNone(self.inv.state())
        self.assertEqual(self.inv.display_state()["humidity_setpoint"],70)
        self.assertIn("mislukt",self.inv.display_state()["inventory_status"])
        self.assertFalse(self.proposal.available(self.inv,self.link,False))

    def test_new_identity_discards_previous_display(self):
        self.inv.reconcile_identity("b"*64)
        self.assertIsNone(self.inv.display_state()["humidity_setpoint"])
        self.assertFalse(self.inv.proposal_ready(self.link))

    def test_stage_only_and_actual_vs_proposal(self):
        self.assertTrue(self.proposal.available(self.inv,self.link,False))
        self.proposal.command("service_humidity","65.0",self.inv,self.link,False)
        self.assertEqual(self.inv.display_state()["humidity_setpoint"],70)
        self.assertEqual(self.proposal.state(self.inv)["humidity"],65)
        draft = gw.read_service_proposal(self.proposal.path)
        self.assertEqual(draft["target"],6500)
        self.assertEqual(draft["baseline"],gw.inventory_digest(BASE))
        self.assertEqual(draft["identity"],IDENTITY)
        self.assertEqual(self.proposal.path.stat().st_mode & 0o777, 0o600)
        self.link.set_override.assert_not_called()
        self.link.open.reset_mock()
        self.proposal.command("service_co2","750",self.inv,self.link,False)
        self.assertEqual(gw.read_service_proposal(self.proposal.path)["key"],"humidity")
        self.proposal.command("service_cancel","CANCEL",self.inv,self.link,False)
        self.assertFalse(self.proposal.path.exists())
        self.link.open.assert_not_called()

    def test_reject_bad_inputs_and_unavailable(self):
        for val in ("49","81","65.5","6500","NaN","-65","65\rDataSave"):
            self.proposal.command("service_humidity",val,self.inv,self.link,False)
            self.assertFalse(self.proposal.path.exists())
        self.proposal.command("service_humidity","50",self.inv,self.link,False)
        self.assertFalse(self.proposal.path.exists()) # difference 20%
        self.proposal.command("service_humidity","65",self.inv,self.link,True)
        self.assertFalse(self.proposal.path.exists())
        self.proposal.command("service_humidity","65",self.inv,self.link,False,lambda:False)
        self.assertFalse(self.proposal.path.exists())
        self.inv.invalidate()
        self.proposal.command("service_humidity","65",self.inv,self.link,False)
        self.assertFalse(self.proposal.path.exists())

    def test_pending_blocks_proposal(self):
        self.proposal.pending.touch()
        self.assertFalse(self.proposal.available(self.inv,self.link,False))
        self.proposal.command("service_humidity","65",self.inv,self.link,False)
        self.assertFalse(self.proposal.path.exists())

    def test_retained_and_unknown_rejected(self):
        inbox=gw.Inbox(); inbox.connection(True)
        base=gw.SERVICE_BASE+"/proposal/set/"
        inbox.receive(base+"humidity",b"65",True)
        inbox.receive(base+"raw",b"65",False)
        self.assertIsNone(inbox.pop())
        inbox.receive(base+"humidity",b"65",False)
        self.assertEqual(inbox.pop()[:2],("service_humidity","65"))
        inbox.receive(base+"co2",b"750",False)
        inbox.connection(False)
        self.assertIsNone(inbox.pop())

class ServiceCommissionTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.directory=self.root/"commission"
        self.path=self.root/"proposal.json"
        self.link=Mock()
        self.live=copy.deepcopy(BASE)
        self.writes=[]
        for name,effect in (("inspect_box",lambda *a:IDENTITY),
                            ("stable_groups",lambda *a:copy.deepcopy(self.live)),
                            ("check_idle",lambda *a:None),("check_storage",lambda *a:None),("done_reply",self.write)):
            p=patch.object(c,name,side_effect=effect);p.start();self.addCleanup(p.stop)
        p=patch.object(gw,"save_service_snapshot");p.start();self.addCleanup(p.stop)

    def write(self, link, cmd):
        self.assertTrue((self.directory/c.PENDING).is_file())
        self.writes.append(cmd)
        if cmd.startswith("SensorCtrlParaSet"):
            _, idx, value=cmd.split()
            self.live[c.SENSOR][gw.SERVICE_LABELS[c.SENSOR][int(idx)]]=int(value)

    def request(self,key="humidity",target=6500):
        obj={"version":1,"key":key,"target":target,"identity":IDENTITY,
             "baseline":gw.inventory_digest(self.live),"created_at":datetime.now(timezone.utc).isoformat()}
        gw.save_service_proposal(self.path,obj)
        return obj

    def run_action(self,action,phrase):
        c.run(self.link,self.directory,action,confirm=lambda prompt: "DATASAVE ALL" if "DATASAVE ALL" in prompt else phrase,proposal_path=self.path)

    def test_humidity_set_and_restore(self):
        self.request()
        self.run_action("apply-proposal","SET HUMIDITY 65")
        self.assertEqual(self.writes,["SensorCtrlParaSet 0 6500","DataSave"])
        self.assertTrue(self.path.exists())
        self.assertTrue((self.directory/c.PENDING).is_file())
        self.assertEqual(self.live,c.with_setting(BASE,"humidity",6500))
        self.run_action("accept","POWER CYCLE HUMIDITY 65")
        self.assertFalse(self.path.exists())
        self.assertFalse((self.directory/c.PENDING).exists())
        self.run_action("restore","RESTORE HUMIDITY 7000 RAW")
        self.assertEqual(self.live,BASE)
        self.assertEqual(self.writes[-2:],["SensorCtrlParaSet 0 7000","DataSave"])
        self.assertTrue((self.directory/c.PENDING).is_file())
        self.run_action("accept-baseline","POWER CYCLE BASELINE")
        self.assertFalse((self.directory/c.PENDING).exists())
        self.assertEqual(len(self.writes),4)

    def test_co2(self):
        self.request("co2",750)
        self.run_action("apply-proposal","SET CO2 750")
        self.assertEqual(self.writes,["SensorCtrlParaSet 14 750","DataSave"])

    def test_baseline_mismatch_or_expired_proposal(self):
        obj=self.request()
        self.live[c.FAN][c.LIMIT]=80
        with self.assertRaises(RuntimeError):
            self.run_action("apply-proposal","SET HUMIDITY 65")
        self.assertEqual(self.writes,[])
        obj["created_at"]=(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()
        self.path.write_text(json.dumps(obj))
        with self.assertRaises(ValueError):
            self.run_action("apply-proposal","SET HUMIDITY 65")
        self.assertEqual(self.writes,[])

    def test_no_confirmation(self):
        self.request()
        with self.assertRaises(RuntimeError):
            self.run_action("apply-proposal","NO")
        self.assertEqual(self.writes,[])

    def test_uncertain_write_and_finish(self):
        self.request()
        def lost(link,cmd):
            self.write(link,cmd)
            raise TimeoutError()
        c.done_reply.side_effect=lost
        with self.assertRaises(TimeoutError):
            self.run_action("apply-proposal","SET HUMIDITY 65")
        self.assertEqual(self.writes,["SensorCtrlParaSet 0 6500"])
        self.assertTrue((self.directory/c.PENDING).exists())
        c.done_reply.side_effect=self.write
        self.run_action("finish","SAVE HUMIDITY 65")
        self.assertEqual(self.writes,["SensorCtrlParaSet 0 6500","DataSave"])
        self.assertTrue((self.directory/c.PENDING).exists())
        self.run_action("accept","POWER CYCLE HUMIDITY 65")
        self.assertFalse((self.directory/c.PENDING).exists())
        self.assertFalse(self.path.exists())

    def test_other_parameter_changed_blocks_save(self):
        self.request()
        def wrong(link,cmd):
            self.write(link,cmd)
            self.live[c.FAN][c.LIMIT]=61
        c.done_reply.side_effect=wrong
        with self.assertRaises(RuntimeError):
            self.run_action("apply-proposal","SET HUMIDITY 65")
        self.assertEqual(self.writes,["SensorCtrlParaSet 0 6500"])

    def test_datasave_requires_distinct_consent(self):
        self.request()
        with self.assertRaises(RuntimeError):
            c.run(self.link,self.directory,"apply-proposal",
                  confirm=lambda _: "SET HUMIDITY 65",proposal_path=self.path)
        self.assertEqual(self.writes,[])
        self.assertFalse((self.directory/c.PENDING).exists())

    def test_unhealthy_storage_prevents_any_write(self):
        self.request()
        c.check_storage.side_effect=RuntimeError("bad storage layout")
        with self.assertRaises(RuntimeError):
            self.run_action("apply-proposal","SET HUMIDITY 65")
        self.assertEqual(self.writes,[])
        self.assertFalse((self.directory/c.PENDING).exists())

    def test_storage_changes_after_parameter_write_prevent_save(self):
        self.request()
        c.check_storage.side_effect=[None,None,RuntimeError("bad storage layout")]
        with self.assertRaises(RuntimeError):
            self.run_action("apply-proposal","SET HUMIDITY 65")
        self.assertEqual(self.writes,["SensorCtrlParaSet 0 6500"])
        self.assertTrue((self.directory/c.PENDING).exists())
        self.assertNotIn("save_intent_target",json.loads((self.directory/c.PENDING).read_text()))

    def test_lost_datasave_reply_is_never_replayed(self):
        self.request()
        def lost(link,cmd):
            self.write(link,cmd)
            if cmd == "DataSave":
                raise TimeoutError()
        c.done_reply.side_effect=lost
        with self.assertRaises(TimeoutError):
            self.run_action("apply-proposal","SET HUMIDITY 65")
        pending=json.loads((self.directory/c.PENDING).read_text())
        self.assertEqual(pending["save_intent_target"],6500)
        self.assertEqual(pending["save_command"],"DataSave")
        c.done_reply.side_effect=self.write
        with self.assertRaises(RuntimeError):
            self.run_action("finish","SAVE HUMIDITY 65")
        self.assertEqual(self.writes,["SensorCtrlParaSet 0 6500","DataSave"])
        self.run_action("accept","POWER CYCLE HUMIDITY 65")
        self.assertFalse((self.directory/c.PENDING).exists())
        self.assertFalse(self.path.exists())
        self.assertEqual(len(self.writes),2)

    def test_acknowledged_datasave_cannot_be_finished_again(self):
        self.request()
        self.run_action("apply-proposal","SET HUMIDITY 65")
        self.assertTrue(json.loads((self.directory/c.PENDING).read_text())["save_acknowledged"])
        with self.assertRaises(RuntimeError):
            self.run_action("finish","SAVE HUMIDITY 65")
        self.assertEqual(self.writes,["SensorCtrlParaSet 0 6500","DataSave"])

    def test_readonly_accept_baseline_after_failed_persistence(self):
        self.request()
        self.run_action("apply-proposal","SET HUMIDITY 65")
        self.live=copy.deepcopy(BASE)
        with self.assertRaises(RuntimeError):
            self.run_action("accept","POWER CYCLE HUMIDITY 65")
        self.run_action("accept-baseline","POWER CYCLE BASELINE")
        self.assertFalse((self.directory/c.PENDING).exists())
        self.assertFalse(self.path.exists())
        self.assertEqual(self.writes,["SensorCtrlParaSet 0 6500","DataSave"])
        self.assertEqual(json.loads(c.history(self.directory)[0].read_text())["result"],"restored")

    def test_baseline_accept_rejects_mismatched_other_parameter(self):
        self.request()
        self.run_action("apply-proposal","SET HUMIDITY 65")
        self.live=copy.deepcopy(BASE)
        self.live[c.FAN][c.LIMIT]=91
        with self.assertRaises(RuntimeError):
            self.run_action("accept-baseline","POWER CYCLE BASELINE")
        self.assertTrue((self.directory/c.PENDING).exists())
        self.assertEqual(len(self.writes),2)

    def test_failed_restore_no_repeat_and_readonly_target_acceptance(self):
        self.request()
        self.run_action("apply-proposal","SET HUMIDITY 65")
        self.run_action("accept","POWER CYCLE HUMIDITY 65")
        self.run_action("restore","RESTORE HUMIDITY 7000 RAW")
        self.live=c.with_setting(BASE,"humidity",6500)
        with self.assertRaises(RuntimeError):
            self.run_action("restore","RESTORE HUMIDITY 7000 RAW")
        self.run_action("accept","POWER CYCLE HUMIDITY 65")
        self.assertFalse((self.directory/c.PENDING).exists())
        result=json.loads(c.history(self.directory)[-1].read_text())
        self.assertTrue(result["restore_failed"])
        self.assertEqual(result["result"],"applied")
        self.assertEqual(len(self.writes),4)

    def test_accept_requires_operator_confirmation(self):
        self.request()
        self.run_action("apply-proposal","SET HUMIDITY 65")
        with self.assertRaises(RuntimeError):
            self.run_action("accept","NO")
        self.assertTrue((self.directory/c.PENDING).exists())
        self.assertEqual(len(self.writes),2)

DATA_INFO = """datainfo
  [DATAMNGR] INFO (sw14033 - v1 - OK)
  idx|name      |mid|size|ver|l2d|state
   0 |BOARD     |  0|  12|  4| no|OK
   1 |RF DLL    | 12|  55|  2|yes|OK
   2 |RF NL     |  2|  76|  1| no|OK
   3 |SNSR CTRL |  9|  44|  5|yes|OK
   4 |VENTCTRL  | 41| 168|  5|yes|OK
   5 |DEVPARA   | 43| 324|  5| no|OK
   6 |FAN CALIB | 42|  20|  1|yes|OK
   7 |FAN CTRL  | 44|  10|  5|yes|OK
  Use: 8/8

>
"""

class StorageTests(unittest.TestCase):
    def test_confirmed_datainfo_layout(self):
        c.parse_storage_info(DATA_INFO)
        c.parse_storage_info(DATA_INFO.replace("\n","\r"))

    def test_reject_incomplete_or_different_storage(self):
        for raw in (DATA_INFO.replace("Use: 8/8","Use: 7/8"),
                    DATA_INFO.replace("SNSR CTRL","OTHER"),
                    DATA_INFO.replace("44|  5","45|  5"),
                    DATA_INFO.replace("yes|OK","yes|ERR"),
                    DATA_INFO.replace("sw14033","sw14034"),
                    DATA_INFO.replace("SNSR CTRL |  9","SNSR CTRL |  8"),
                    DATA_INFO.rsplit(">",1)[0]):
            with self.subTest(raw=raw):
                with self.assertRaises(RuntimeError):
                    c.parse_storage_info(raw)

    def test_check_storage_only_reads_datainfo(self):
        with patch.object(gw,"exchange",return_value=DATA_INFO) as exchange:
            link=Mock()
            c.check_storage(link)
            exchange.assert_called_once_with(link.open.return_value,"DataInfo")

    def test_datasave_acknowledgement_is_exact(self):
        with patch.object(gw,"exchange",return_value="datasave\r[DATAMNGR] SAVE - CRC 0xBF1D\rDone\r> ") as exchange:
            c.done_reply(Mock(),"DataSave")
            exchange.assert_called_once()
        with patch.object(gw,"exchange",return_value="datasave\r[DATAMNGR] SAVE - CRC 0xBF1D\r> ") as exchange:
            with self.assertRaises(RuntimeError):
                c.done_reply(Mock(),"DataSave")
            exchange.assert_called_once()

class SensorProtocolTests(unittest.TestCase):
    def test_only_allowlisted_sensor_fields(self):
        with patch.object(gw,"exchange",return_value="sensorctrlparaset 0 6500\rDone\r> ") as ex:
            c.done_reply(Mock(),"SensorCtrlParaSet 0 6500")
            for cmd in ("SensorCtrlParaSet 1 0","SensorCtrlParaSet 0 10001",
                        "SensorCtrlParaSet 14 2001","SensorCtrlParaSet 14 1",
                        "SensorCtrlParaSet 0 6500\rDataSave"):
                with self.assertRaises(RuntimeError):
                    c.done_reply(Mock(),cmd)
            ex.assert_called_once()

if __name__=="__main__":
    unittest.main()
