"""Weather boost: frost in the forecast gives the slow kitchen floor a few tenths more."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stoeckie_bridge as sb  # noqa: E402

W = {"weather_boost": {"device": "Floor", "from": "15:00", "until": "10:00",
                       "steps": [{"below": 0, "add": 0.3}, {"below": -3, "add": 0.5}, {"below": "x", "add": 1}]}}


def at(d, h, m=0):
    return time.mktime((2026, 12, d, h, m, 0, 0, 0, -1))


def test_cfg_and_add():
    w = sb.wb_cfg(W)
    assert w["steps"] == [(-3.0, 0.5), (0.0, 0.3)] and (w["from"], w["until"]) == (900, 600)
    assert sb.wb_cfg({}) is None and sb.wb_cfg({"weather_boost": {"device": "x", "steps": []}}) is None
    assert [sb.wb_add(w["steps"], t) for t in (None, 2, 0, -0.1, -3, -3.5)] == [0, 0, 0, 0.3, 0.3, 0.5]
    hours = [(at(1, h), 5 - h * 0.5) for h in range(24)] + [(at(2, h), -4 + h) for h in range(24)]
    s, e = sb.heatplan_window(at(1, 16), 900, 600)
    assert (s, e) == (at(1, 15), at(2, 10))
    assert sb.wb_tmin(hours, s, e) == -6.5                     # 1 December 23:00 is the coldest hour in the window
    assert sb.wb_tmin(hours, at(2, 2), at(2, 6)) == -2.0
    assert sb.wb_tmin([], s, e) is None


def test_steps():
    w = sb.wb_cfg(W)
    s0, e0 = at(1, 15), at(2, 10)
    s, send = sb.wb_step(w, {}, at(1, 14), s0, e0, 0.3, 19.0)
    assert send is None and s == {}                                # before the window
    s, send = sb.wb_step(w, {}, at(1, 15, 5), s0, e0, 0.3, None)
    assert send is None                                            # setpoint unknown: next round
    s, send = sb.wb_step(w, {}, at(1, 15, 5), s0, e0, 0.3, 19.0)
    assert send == 19.3 and s["base"] == 19.0 and s["applied"] == 19.3
    s2, send = sb.wb_step(w, s, at(1, 22), s0, e0, 0.3, 19.3)
    assert send is None and s2 == s
    s2, send = sb.wb_step(w, s, at(1, 22), s0, e0, 0.5, 19.3)
    assert send == 19.5 and s2["base"] == 19.0                     # colder forecast: more, from the same base
    s3, send = sb.wb_step(w, s2, at(2, 10, 5), s0, e0, 0.5, 19.5)
    assert send == 19.0 and s3["applied"] is None                  # window over: own setpoint back
    s4, send = sb.wb_step(w, s2, at(1, 23), s0, e0, 0.5, 20.0)
    assert send is None and s4["hand"] == e0 and s4["applied"] is None    # changed by hand: left alone
    s5, send = sb.wb_step(w, s4, at(2, 1), s0, e0, 0.5, 20.0)
    assert send is None and s5["hand"] == e0                       # still left alone during this window
    s6, send = sb.wb_step(w, s4, at(2, 15, 5), at(2, 15), at(3, 10), 0.3, 20.0)
    assert send == 20.3 and "hand" not in s6                       # the next window works again, from the new base
    s7, send = sb.wb_step(w, s, at(1, 23), s0, e0, 0.0, 19.3)
    assert send == 19.0                                            # frost gone from the forecast: back
