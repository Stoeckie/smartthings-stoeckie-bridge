"""Setup page only for this pc, addressed by IP/localhost, not posted from another site."""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("STBRIDGE_DATA", tempfile.mkdtemp())
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stoeckie_bridge as sb  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402


def run(coro):
    return asyncio.run(coro)


async def _client():
    client = TestClient(TestServer(sb.make_app("t", None)))
    await client.start_server()
    return client


def test_setup_guards():
    async def main():
        c = await _client()
        port = c.server.port
        r = await c.get("/setup")
        assert r.status == 200 and r.headers["X-Frame-Options"] == "DENY"
        r = await c.get("/setup", headers={"Host": f"evil.example:{port}"})
        assert r.status == 403  # DNS rebinding
        r = await c.post("/setup", data={"section": "fglair", "username": "a", "password": "b"},
                         headers={"Origin": "http://evil.example"}, allow_redirects=False)
        assert r.status == 403  # cross-site form post
        r = await c.post("/setup", data={"section": "fglair", "username": "a@b.nl", "password": "b"},
                         headers={"Origin": f"http://127.0.0.1:{port}"}, allow_redirects=False)
        assert r.status == 302
        r = await c.get("/stbridge/info")
        assert r.status == 200
        await c.close()
    run(main())


def test_poll_settings_from_setup_page():
    async def main():
        sb.save_config({})
        c = await _client()
        port = c.server.port
        for section, value, want in (("fglair_settings", "5", 30), ("velux_settings", "120", 120)):
            r = await c.post("/setup", data={"section": section, "poll_seconds": value},
                             headers={"Origin": f"http://127.0.0.1:{port}"}, allow_redirects=False)
            assert r.status == 302
            assert sb.load_config()[section.split("_")[0]]["poll_seconds"] == want
        await c.close()
    run(main())


def test_https_certificate():
    d = Path(tempfile.mkdtemp())
    ctx, fp = sb.setup_tls(d)
    assert ctx is not None and len(fp) == 95  # SHA-256 fingerprint AA:BB:...
    assert (d / "setup-cert.pem").exists() and (d / "setup-key.pem").exists()
    ctx2, fp2 = sb.setup_tls(d)  # reused, not regenerated
    assert fp2 == fp


def _fake_net(tmp, iface, gw_hex, ifindex, iflink):
    route = Path(tmp, "route")
    route.write_text("Iface\tDestination\tGateway \tFlags\n"
                     f"{iface}\t00000000\t{gw_hex}\t0003\n"
                     f"{iface}\t000011AC\t00000000\t0001\n")
    d = Path(tmp, "net", iface)
    d.mkdir(parents=True)
    (d / "ifindex").write_text(f"{ifindex}\n")
    (d / "iflink").write_text(f"{iflink}\n")
    return str(route), str(Path(tmp, "net"))


def test_container_gateway_bridge_network():
    """Docker bridge network: default route over a veth, gateway 172.17.0.1 is allowed for the setup page."""
    with tempfile.TemporaryDirectory() as tmp:
        route, net = _fake_net(tmp, "eth0", "010011AC", 12, 13)
        gw = sb.container_gateway(route, net)
        assert str(gw) == "172.17.0.1"


def test_container_gateway_host_network():
    """Host networking: the default route is a real interface, so the LAN router is NOT allowed."""
    with tempfile.TemporaryDirectory() as tmp:
        route, net = _fake_net(tmp, "enp3s0", "0101A8C0", 2, 2)
        assert sb.container_gateway(route, net) is None
        assert sb.container_gateway(str(Path(tmp, "missing")), net) is None


def test_setup_source_allowed_gateway():
    import ipaddress
    old = sb.SETUP_GATEWAY
    try:
        sb.SETUP_GATEWAY = ipaddress.ip_address("172.17.0.1")
        assert sb.setup_source_allowed(ipaddress.ip_address("172.17.0.1"))
        assert sb.setup_source_allowed(ipaddress.ip_address("127.0.0.1"))
        assert not sb.setup_source_allowed(ipaddress.ip_address("192.168.1.50"))
        sb.SETUP_GATEWAY = None
        assert not sb.setup_source_allowed(ipaddress.ip_address("172.17.0.1"))
    finally:
        sb.SETUP_GATEWAY = old


def test_setup_page_is_english():
    async def main():
        c = await _client()
        r = await c.get("/setup")
        text = await r.text()
        assert "Pair (open for 5 minutes)" in text and "Koppelen" not in text and 'lang="en"' in text
        await c.close()
    run(main())


