"""Echo requests (Alexa skill) and Echo voice events in the local history: parsing, duplicates, the 7-day voice
cleanup, the size limit, the tool and the collector against a fake directory listing."""
import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("STBRIDGE_DATA", tempfile.mkdtemp())
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stoeckie_bridge as sb  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestServer  # noqa: E402


def line(when, intent="AddItem", item="milk", lst="groceries", **extra):
    j = {"time": when, "locale": "en-US", "type": "IntentRequest", "intent": intent,
         "slots": {"Item": {"value": item, "er": "ER_SUCCESS_MATCH", "er_value": item.title()},
                   "List": {"value": lst, "er": "ER_SUCCESS_NO_MATCH"}},
         "new_session": True, "said": f"Added {item}.", "end": False, "user": "abc123", **extra}
    return json.dumps(j)


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def ev(dev, cap, attr, ms, value):
    return {"deviceId": dev, "component": "main", "capability": cap, "attribute": attr, "epoch": ms, "value": value}


def test_alexa_row_parse():
    r = sb.History.alexa_row(line("2026-12-01T20:42:47Z", pending="OfferAdd"))
    assert r[0] == 1796157767000 and r[1:4] == ("en-US", "IntentRequest", "AddItem")
    assert r[4:10] == ("milk", "ER_SUCCESS_MATCH", "Milk", "groceries", "ER_SUCCESS_NO_MATCH", None)
    assert r[10:17] == ("Added milk.", 0, 1, "OfferAdd", "abc123", None, None)
    assert json.loads(r[17])["intent"] == "AddItem"
    # keys may be missing; no slots at all; a time without zone is UTC
    r = sb.History.alexa_row('{"time": "2026-12-01T20:42:47", "type": "LaunchRequest"}')
    assert r[0] == 1796157767000 and r[2] == "LaunchRequest" and r[3:17] == (None,) * 14
    for bad in ("", "   ", "not json", "[1, 2]", '{"type": "x"}', '{"time": "yesterday"}'):
        assert sb.History.alexa_row(bad) is None


def test_alexa_dedupe_list_and_filter(tmp_path):
    h = sb.History(tmp_path / "h.db")
    now = time.time()
    lines = [line(iso(now - 3600 * i), item=f"item{i}") for i in range(5)] + ["garbage", ""]
    lines.append(line(iso(now - 100), intent="CheckItem", item="50% cream", lst="drugstore"))
    assert h.add_alexa(lines) == 6
    assert h.add_alexa(lines) == 0 and h.alexa_count() == 6            # the same lines read again
    got = h.alexa_list()
    assert [g["item_value"] for g in got][:3] == ["item0", "50% cream", "item1"]       # newest first
    assert [g["item_value"] for g in h.alexa_list(text="item3")] == ["item3"]
    assert [g["intent"] for g in h.alexa_list(text="check")] == ["CheckItem"]         # intent, case does not matter
    assert [g["list_value"] for g in h.alexa_list(text="drugstore")] == ["drugstore"]
    assert len(h.alexa_list(text="%")) == 1                                           # % is a letter, not a wildcard
    assert len(h.alexa_list(text="Added")) == 6                                       # what Alexa said
    assert len(h.alexa_list(since_ms=int((now - 5400) * 1000))) == 3
    assert len(h.alexa_list(limit=2)) == 2


def test_alexa_voice_kept_7_days(tmp_path):
    h = sb.History(tmp_path / "h.db")
    now = 1_800_000_000_000
    day = 86400_000
    cap = "silvervalley08660.alexaVoice"
    h.add([ev("echo", cap, "text", now - 8 * day, "old command"), ev("echo", cap, "text", now - 6 * day, "newer command"),
           ev("echo", "switch", "switch", now - 30 * day, "on"), ev("t", "temperatureMeasurement", "temperature", now - 9 * day, 20)])
    assert h.stats()["echo_voice_events"]["count"] == 2
    assert h.expire_short(now) == 1
    assert [e["value"] for e in h.events("echo", 0)] == ["on", "newer command"]        # other events stay
    assert len(h.events("t", 0)) == 1 and h.expire_short(now) == 0


def test_size_limit_never_removes_alexa_requests(tmp_path):
    h = sb.History(tmp_path / "h.db")
    h.add_alexa([line(iso(1000 + i), item=f"x{i}") for i in range(50)])      # older than every event
    h.add([ev("d2", "powerMeter", "power", 10_000 + i, i * 1.0) for i in range(60000)])
    before = h.stats()["events"]
    assert h.prune(200_000) > 0 and h.stats()["events"] < before
    assert h.alexa_count() == 50


