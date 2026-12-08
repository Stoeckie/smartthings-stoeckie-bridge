"""Local history store: what is kept, duplicates, the size limit, reading back, the collector."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stoeckie_bridge as sb  # noqa: E402


def ev(dev, attr, ms, value, cap="temperatureMeasurement", comp="main"):
    return {"deviceId": dev, "component": comp, "capability": cap, "attribute": attr, "epoch": ms, "value": value, "unit": "C"}


def test_row_rules():
    assert sb.History.row(ev("d", "temperature", 5, 20.5))[4:7] == (5, 20.5, "")
    assert sb.History.row(ev("d", "switch", 5, "on", "switch"))[5:7] == (None, "on")
    assert sb.History.row(ev("d", "x", 5, True))[6] == "true"
    assert sb.History.row(ev("d", "x", 5, {"a": [1, 2]}))[6] == '{"a":[1,2]}'
    assert sb.History.row(ev("d", "lockCodes", 5, '{"1":"Anna"}', "lockCodes"))[6] == "(hidden)"
    assert sb.History.row(ev("d", "text", 5, "play music", "silvervalley08660.alexaVoice"))[6] == "play music"   # kept 7 days
    assert sb.History.row(ev("", "x", 5, 1)) is None and sb.History.row(ev("d", "x", None, 1)) is None
    assert len(sb.History.row(ev("d", "x", 5, "y" * 900))[6]) == 500


def test_store_dedup_read_prune(tmp_path):
    h = sb.History(tmp_path / "h.db")
    assert oct((tmp_path / "h.db").stat().st_mode & 0o777) == "0o600"
    evs = [ev("d1", "temperature", 1000 * i, 20 + i) for i in range(10)] + [ev("d1", "switch", 3000, "on", "switch")]
    assert h.add(evs, {"d1": {"label": "Lamp", "room": "Hall", "type": "LAN"}}) == 11
    assert h.add(evs) == 0 and h.newest() == 9000
    got = h.events("d1", 2000, 4000)
    assert [(e["epoch"], e["attribute"], e["value"]) for e in got] == [
        (2000, "temperature", 22.0), (3000, "temperature", 23.0), (3000, "switch", "on"), (4000, "temperature", 24.0)] or \
        sorted((e["epoch"], e["attribute"]) for e in got) == [(2000, "temperature"), (3000, "switch"), (3000, "temperature"), (4000, "temperature")]
    s = h.stats()
    assert s["events"] == 11 and s["devices"] == 1 and s["oldest"].startswith("1970-01-01")
    assert sb.series_compact(h.events("d1", 0), 3600, "switch")["switch"]["changes_utc"] == ["01-01 00:00=on"]
    big = [ev("d2", "power", 10_000 + i, i * 1.0, "powerMeter") for i in range(60000)]
    h.add(big)
    before = h.stats()["events"]
    assert h.prune(10 ** 9) == 0
    gone = h.prune(200_000)
    after = h.stats()["events"]
    assert gone > 0 and after == before - gone and h.newest() == 10_000 + 59999     # the oldest went, the newest stays


def test_collect_pages_until_known(monkeypatch, tmp_path):
    monkeypatch.setattr(sb, "HISTORY", sb.History(tmp_path / "h.db"))
    now = 1_800_000_000_000
    monkeypatch.setattr(sb.time, "time", lambda: now / 1000)
    pages = {
        "/history/devices?locationId=L&limit=200": {"items": [ev("d1", "temperature", now - 1000 * i, 20.0 + i) for i in range(3)],
                                                    "_links": {"next": {"href": "https://api/next2"}}},
        "https://api/next2": {"items": [ev("d1", "temperature", now - 8 * 86400_000, 1.0)], "_links": {"next": {"href": "https://api/next3"}}},
    }
    calls = []
    monkeypatch.setattr(sb, "HISTORY_PAGE_WAIT", 0)
    monkeypatch.setattr(sb, "HISTORY_429_WAIT", 0)
    busy = [1]

    async def load(force=False):
        return {"loc": {"locationId": "L"}, "devices": [{"deviceId": "d1", "label": "Sensor", "roomId": "r"}], "rooms": [{"roomId": "r", "name": "Hall"}]}

    async def call(method, url, body=None, retry=True):
        if url == "https://api/next2" and busy[0]:
            busy[0] = 0
            raise RuntimeError("SmartThings GET: HTTP 429 Too Many Requests")
        calls.append(url)
        return pages[url]
    monkeypatch.setattr(sb.ST_CLOUD, "load", load)
    monkeypatch.setattr(sb.ST_CLOUD, "call", call)
    r = asyncio.run(sb.history_collect())
    assert r == {"pages": 2, "seen": 4, "added": 3} and len(calls) == 2      # older than 7 days: not kept, stop there
    assert sb.HISTORY.stats()["devices"] == 1 and sb.HISTORY.meta("backfilled")
    calls.clear()
    r = asyncio.run(sb.history_collect())
    assert r["added"] == 0 and len(calls) == 2
    assert sb.history_max_bytes({"claude": {"history_max_gb": 10}}) == 10 * 1024 ** 3
    assert sb.history_max_bytes({"claude": {"history_max_gb": "x"}}) == 10 * 1024 ** 3


def test_snapshot_battery(monkeypatch, tmp_path):
    """The SmartThings history has no battery events: the hourly snapshot stores the value with its own time."""
    monkeypatch.setattr(sb, "HISTORY", sb.History(tmp_path / "h.db"))
    monkeypatch.setattr(sb, "HISTORY_SNAPSHOT_WAIT", 0)
    cloud = {"devices": [
        {"deviceId": "r1", "label": "Nounou", "roomId": "k", "type": "LAN",
         "components": [{"id": "main", "capabilities": [{"id": "switch"}, {"id": "battery"}]}]},
        {"deviceId": "l1", "label": "Lamp", "components": [{"id": "main", "capabilities": [{"id": "switch"}]}]}],
        "rooms": [{"roomId": "k", "name": "Kitchen"}]}
    calls = []

    class Cloud:
        async def load(self):
            return cloud

        async def call(self, method, path):
            calls.append(path)
            return {"battery": {"value": 64, "unit": "%", "timestamp": "2026-12-08T13:04:15.681Z"},
                    "quantity": {"value": None}, "type": {"value": None}}
    monkeypatch.setattr(sb, "ST_CLOUD", Cloud())
    r = asyncio.run(sb.history_snapshot())
    assert calls == ["/devices/r1/components/main/capabilities/battery/status"] and r == {"read": 1, "added": 1}
    assert asyncio.run(sb.history_snapshot())["added"] == 0          # same value, same time: not stored twice
    got = sb.HISTORY.events("r1", 0)
    assert [(e["attribute"], e["value"], e["epoch"]) for e in got] == [("battery", 64.0, 1796735055681)]
