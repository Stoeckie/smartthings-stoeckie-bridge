"""UniFi Protect alarms: one webhook, one device "Protect Alarms" with a button per kind."""
import asyncio
import json

import stoeckie_bridge as sb

# shaped like the payload Protect sends (seen in the openHAB and Home Assistant forums)
PLATE = {"alarm": {"name": "Known car", "sources": [], "conditions": [],
                   "triggers": [{"device": "28704E0D1234", "value": "AB-123-C", "key": "license_plate_known",
                                 "group": {"name": "Family"}, "eventId": "x", "timestamp": 1}]},
         "timestamp": 1765270000000}
LINE = {"alarm": {"name": "Driveway line", "triggers": [{"device": "28704E0DABCD", "key": "vehicle",
                                                         "zones": {"line": [1], "zone": [], "loiter": []}}]}}


def test_info_and_kinds():
    assert sb.protect_alarm_info(PLATE) == ("Known car", "knownVehicle", "license_plate_known, AB-123-C, camera 0D1234")
    assert sb.protect_alarm_info(LINE) == ("Driveway line", "detection", "vehicle, line, camera 0DABCD")
    assert sb.protect_alarm_info(None, "Back door") == ("Back door", "doorWindow", "")
    for key, kind in [("alrmGlassBreak", "glassBreak"), ("alrmSmoke", "smokeCo"), ("alrmCmonx", "smokeCo"),
                      ("alrmSiren", "siren"), ("alrmBurglar", "burglar"), ("alrmBark", "sound"),
                      ("face_known", "knownFace"), ("person_of_interest", "knownFace"), ("sensor_open", "doorWindow"),
                      ("water_leak", "waterLeak"), ("low_battery", "sensor"), ("ring", "detection"),
                      ("doorbell_ring", "detection"), ("device_offline", "site"), ("admin_access", "site"),
                      ("something_new", "other")]:
        assert sb.protect_kind(key) == kind, key


def test_fire_and_restore(monkeypatch):
    cfg = {"protect": {"token": "x"}}
    monkeypatch.setattr(sb, "load_config", lambda: cfg)
    monkeypatch.setattr(sb, "REG", sb.Registry())
    dev = sb.protect_fire(PLATE)
    d = sb.REG.devices[dev]
    assert dev == "protect-alarms" and d["type"] == "protect_alarms" and d["name"] == "Protect Alarms"
    assert d["state"]["at"] > 0 and d["state"]["kind"] == "knownVehicle" and "AB-123-C" in d["state"]["last"]
    monkeypatch.setattr(sb, "REG", sb.Registry())
    sb.protect_restore(cfg)                    # after a restart: there, at 0 (no alarm)
    assert sb.REG.devices[dev]["state"]["at"] == 0


def test_webhook_needs_the_secret(monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    tok = "s3cretS3cretS3cretS3cret"
    cfg = {"protect": {"token": tok}}
    monkeypatch.setattr(sb, "load_config", lambda: cfg)
    monkeypatch.setattr(sb, "save_config", lambda c: None)
    monkeypatch.setattr(sb, "REG", sb.Registry())

    async def run():
        app = sb.make_app("t1", None, None)
        async with TestClient(TestServer(app)) as c:
            r = await c.post("/protect/alarm/wrong", data=json.dumps(LINE))
            assert r.status == 404 and not sb.REG.devices
            r = await c.post("/protect/alarm", data=json.dumps(LINE))
            assert r.status == 404 and not sb.REG.devices
            r = await c.post("/protect/alarm", data=json.dumps(LINE), headers={"Authorization": "Bearer wrong"})
            assert r.status == 404 and not sb.REG.devices
            r = await c.post("/protect/alarm", data=json.dumps(PLATE), headers={"Authorization": "Bearer " + tok})
            assert r.status == 204 and sb.REG.devices["protect-alarms"]["state"]["kind"] == "knownVehicle"
            r = await c.post("/protect/alarm/" + tok, data=json.dumps(LINE))
            assert r.status == 204 and sb.REG.devices["protect-alarms"]["state"]["kind"] == "detection"
            r = await c.get(f"/protect/alarm/{tok}/Back%20door")
            assert r.status == 204 and sb.REG.devices["protect-alarms"]["state"]["kind"] == "doorWindow"
    asyncio.run(run())
