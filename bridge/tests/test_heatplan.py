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
    assert h["options"] == {"Away": 18.0, "Home": None, "Fire": 18.5, "Odd": None} and (h["from"], h["until"], h["lead"]) == (780, 0, 6.0)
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


ICS = """BEGIN:VCALENDAR
BEGIN:VEVENT
SUMMARY:Avond stoken\\, met gasten
DTSTART;TZID=W. Europe Standard Time:20261110T190000
DTEND;TZID=W. Europe Standard Time:20261110T230000
END:VEVENT
BEGIN:VEVENT
SUMMARY:Haard aan
DTSTART;VALUE=DATE:20261106
DTEND;VALUE=DATE:20261107
RRULE:FREQ=WEEKLY;BYDAY=FR,SA;UNTIL=20261231T000000Z
EXDATE;VALUE=DATE:20261114
END:VEVENT
BEGIN:VEVENT
SUMMARY:Kostenstoken
 d bespreken
DTSTART:20261112T090000Z
DTEND:20261112T100000Z
END:VEVENT
BEGIN:VEVENT
SUMMARY:Fire
DTSTART;VALUE=DATE:20261120
RRULE:FREQ=DAILY;INTERVAL=2;COUNT=3
END:VEVENT
END:VCALENDAR
""".replace("\n", "\r\n")


def test_calendar():
    import datetime as dt
    h = sb.heatplan_cfg(CFG)
    words = {"Fire": ["stoken", "haard", "fire"]}

    def picks(y, m, d):
        return sb.heatplan_cal_picks(h, words, ICS, dt.date(y, m, d))
    assert picks(2026, 11, 10) == {"2026-11-10": "Fire"}                       # a word in the title, today
    assert picks(2026, 11, 12) == {"2026-11-13": "Fire"}                       # "kostenstokend" is no match; Friday repeats
    assert picks(2026, 11, 13) == {"2026-11-13": "Fire"}                       # Saturday the 14th is an exception
    assert picks(2026, 11, 20) == {"2026-11-20": "Fire", "2026-11-21": "Fire"}  # option name; every 2 days and the weekly one
    assert picks(2026, 11, 23) == {"2026-11-24": "Fire"}                       # 20, 22, 24: three times
    assert picks(2026, 11, 25) == {}                                            # the count is used up
    assert picks(2027, 1, 1) == {}                                              # after until
    assert sb.heatplan_words("Fire", None) == ["fire"] and sb.heatplan_words("Fire", {"Fire": ["Haard", " "]}) == ["haard"]
    assert sb.heatplan_cal_picks(h, {"Fire": ["haard"]}, ICS, dt.date(2026, 11, 20)) == {"2026-11-20": "Fire", "2026-11-21": "Fire"}
    assert sb.heatplan_cal_picks(h, {"Fire": ["haard"]}, ICS, dt.date(2026, 11, 23)) == {}      # "Fire" itself no longer counts
    assert sb.heatplan_cal_url_ok("https://outlook.office365.com/owa/calendar/x/y/calendar.ics")
    assert sb.heatplan_cal_url_ok("webcal://example.org/a.ics") and not sb.heatplan_cal_url_ok("http://example.org/a.ics")
    assert not sb.heatplan_cal_url_ok("file:///etc/passwd")


