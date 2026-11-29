"""Heat plan: the window, what is sent when, and that a hand-set setpoint is left alone."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stoeckie_bridge as sb  # noqa: E402

CFG = {"heat_plan": {"name": "Evening", "device": "Floor", "from": "13:00", "until": "00:00", "none": "No choice",
                     "options": {"Away": 18, "Home": None, "Fire": "18.5", "Odd": "x"}}}


def at(h, m=0, day=10):
    return time.mktime((2026, 11, day, h, m, 0, 0, 0, -1))


def test_cfg_and_window():
    h = sb.heatplan_cfg(CFG)
    assert h["options"] == {"Away": 18.0, "Home": None, "Fire": 18.5, "Odd": None} and (h["from"], h["until"]) == (780, 0)
    assert sb.heatplan_cfg({}) is None and sb.heatplan_cfg({"heat_plan": {"device": "x", "options": {}}}) is None
    assert sb.heatplan_window(at(9), 780, 0) == (at(13), at(0, day=11))        # before: the coming window
    assert sb.heatplan_window(at(20), 780, 0) == (at(13), at(0, day=11))       # inside
    assert sb.heatplan_window(at(0, 30), 780, 0) == (at(13), at(0, day=11))    # just after the end: the next one
    assert sb.heatplan_window(at(1), 22 * 60, 6 * 60) == (at(22, day=9), at(6))  # passes midnight, inside


def test_steps():
    h = sb.heatplan_cfg(CFG)
    start, end = sb.heatplan_window(at(9), h["from"], h["until"])
    s = {"pick": "Fire", "starts": start, "ends": end}
    s, send = sb.heatplan_step(h, s, at(9), 19.5)
    assert send is None and s["pick"] == "Fire" and s.get("applied") is None          # picked ahead
    s, send = sb.heatplan_step(h, s, at(13, 1), None)
    assert send is None and s.get("applied") is None                                  # setpoint unknown: wait
    s, send = sb.heatplan_step(h, s, at(13, 1), 19.5)
    assert send == 18.5 and s["base"] == 19.5 and s["applied"] == 18.5
    s, send = sb.heatplan_step(h, s, at(14), 18.5)
    assert send is None
    s2, send = sb.heatplan_step(h, {**s, "pick": "Away"}, at(15), 18.5)
    assert send == 18.0 and s2["base"] == 19.5                                        # another pick: the base stays
    s3, send = sb.heatplan_step(h, {**s, "pick": "Home"}, at(15), 18.5)
    assert send == 19.5 and s3["applied"] is None and s3["pick"] == "Home"            # option without setpoint
    s4, send = sb.heatplan_step(h, s, at(0, 1, day=11), 18.5)
    assert send == 19.5 and s4["pick"] is None and "ends" not in s4                   # window over: back, pick cleared
    s5, send = sb.heatplan_step(h, s, at(0, 1, day=11), 21.0)
    assert send is None and s5["applied"] is None                                     # changed by hand: left alone
    s6, send = sb.heatplan_step(h, {"pick": "Gone", "applied": None}, at(15), 19.5)
    assert send is None and s6["pick"] is None
