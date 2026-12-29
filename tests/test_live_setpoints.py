import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import gateway as gw
from test_service_inventory import FAN, SENSOR, VENT
from test_gateway import EXPECTED

BASE={cmd:gw.parse_service_parameters(cmd,raw)
      for cmd,raw in zip(gw.SERVICE_COMMANDS,(FAN,SENSOR,VENT))}

class LiveSetpointTests(unittest.TestCase):
    def setUp(self):
        gw.STOP.clear()
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.t=10
        self.online=True
        self.epoch=1
        self.link=Mock()
        self.link.identity="a"*64
        self.link.ser=object()
        self.inv=gw.ServiceInventory(self.root/"inventory",lambda:self.t)
        self.live=copy.deepcopy(BASE)
        self.inv.capture(self.live,self.link)
        self.new()
        self.writes=[]
        for name, effect in (("fresh", lambda *a:copy.deepcopy(self.live)),("write_once",self.write),
                             ("idle",lambda *a:None)):
            p=patch.object(gw.LiveSetpoints,name,side_effect=effect)
            m=p.start();self.addCleanup(p.stop)
            setattr(self,name,m)
        for name in ("live_storage_ok","exchange"):
            p=patch.object(gw,name);p.start();self.addCleanup(p.stop)

    def new(self):
        self.s=gw.LiveSetpoints(self.root/"journal",self.root/"pending",
                                self.root/"legacy",self.root/"lock",lambda:self.t)

    def write(self,link,command):
        record=json.loads(self.s.path.read_text())
        self.assertEqual(self.s.path.stat().st_mode & 0o777,0o600)
        self.writes.append(command)
        if command=="DataSave":
            self.assertEqual(record["phase"],"save_intent")
        else:
            self.assertEqual(record["phase"],"ram_intent")
            _,index,value=command.split()
            self.live["SensorCtrlParaGet"][{"0":"HUM SETPOINT","14":"CO2 SETPOINT"}[index]]=int(value)

    def command(self,name,value,enabled=True,owned=False,data=EXPECTED):
        self.s.command(name,value,enabled,owned,data,self.epoch,lambda:self.online)

    def tick(self,enabled=True,owned=False,data=EXPECTED):
        return self.s.tick(self.link,self.inv,enabled,owned,data,self.epoch,lambda:self.online)

    def edit(self):
        self.command("service_humidity","65")
        self.assertTrue(self.tick())

    def test_direct_setpoint_readback_and_no_save(self):
        self.edit()
        self.assertEqual(self.writes,["SensorCtrlParaSet 0 6500"])
        self.assertEqual(self.inv.display_state()["humidity_setpoint"],65)
        self.assertEqual(self.s.state(self.inv,True)["humidity"],65)
        self.assertEqual(self.s.record["phase"],"ram_verified")
        self.assertFalse(self.s.blocking())
        self.tick()
        self.assertEqual(len(self.writes),1)

    def test_retry_read_only_before_write(self):
        self.fresh.side_effect=[TimeoutError(),copy.deepcopy(BASE),dict(BASE,SensorCtrlParaGet=dict(BASE["SensorCtrlParaGet"],**{"HUM SETPOINT":6500}))]
        self.command("service_humidity","65")
        self.tick()
        self.assertEqual(self.writes,[])
        self.t+=10
        self.tick()
        self.assertEqual(self.writes,["SensorCtrlParaSet 0 6500"])
        self.assertEqual(self.s.record["phase"],"ram_verified")

    def test_uncertain_ack_readback_no_duplicate(self):
        def lost(*a):
            self.write(*a);raise TimeoutError()
        self.write_once.side_effect=lost
        self.edit()
        self.assertEqual(self.s.record["phase"],"ram_verified")
        self.new()
        self.tick()
        self.assertEqual(self.writes,["SensorCtrlParaSet 0 6500"])
        self.assertFalse(self.s.blocking())

    def test_write_and_read_uncertain_then_restart(self):
        self.fresh.side_effect=[copy.deepcopy(BASE),TimeoutError()]
        self.edit()
        self.assertEqual(self.s.record["phase"],"ram_intent")
        self.new()
        self.fresh.side_effect=lambda *a:copy.deepcopy(self.live)
        self.tick()
        self.assertEqual(self.s.record["phase"],"ram_verified")
        self.assertEqual(len(self.writes),1)

    def test_unrelated_change_blocks(self):
        def bad(*a):
            self.write(*a);self.live["FanParaGet"]["HEAD COUNT"]=5
        self.write_once.side_effect=bad
        self.edit()
        self.assertTrue(self.s.blocking())
        self.command("service_co2","750")
        self.tick()
        self.assertEqual(len(self.writes),1)

    def test_bounds_and_steps(self):
        for val in ("49","81","65.5","6500","NaN","50","80.1"):
            self.command("service_humidity",val)
            self.tick()
        # Multiple 10%-point adjustments allowed; one target of 50 from 70 not.
        self.assertEqual(self.writes,[])
        self.command("service_co2","750")
        self.tick()
        self.assertEqual(self.writes,["SensorCtrlParaSet 14 750"])

    def test_disabled_owned_pending_and_legacy(self):
        self.s.legacy.write_text("old")
        self.command("service_humidity","65",enabled=False)
        self.command("service_humidity","65",owned=True)
        self.s.pending.touch()
        self.command("service_humidity","65")
        self.tick()
        self.assertEqual(self.writes,[])
        self.s.pending.unlink()
        self.tick()
        self.assertEqual(self.writes,[])
        self.command("service_cancel","CANCEL",enabled=False)
        self.assertFalse(self.s.legacy.exists())

    def test_request_expiry_and_cancel(self):
        self.command("service_humidity","65")
        self.t+=181
        self.tick()
        self.command("service_humidity","65")
        self.command("service_cancel","CANCEL")
        self.tick()
        self.command("service_humidity","65")
        self.epoch+=1
        self.tick()
        self.assertEqual(self.writes,[])

    def test_separate_save_and_cycle(self):
        self.edit()
        self.command("service_save_confirm","SAVE")
        self.tick()
        self.assertEqual(len(self.writes),1)
        self.command("service_save_arm","ARM")
        self.command("service_save_confirm","SAVE")
        self.tick()
        self.assertEqual(self.writes,["SensorCtrlParaSet 0 6500","DataSave"])
        self.assertEqual(self.s.record["phase"],"save_intent")
        self.assertTrue(self.s.blocking())
        self.new();self.tick()
        self.assertEqual(len(self.writes),2)
        self.command("service_cycle_confirm","CYCLE")
        self.tick()
        self.assertFalse(self.s.path.exists())
        self.assertIn("Permanent bevestigd",self.s.message)
        self.assertEqual(len(self.writes),2)

    def test_save_confirmation_expires(self):
        self.edit()
        self.command("service_save_arm","ARM")
        self.t+=121
        self.command("service_save_confirm","SAVE")
        self.tick()
        self.assertEqual(len(self.writes),1)

    def test_save_uncertain_never_replay_baseline_after_cycle(self):
        self.edit()
        def lost(*a):
            self.write(*a);raise TimeoutError()
        self.write_once.side_effect=lost
        self.command("service_save_arm","ARM")
        self.command("service_save_confirm","SAVE")
        self.tick()
        self.assertEqual(self.s.record["phase"],"save_intent")
        self.live=copy.deepcopy(BASE)
        self.command("service_cycle_confirm","CYCLE")
        self.tick()
        self.assertFalse(self.s.path.exists())
        self.assertIn("opslag niet gelukt",self.s.message)
        self.assertEqual(len(self.writes),2)

    def test_discovery_parent_and_version(self):
        configs=dict(gw.control_payloads(80))
        p=configs["homeassistant/select/duco_gateway/preset/config"]
        self.assertEqual(p["options"],list(gw.PRESETS))
        self.assertEqual(p["device"]["identifiers"],["duco_gateway_v1"])
        self.assertEqual(p["device"]["sw_version"],gw.VERSION)
        source=Path(gw.__file__).with_name("enable-control.sh").read_text()
        self.assertIn('VERSION = "'+gw.VERSION+'"',source)
        self.assertNotIn("1.1.3",source)
        self.assertIn("*control_payloads(control.maximum or 60)",Path(gw.__file__).read_text())

    def test_session_disconnect_during_preflight(self):
        def lose(*a):
            self.online=False
            return copy.deepcopy(BASE)
        self.fresh.side_effect=lose
        self.command("service_humidity","65")
        self.tick()
        self.assertEqual(self.writes,[])
        self.assertFalse(self.s.path.exists())

    def test_service_commands_retained_rejected(self):
        inbox=gw.Inbox();inbox.connection(True)
        for key in ("humidity","co2","save_arm","save_confirm","cycle_confirm"):
            inbox.receive(gw.SERVICE_BASE+"/proposal/set/"+key,b"65",True)
        self.assertIsNone(inbox.pop())

if __name__=="__main__":
    unittest.main()