def test_gateway_needs_setup_key():
    """A browser from the Docker gateway (can be the whole LAN on Docker Desktop) must enter the setup key."""
    import ipaddress
    old = sb.SETUP_GATEWAY
    sb.SETUP_GATEWAY = ipaddress.ip_address("127.0.0.1")   # the test client comes from 127.0.0.1

    async def main():
        c = await _client()
        port = c.server.port
        r = await c.get("/setup")
        assert r.status == 200 and "Setup key" in await r.text() and "AEG" not in await r.text()
        r = await c.post("/setup", data={"section": "fglair", "username": "x@y.nl", "password": "p"},
                         headers={"Origin": f"http://127.0.0.1:{port}"}, allow_redirects=False)
        assert "Setup key" in await r.text()                 # nothing saved without the key
        r = await c.post("/setup", data={"section": "setup_key", "key": "wrong"},
                         headers={"Origin": f"http://127.0.0.1:{port}"}, allow_redirects=False)
        assert "Wrong key" in await r.text()
        r = await c.post("/setup", data={"section": "setup_key", "key": sb.setup_key()},
                         headers={"Origin": f"http://127.0.0.1:{port}"}, allow_redirects=False)
        assert r.status == 302 and "stbridge_setup" in r.headers.get("Set-Cookie", "")
        r = await c.get("/setup", headers={"Cookie": "stbridge_setup=" + sb.setup_cookie_value()})
        assert r.status == 200 and "AEG" in await r.text()
        await c.close()
    try:
        run(main())
    finally:
        sb.SETUP_GATEWAY = old


def test_no_plain_setup_from_lan_without_https():
    """When the certificate could not be made, the setup page does not fall back to plain http for the LAN."""
    import ipaddress
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        lan = s.getsockname()[0]
    except OSError:
        return
    finally:
        s.close()
    if ipaddress.ip_address(lan).is_loopback:
        return
    old = list(sb.SETUP_ALLOW)
    sb.SETUP_ALLOW[:] = [ipaddress.ip_network(lan + "/32")]

    async def main():
        srv = TestServer(sb.make_app("t", None, None), host=lan)
        c = TestClient(srv)
        await c.start_server()
        r = await c.get("/setup", allow_redirects=False)
        assert r.status == 403 and "https is not available" in await r.text()
        await c.close()
        srv = TestServer(sb.make_app("t", None, 8443), host=lan)
        c = TestClient(srv)
        await c.start_server()
        r = await c.get("/setup", allow_redirects=False)
        assert r.status == 302 and r.headers["Location"].startswith("https://")
        await c.close()
    try:
        run(main())
    finally:
        sb.SETUP_ALLOW[:] = old


def test_heatplan_calendar_link():
    async def main():
        sb.save_config({})
        c = await _client()
        o = {"Origin": f"http://127.0.0.1:{c.server.port}"}

        async def post(**data):
            return await c.post("/setup", data={"section": "heatplan_calendar", **data}, headers=o, allow_redirects=False)
        assert 'id="heatplan"' not in await (await c.get("/setup")).text()
        assert (await post(url="https://x.example/a.ics")).status == 400            # no heat plan
        sb.save_config({"heat_plan": {"device": "Floor", "options": {"Fire": 19}}})
        assert (await post(url="http://x.example/a.ics")).status == 400
        assert (await post(url="")).status == 400
        assert (await post(url="webcal://x.example/zq9hidden/a.ics")).status == 302
        assert sb.load_config()["heat_plan"]["calendar"] == {"kind": "ics", "url": "https://x.example/zq9hidden/a.ics"}
        page = await (await c.get("/setup")).text()
        assert "Reads a calendar link." in page and "zq9hidden" not in page       # the link is never shown
        assert 'name="w_0" value="fire"' in page
        r = await c.post("/setup", data={"section": "heatplan_words", "w_0": " Stoken, haard ,stoken,"}, headers=o, allow_redirects=False)
        assert r.status == 302 and sb.load_config()["heat_plan"]["calendar_words"] == {"Fire": ["stoken", "haard"]}
        page = await (await c.get("/setup")).text()
        assert 'name="w_0" value="stoken, haard"' in page   # "fire" is gone
        assert (await post(url="", username="me", password="zq9pw")).status == 302   # empty link keeps it, login added
        cal = sb.load_config()["heat_plan"]["calendar"]
        assert cal["url"].endswith("a.ics") and cal["username"] == "me" and cal["password"] == "zq9pw"
        page = await (await c.get("/setup")).text()
        assert "with login." in page and "zq9pw" not in page
        r = await post(kind="etesync", server="https://e.example", username="me", password="")
        assert r.status == 400 and "the password" in await r.text() and "user name" not in await r.text()
        assert (await post(kind="etesync", server="e x", username="me", password="p")).status == 400
        seen = {}

        def login(server, user, pw):
            seen.update(server=server, user=user)
            return "SESSION"
        old, sb.etesync_login = sb.etesync_login, login
        assert (await post(kind="etesync", server="e.example", username="me", password="zq9pw", name="Home")).status == 302
        sb.etesync_login = old
        assert sb.load_config()["heat_plan"]["calendar"] == {"kind": "etesync", "server": "https://e.example",
                                                             "session": "SESSION", "name": "Home"}
        assert seen == {"server": "https://e.example", "user": "me"}
        assert 'Reads EteSync, calendar "Home".' in await (await c.get("/setup")).text()
        assert (await post(clear="1")).status == 302 and "calendar" not in sb.load_config()["heat_plan"]
        sb.save_config({})
        await c.close()
    run(main())


