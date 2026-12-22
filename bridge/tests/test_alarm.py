"""Alarms of the Echos."""
import asyncio
import datetime as dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stoeckie_bridge as sb  # noqa: E402


def test_alarm_when():
    now = dt.datetime(2026, 12, 22, 23, 41)
    assert sb.alarm_when("8:30", None, now) == "2026-12-23T08:30:00"
    assert sb.alarm_when("23:50", None, now) == "2026-12-22T23:50:00"
    assert sb.alarm_when("07:00", "2026-12-31", now) == "2026-12-31T07:00:00"
    for bad in (("25:00", None), ("", None), ("8", None), ("08:00", "2026-12-22")):
        with pytest.raises(ValueError):
            sb.alarm_when(*bad, now)


def test_alarm_list_and_names(monkeypatch):
    class E:
        login = object()
        devs = {"S1": {"accountName": "Papa", "deviceType": "T"}, "S2": {"accountName": "Mama", "deviceType": "T"}}

    async def call(method, path, body=None, app=False):
        return 200, {"notifications": [
            {"type": "Alarm", "deviceSerialNumber": "S1", "originalDate": "2026-12-23", "originalTime": "08:30:00.000",
             "status": "ON", "notificationIndex": "x"}, {"type": "Timer", "deviceSerialNumber": "S1"}]}
    monkeypatch.setattr(sb, "_echo_live", lambda: E)
    monkeypatch.setattr(sb, "_alexa_call", call)
    r = asyncio.run(sb.admin_alexa_alarm({"echo": "papa"}))
    assert r["alarms"] == [{"echo": "Papa", "date": "2026-12-23", "time": "08:30", "status": "ON", "repeat": None, "id": "x"}]
    assert asyncio.run(sb.admin_alexa_alarm({"echo": "mama"}))["alarms"] == []
    with pytest.raises(ValueError):
        asyncio.run(sb.admin_alexa_alarm({"action": "create", "echo": "Pap", "time": "8:30"}))