def test_calendar_sources(monkeypatch):
    import asyncio
    import types
    assert sb.heatplan_cal_source({}) is None
    assert sb.heatplan_cal_source({"calendar_url": "https://x/a.ics"}) == {"kind": "ics", "url": "https://x/a.ics"}
    assert sb.heatplan_cal_source({"calendar": {"kind": "etesync", "server": "https://e"}}) is None   # no session

    class Page:
        def __init__(self, data):
            self.data, self.stoken, self.done = data, "s", True

    class Obj:
        def __init__(self, **kw):
            self.__dict__.update(kw)
    cols = [Obj(meta={"name": "Home"}, deleted=False, items=[Obj(deleted=False, content=b"BEGIN:VEVENT\nSUMMARY:Haard\nDTSTART;VALUE=DATE:20261110\nEND:VEVENT"),
                                                              Obj(deleted=True, content=b"BEGIN:VEVENT\nSUMMARY:Fire\nDTSTART;VALUE=DATE:20261111\nEND:VEVENT")]),
            Obj(meta={"name": "Work"}, deleted=False, items=[Obj(deleted=False, content=b"BEGIN:VEVENT\nSUMMARY:Fire\nDTSTART;VALUE=DATE:20261111\nEND:VEVENT")])]

    class Opts:
        def stoken(self, s):
            return self

        def limit(self, n):
            return self
    fake = types.SimpleNamespace(
        Client=lambda name, url: (name, url), FetchOptions=Opts,
        Account=types.SimpleNamespace(restore=lambda client, session, key: Obj(get_collection_manager=lambda: Obj(
            list=lambda kind, o: Page(cols if kind == "etebase.vevent" else []),
            get_item_manager=lambda col: Obj(list=lambda o: Page(col.items))))))
    monkeypatch.setitem(sys.modules, "etebase", fake)
    h = sb.heatplan_cfg(CFG)
    import datetime as dt
    text = sb.etesync_ics("https://e", "SESSION", "home")
    assert sb.heatplan_cal_picks(h, {"Fire": ["haard"]}, text, dt.date(2026, 11, 10)) == {"2026-11-10": "Fire"}
    text = sb.etesync_ics("https://e", "SESSION")
    assert sb.heatplan_cal_picks(h, {"Fire": ["haard", "fire"]}, text, dt.date(2026, 11, 10)) == {"2026-11-10": "Fire", "2026-11-11": "Fire"}


def test_calendar_windows():
    """An appointment with a time moves the window: earlier in the day today, the usual evening tomorrow."""
    import datetime as dt
    ics = """BEGIN:VCALENDAR
BEGIN:VEVENT
SUMMARY:Openhaard
DTSTART;TZID=Europe/Amsterdam:20261129T190000
DTEND;TZID=Europe/Amsterdam:20261129T230000
RRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY=MO,TU,WE,FR,SA,SU
END:VEVENT
BEGIN:VEVENT
SUMMARY:Openhaard
DTSTART;TZID=Europe/Amsterdam:20261129T100000
DTEND;TZID=Europe/Amsterdam:20261129T190000
END:VEVENT
BEGIN:VEVENT
SUMMARY:Haard
DTSTART;VALUE=DATE:20261201
DTEND;VALUE=DATE:20261202
END:VEVENT
END:VCALENDAR
"""
    h = sb.heatplan_cfg(CFG)

    def ts(d, hh, mm=0):
        return dt.datetime(2026, 11 if d > 20 else 12, d, hh, mm).timestamp()
    w = sb.heatplan_cal_windows(h, {"Fire": ["openhaard", "haard"]}, ics, dt.date(2026, 11, 29), 6)
    assert [(x["opt"], x["starts"], x["ends"]) for x in w] == [
        ("Fire", ts(29, 4), ts(29, 23)),              # today: 10:00 minus 6 hours, joined with the evening
        ("Fire", ts(30, 13), ts(30, 23)),             # tomorrow: the evening only, 19:00 minus 6 hours
        ("Fire", ts(1, 13), ts(2, 0))]                # all day on 1-12: the times of the plan (joined with that evening)
    w = sb.heatplan_cal_windows(h, {"Fire": ["openhaard"]}, ics, dt.date(2026, 12, 3), 2)
    assert [(x["starts"], x["ends"]) for x in w] == [(ts(2, 17), ts(2, 23)), (ts(4, 17), ts(4, 23)), (ts(5, 17), ts(5, 23))]   # no Thursday


def test_calendar_next_only_today():
    """Fire for a later day is not picked yet: on a day without an appointment the choice shows the first option."""
    import datetime as dt
    ts = lambda d, hh: dt.datetime(2026, 12, d, hh).timestamp()
    w = [{"opt": "Fire", "starts": ts(2, 13), "ends": ts(2, 23)}, {"opt": "Fire", "starts": ts(4, 13), "ends": ts(4, 23)}]
    opts = {"Fire": 19.0}
    assert sb.heatplan_cal_next(w, opts, ts(2, 9)) is w[0]          # today, before the window: picked ahead
    assert sb.heatplan_cal_next(w, opts, ts(2, 23) + 60) is None    # after the window, tomorrow (Thursday) has none
    assert sb.heatplan_cal_next(w, opts, ts(3, 12)) is None         # Thursday: nothing, Friday not yet
    assert sb.heatplan_cal_next(w, opts, ts(4, 0) + 60) is w[1]     # Friday after midnight: picked
    assert sb.heatplan_cal_next(w, {"Away": 18}, ts(4, 14)) is None