def test_tool_and_status(monkeypatch, tmp_path):
    h = sb.History(tmp_path / "history.db")
    monkeypatch.setattr(sb, "HISTORY", h)
    monkeypatch.setattr(sb, "HISTORY_FILE", tmp_path / "history.db")
    now = time.time()
    h.add_alexa([line(iso(now - 3600 * i), item=f"thing{i}") for i in range(100)])
    h.add_alexa([line("2026-07-01T10:00:00Z", item="summer", error="boom")])

    def call(args):
        r = asyncio.run(sb.claude_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                       "params": {"name": "alexa_requests", "arguments": args}}))
        return json.loads(r["result"]["content"][0]["text"])
    tool = next(t for t in sb.CLAUDE_TOOLS if t["name"] == "alexa_requests")
    assert tool["annotations"]["readOnlyHint"] is True
    r = call({})
    assert r["hours"] == 72 and r["count"] == 72 and r["requests"][0]["item"]["value"] == "thing0"
    x = r["requests"][0]
    assert x["time_utc"].endswith(" UTC") and x["time_local"][-4:] in (" CET", "CEST")
    assert x["list"] == {"value": "groceries", "er": "ER_SUCCESS_NO_MATCH"} and x["end"] is False and "error" not in x
    r = call({"hours": "all", "text": "summer"})
    assert r["count"] == 1 and r["requests"][0]["time_utc"] == "2026-07-01 10:00:00 UTC"
    assert r["requests"][0]["time_local"] == "2026-07-01 12:00:00 CEST" and r["requests"][0]["error"] == "boom"
    assert call({"hours": 0, "limit": 5})["count"] == 5 and call({"limit": 99999, "hours": "all"})["count"] == 101
    r = asyncio.run(sb.claude_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": "alexa_requests", "arguments": {"hours": "soon"}}}))
    assert r["result"]["isError"]
    monkeypatch.setattr(sb, "load_config", lambda: {"claude": {"history": True}})
    s = asyncio.run(sb.st_tool("history_status", {}))
    assert s["echo_requests"]["count"] == 101 and s["echo_requests"]["oldest"] == "2026-07-01 10:00 UTC"
    assert s["echo_voice_events"]["count"] == 0


def test_collector_with_fake_listing(monkeypatch, tmp_path, caplog):
    h = sb.History(tmp_path / "history.db")
    monkeypatch.setattr(sb, "HISTORY", h)
    now = time.time()
    days = [time.strftime("%Y-%m-%d", time.gmtime(now - d * 86400)) for d in (0, 1, 5)]
    files = {f"requests-{d}.jsonl": "\n".join(line(f"{d}T0{i}:00:00Z", item=f"{d}-{i}") for i in range(3)) + "\n"
             for d in days}
    seen, hosts = [], []
    state = {"status": 200}

    async def handler(req):
        seen.append(req.path)
        hosts.append(req.host)
        if state["status"] != 200:
            return web.Response(status=state["status"])
        name = req.path.rsplit("/", 1)[-1]
        if not name:
            body = "".join(f'<li><a href="{n}">{n}</a></li>' for n in files) + '<li><a href="other.txt">other.txt</a></li>'
            return web.Response(text=f"<html><body><ul>{body}</ul></body></html>", content_type="text/html")
        if name in files:
            return web.Response(text=files[name])
        return web.Response(status=404)

    async def main():
        app = web.Application()
        app.router.add_get("/alexa-requests/{tail:.*}", handler)
        srv = TestServer(app, host="127.0.0.1")
        await srv.start_server()
        # the name does not exist: it only works because it is connected to the fixed address
        cfg = {"claude": {"history": True, "alexa_requests_url": f"http://requests.example.invalid:{srv.port}/alexa-requests",
                          "alexa_requests_ip": "127.0.0.1"}}
        monkeypatch.setattr(sb, "load_config", lambda: cfg)
        assert sb.alexa_requests_cfg(cfg)[0].endswith("/alexa-requests/")
        assert sb.alexa_requests_cfg({"claude": {}}) == (sb.ALEXA_REQ_URL, sb.ALEXA_REQ_IP)
        assert sb.alexa_requests_cfg({"claude": {"alexa_requests_ip": ""}})[1] == ""
        sb.ALEXA_REQ_STATE.update(error=None, first=True)
        await sb.alexa_requests_step()                                 # first run: every file
        assert h.alexa_count() == 9 and len(seen) == 4 and sb.ALEXA_REQ_STATE["first"] is False
        assert hosts[0].startswith("requests.example.invalid")
        seen.clear()
        await sb.alexa_requests_step()                                 # then today and yesterday only
        assert sorted(seen)[1:] == sorted(f"/alexa-requests/requests-{d}.jsonl" for d in days[:2]) and h.alexa_count() == 9
        files[f"requests-{days[0]}.jsonl"] += line(f"{days[0]}T09:00:00Z", item="late") + "\n"
        state["status"] = 403
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=sb.log.name):
            await sb.alexa_requests_step()
            await sb.alexa_requests_step()                             # the same error: logged once
            state["status"] = 200
            await sb.alexa_requests_step()
        msgs = [r.getMessage() for r in caplog.records if "echo requests" in r.getMessage()]
        assert msgs == ["[echo requests] reading the requests of the Alexa skill failed: HTTP 403",
                        "[echo requests] reading works again"]
        assert "example.invalid" not in " ".join(msgs) and h.alexa_count() == 10
        # empty table: all files again
        h.db.execute("DELETE FROM alexa_requests")
        h.db.commit()
        r = await sb.alexa_requests_collect(cfg=cfg)
        assert r == {"files": 3, "added": 10}
        # nothing listening on the fixed address: an error, never an exception out of the step
        cfg["claude"]["alexa_requests_ip"] = "127.0.0.1"
        cfg["claude"]["alexa_requests_url"] = "http://requests.example.invalid:9/alexa-requests/"
        sb.ALEXA_REQ_STATE["error"] = None
        await sb.alexa_requests_step()
        assert sb.ALEXA_REQ_STATE["error"]
        await srv.close()
    asyncio.run(main())