def test_every_part_is_in_the_overview():
    """A card on the setup page without a tile in the overview at the top (or the other way round) is a bug."""
    import re

    async def main():
        sb.save_config({"heat_plan": {"device": "Floor", "options": {"Fire": 19}}})
        c = await _client()
        page = await (await c.get("/setup")).text()
        cards = set(re.findall(r'<div class="card part" id="([^"]+)"', page))
        tiles = set(re.findall(r'<a class="item[^"]*" href="#([^"]+)"', page))
        assert cards and cards == tiles, (cards - tiles, tiles - cards)
        assert {"heatplan", "history", "newdevices", "weatherboost"} <= cards and "{" not in re.sub(r"<style>.*?</style>", "", page, flags=re.S)
        o = {"Origin": f"http://127.0.0.1:{c.server.port}"}
        r = await c.post("/setup", data={"section": "history", "enabled": "1", "max_gb": "10"}, headers=o, allow_redirects=False)
        assert r.status == 302 and sb.load_config()["claude"] == {"history": True, "history_max_gb": 10}
        r = await c.post("/setup", data={"section": "history", "max_gb": "x"}, headers=o, allow_redirects=False)
        assert sb.load_config()["claude"] == {"history": False, "history_max_gb": 10}
        r = await c.post("/setup", data={"section": "heatplan_plan", "device": "Floor 2", "from": "14:00", "until": "23:30", "sp_0": "18,5"},
                         headers=o, allow_redirects=False)
        assert r.status == 302 and sb.load_config()["heat_plan"] == {"device": "Floor 2", "options": {"Fire": 18.5}, "from": "14:00", "until": "23:30", "lead_hours": 6.0}
        r = await c.post("/setup", data={"section": "heatplan_plan", "device": "Floor 2", "from": "x", "until": "23:30"}, headers=o, allow_redirects=False)
        assert r.status == 400
        page = await (await c.get("/setup")).text()
        assert page.index('id="tuya"') < page.index('id="heatplan"') < page.index('id="velux"')    # card order = overview order
        order = re.findall(r'<a class="item[^"]*" href="#([^"]+)"', page)
        assert ".part{display:none}.part:target" in page and page.count('class="card part"') == page.count('<div class="card')
        assert [sb.setup_anchor(x) for x in ("fglair_settings", "api_pair", "heatplan_words", "buienradar", "setup_key", "unifi_remove")] == \
            ["#fglair", "#hub", "#heatplan", "#rain", "", "#unifi"]
        assert list(dict.fromkeys(order)) == re.findall(r'<div class="card part" id="([^"]+)"', page)   # the Windows network tile also opens #hub
        r = await c.post("/setup", data={"section": "weatherboost", "device": "Floor K", "from": "15:00", "until": "10:00",
                                         "below_0": "0", "add_0": "0,3", "below_1": "-3", "add_1": "0.5"}, headers=o, allow_redirects=False)
        assert r.status == 302 and r.headers["Location"].endswith("#weatherboost")
        assert sb.load_config()["weather_boost"]["steps"] == [{"below": 0.0, "add": 0.3}, {"below": -3.0, "add": 0.5}]
        assert (await c.post("/setup", data={"section": "weatherboost", "device": "Floor K", "from": "15:00", "until": "10:00"},
                             headers=o, allow_redirects=False)).status == 400
        r = await c.post("/setup", data={"section": "weatherboost", "off": "1"}, headers=o, allow_redirects=False)
        assert "weather_boost" not in sb.load_config()
        r = await c.post("/setup", data={"section": "newdevices", "enabled": "1"}, headers=o, allow_redirects=False)
        assert r.status == 302 and sb.load_config()["claude"]["notify_new_devices"] is True
        r = await c.post("/setup", data={"section": "newdevices"}, headers=o, allow_redirects=False)
        assert sb.load_config()["claude"]["notify_new_devices"] is False
        sb.save_config({})
        await c.close()
    run(main())
