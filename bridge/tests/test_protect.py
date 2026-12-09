"""UniFi Protect alarms: the webhook of the Alarm Manager becomes a device per alarm."""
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


def test_info():
    assert sb.protect_alarm_info(PLATE) == ("Known car", "license_plate_known, AB-123-C, camera 0D1234")
    assert sb.protect_alarm_info(LINE) == ("Driveway line", "vehicle, line, camera 0DABCD")
    assert sb.protect_alarm_info(None, "Back door") == ("Back door", "")
    assert sb.protect_slug("Driveway line!") == "driveway-line"


def test_fire_and_restore(monkeypatch, tmp_path):
    cfg = {}
    monkeypatch.setattr(sb, "load_config", lambda: cfg)
    monkeypatch.setattr(sb, "save_config", lambda c: None)
    monkeypatch.setattr(sb, "REG", sb.Registry())
    dev = sb.protect_fire(PLATE)
    d = sb.REG.devices[dev]
    assert dev == "protect-alarm-known-car" and d["type"] == "protect_alarm" and d["name"] == "Protect Alarm Known car"
    assert d["state"]["at"] > 0 and "AB-123-C" in d["state"]["last"]
    assert cfg["protect"]["alarms"] == {"known-car": "Known car"}
    first = d["state"]["at"]
    sb.protect_fire(PLATE)
    assert sb.REG.devices[dev]["state"]["at"] >= first
    monkeypatch.setattr(sb, "REG", sb.Registry())
    sb.protect_restore(cfg)                    # after a restart: known, at 0 (no alarm)
    assert sb.REG.devices[dev]["state"]["at"] == 0


def test_webhook_needs_the_secret(monkeypatch, aiohttp_client=None):
    from aiohttp.test_utils import TestClient, TestServer
    cfg = {"protect": {"token": "s3cretS3cretS3cretS3cret"}}
    monkeypatch.setattr(sb, "load_config", lambda: cfg)
    monkeypatch.setattr(sb, "save_config", lambda c: None)
    monkeypatch.setattr(sb, "REG", sb.Registry())

    async def run():
        app = sb.make_app("t1", None, None)
        async with TestClient(TestServer(app)) as c:
            r = await c.post("/protect/alarm/wrong", data=json.dumps(LINE))
            assert r.status == 404 and not sb.REG.devices
            r = await c.post("/protect/alarm/s3cretS3cretS3cretS3cret", data=json.dumps(LINE),
                             headers={"Content-Type": "application/json"})
            assert r.status == 204 and "protect-alarm-driveway-line" in sb.REG.devices
            r = await c.get("/protect/alarm/s3cretS3cretS3cretS3cret/Back%20door")
            assert r.status == 204 and "protect-alarm-back-door" in sb.REG.devices
    asyncio.run(run())
