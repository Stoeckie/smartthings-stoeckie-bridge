"""SmartThings cloud devices passed on to Home Assistant."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stoeckie_bridge as sb  # noqa: E402


def st(value, attr="soundDetected"):
    return {"components": {"main": {"cap": {attr: {"value": value, "timestamp": "2026-12-22T06:00:00.000Z"}, "other": {"value": 1}}}}}


def test_mirror_new():
    seen = {}
    old = [{"attribute": "soundDetected", "epoch": 5, "value": "dogBarking"}, {"attribute": "soundDetected", "epoch": 9, "value": "dogBarking"}]
    r = sb.mirror_new("tv_sound", st("noSound"), old, seen)          # start: only the current value, no old events
    assert [(x["attribute"], x["value"]) for x in r] == [("soundDetected", "noSound")] and r[0]["at"] > 0
    assert sb.mirror_new("tv_sound", st("noSound"), old, seen) == []
    r = sb.mirror_new("tv_sound", st("noSound"), old + [{"attribute": "soundDetected", "epoch": 20, "value": "dogBarking"}], seen)
    assert [x["value"] for x in r] == ["dogBarking", "noSound"] and r[0]["at"] == 20
    assert sb.mirror_new("tv_light", st(None, "illuminance"), None, {}) == []


def test_control_command():
    c = {"id1": "office_a"}
    assert sb.control_command(c, {"name": "office_a", "command": "on"}) == ("id1", {"component": "main", "capability": "switch", "command": "on"})
    d, cmd = sb.control_command(c, {"name": "office_a", "command": "setLevel", "level": "140"})
    assert d == "id1" and cmd["arguments"] == [100]
    for bad in (None, {}, {"name": "x", "command": "on"}, {"command": "on"}, {"name": "office_a", "command": "unlock"},
                {"name": "office_a", "command": "setLevel", "level": "a"}):
        assert sb.control_command(c, bad) is None


def test_control_state():
    seen = {}
    r = sb.mirror_new("office_a", st("on", "switch"), [], seen, sb.CONTROL_ATTRS)
    assert [(x["attribute"], x["value"]) for x in r] == [("switch", "on")]
    assert sb.mirror_new("tv", st("on", "switch"), [], {}) == []
