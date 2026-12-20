"""Admin tools for Claude: input checks, secret masking, the driver package and the tool gate."""
import asyncio
import io
import os
import sys
import tempfile
import zipfile
from pathlib import Path

os.environ.setdefault("STBRIDGE_DATA", tempfile.mkdtemp())
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stoeckie_bridge as sb  # noqa: E402
import pytest  # noqa: E402


def test_ref_and_repo_checks():
    assert sb.admin_ref("E1A6B0A") == "e1a6b0a"
    for bad in ("main", "e1a6", "e1a6b0a; rm", "../x", ""):
        with pytest.raises(ValueError):
            sb.admin_ref(bad)
    assert sb.admin_repo(None, "smartthings-lifx-local") == ("Stoeckie", "smartthings-lifx-local")
    for owner, repo in (("someone", "smartthings-x"), ("Stoeckie", "other"), ("Stoeckie", "smartthings-../x")):
        with pytest.raises(ValueError):
            sb.admin_repo(owner, repo)


def test_mask_secrets():
    t = sb.admin_mask('Authorization: Bearer 0123456789abcdef0123 access_token="abcd1234efgh" code 123-45-678 ok')
    assert "0123456789abcdef" not in t and "abcd1234efgh" not in t and "123-45-678" not in t and t.endswith("ok")
    assert sb.admin_mask("[t6] session closed: closed") == "[t6] session closed: closed"


def test_driver_zip_like_the_cli():
    files = {"config.yaml": b'name: "LIFX (local)"\npackageKey: "lifx-local"\n',
             "profiles/a.yaml": b"name: a\n", "profiles/readme.md": b"x",
             "src/init.lua": b"-- init", "src/lib/x.lua": b"--", "src/test/t.lua": b"--", "tests/test_x.py": b"",
             "README.md": b"r"}
    z, info = sb.admin_driver_zip(files, "")
    names = sorted(zipfile.ZipFile(io.BytesIO(z)).namelist())
    assert names == ["config.yml", "profiles/a.yml", "src/init.lua", "src/lib/x.lua"]
    assert info["packageKey"] == "lifx-local" and info["name"] == "LIFX (local)"
    sub = {"driver/" + k: v for k, v in files.items()}
    z2, info2 = sb.admin_driver_zip(sub, "driver")
    assert info2["packageKey"] == "lifx-local"
    with pytest.raises(RuntimeError):
        sb.admin_driver_zip({"src/init.lua": b""}, "")
    with pytest.raises(ValueError):
        sb.admin_driver_zip(files, "../etc")


def test_tools_only_when_switched_on():
    sb.save_config({"claude": {"enabled": True}})
    r = asyncio.run(sb.claude_rpc({"id": 1, "method": "tools/list"}))
    assert "hub_log" in {t["name"] for t in r["result"]["tools"]}  # always listed, so the list never changes
    r = asyncio.run(sb.claude_rpc({"id": 2, "method": "tools/call", "params": {"name": "bridge_log", "arguments": {}}}))
    assert r["result"]["isError"] and "off" in r["result"]["content"][0]["text"]
    sb.save_config({"claude": {"enabled": True, "admin": {"enabled": True}}})
    r = asyncio.run(sb.claude_rpc({"id": 3, "method": "tools/list"}))
    assert {"hub_log", "driver_deploy", "bridge_log", "bridge_update", "admin_hubs"} <= {t["name"] for t in r["result"]["tools"]}
    sb.LOG_FILE.write_text("a line\nBearer abcdefabcdef1234 secret\nlast\n", encoding="utf-8")
    r = asyncio.run(sb.claude_rpc({"id": 4, "method": "tools/call", "params": {"name": "bridge_log",
                                                                                 "arguments": {"lines": 10}}}))
    text = r["result"]["content"][0]["text"]
    assert "last" in text and "abcdefabcdef1234" not in text


def test_bridge_update_needs_the_new_run_cmd(tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "HERE", tmp_path)
    (tmp_path / "run.cmd").write_text("python stoeckie_bridge.py")
    with pytest.raises(RuntimeError, match="install-remote"):
        asyncio.run(sb.admin_bridge_update({"ref": "e1a6b0a"}))


def test_fetch_reads_the_whole_archive(monkeypatch):
    """GitHub sends the archive in pieces: all of them must be read (19c read only the first ones)."""
    import gzip
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for i in range(30):
            data = os.urandom(20000)
            ti = tarfile.TarInfo(f"repo-abc/src/f{i}.bin")
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    blob = buf.getvalue()
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    async def handler(req):
        resp = web.StreamResponse()
        await resp.prepare(req)
        for i in range(0, len(blob), 7000):
            await resp.write(blob[i:i + 7000])
            await asyncio.sleep(0.001)
        return resp

    async def main():
        app = web.Application()
        app.router.add_get("/{tail:.*}", handler)
        srv = TestServer(app)
        await srv.start_server()
        real = sb.aiohttp.ClientSession

        class S(real):
            def get(self, url, **kw):
                return super().get(str(srv.make_url("/x")), **kw)
        monkeypatch.setattr(sb.aiohttp, "ClientSession", S)
        files = await sb.admin_fetch_tree("Stoeckie", "smartthings-x", "abcdef1")
        await srv.close()
        return files
    files = asyncio.run(main())
    assert len(files) == 30 and all(len(v) == 20000 for v in files.values())


def test_update_with_other_packages_waits_for_approval(tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "HERE", tmp_path)
    monkeypatch.setattr(sb, "STAGED", tmp_path / "staged")
    (tmp_path / "run.cmd").write_text("if exist stoeckie_bridge.next.py ...")
    (tmp_path / "requirements.txt").write_text("aiohttp==3.9.0 \\\n    --hash=sha256:aa\n")
    new_req = b"aiohttp==3.9.5 \\\n    --hash=sha256:bb\nnewpkg==1.0 \\\n    --hash=sha256:cc\n"

    async def fake_tree(owner, repo, ref):
        return {"bridge/stoeckie_bridge.py": b'VERSION = "2099-01-01a"\n', "bridge/requirements.txt": new_req}

    ages = {"aiohttp": 30.0, "newpkg": 10.0}

    async def fake_age(session, name, version):
        return ages[name]
    monkeypatch.setattr(sb, "admin_fetch_tree", fake_tree)
    monkeypatch.setattr(sb, "_pkg_age_days", fake_age)
    r = asyncio.run(sb.admin_bridge_update({"ref": "abcdef1"}))
    assert r["needs_approval"] and {c["package"] for c in r["package_changes"]} == {"aiohttp", "newpkg"}
    st = sb.staged_update()
    assert st["state"] == "waiting" and st["to"] == "2099-01-01a"
    html = sb.claude_setup_html({"claude": {}})
    assert "waiting for your approval" in html and "aiohttp: 3.9.0" in html and "newpkg: new" in html
    assert not (tmp_path / "stoeckie_bridge.next.py").exists()
    ages["newpkg"] = None  # not on PyPI: refused (age itself no longer matters, owner 20-12-2026)
    with pytest.raises(RuntimeError, match="not found on PyPI"):
        asyncio.run(sb.admin_bridge_update({"ref": "abcdef1"}))


def test_approved_update_installs_tests_and_restarts(tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "HERE", tmp_path)
    monkeypatch.setattr(sb, "STAGED", tmp_path / "staged")
    (tmp_path / "staged").mkdir()
    (tmp_path / "staged" / "stoeckie_bridge.py").write_bytes(b'VERSION = "2099-01-01a"\n')
    (tmp_path / "staged" / "requirements.txt").write_bytes(b"x==1 --hash=sha256:aa\n")
    (tmp_path / "requirements.txt").write_bytes(b"x==0 --hash=sha256:bb\n")
    import json as _j
    (tmp_path / "staged" / "meta.json").write_text(_j.dumps({"t": sb.time.time(), "ref": "abcdef1", "from": "old",
                                                             "to": "2099-01-01a", "changes": [], "state": "waiting"}))
    calls = []

    class R:
        returncode, stdout, stderr = 0, "", ""
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: calls.append(args) or R())
    monkeypatch.setattr(sb, "_load_test", lambda path, want: (True, ""))
    restarted = []
    monkeypatch.setattr(sb, "_restart_into", lambda new, v, ref: restarted.append(v))
    asyncio.run(sb.apply_staged_update())
    assert calls and "--require-hashes" in calls[0] and restarted == ["2099-01-01a"]
    assert (tmp_path / "requirements.txt").read_bytes() == b"x==1 --hash=sha256:aa\n"
    assert (tmp_path / "requirements.prev.txt").read_bytes() == b"x==0 --hash=sha256:bb\n"
    assert sb.staged_update()["state"] == "done"


RUN_HEAD = (b'@echo off\r\ncd /d "%~dp0"\r\nset STBRIDGE_SETUP_ALLOW=1.2.3.4\r\n:loop\r\n'
            b'if exist stoeckie_bridge.next.py (copy /y a b >nul)\r\n'
            b'"%~dp0venv\\Scripts\\python.exe" "%~dp0stoeckie_bridge.py"\r\n')
RUN_TAIL_OLD = b"set rc=%errorlevel%\r\nif %rc%==75 goto loop\r\nexit /b %rc%\r\n"


def test_run_cmd_tail_waits_for_approval_and_keeps_head(tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "HERE", tmp_path)
    monkeypatch.setattr(sb, "STAGED", tmp_path / "staged")
    (tmp_path / "run.cmd").write_bytes(RUN_HEAD + RUN_TAIL_OLD)
    tail_repo = (Path(__file__).parent.parent / "run-tail.cmd").read_bytes()

    async def fake_tree(owner, repo, ref):
        return {"bridge/stoeckie_bridge.py": b'VERSION = "2099-01-01a"\n', "bridge/run-tail.cmd": tail_repo}
    monkeypatch.setattr(sb, "admin_fetch_tree", fake_tree)
    r = asyncio.run(sb.admin_bridge_update({"ref": "abcdef1"}))
    assert r["needs_approval"] and r["run_cmd_change"] and r["package_changes"] == []
    html = sb.claude_setup_html({"claude": {}})
    assert "run.cmd" in html and "start again in 30 s" in html
    monkeypatch.setattr(sb, "_load_test", lambda path, want: (True, ""))
    restarted = []
    monkeypatch.setattr(sb, "_restart_into", lambda new, v, ref: restarted.append(v))
    asyncio.run(sb.apply_staged_update())
    now = (tmp_path / "run.cmd").read_bytes()
    assert now.startswith(RUN_HEAD) and now[len(RUN_HEAD):] == tail_repo.replace(b"\r", b"").replace(b"\n", b"\r\n")
    assert (tmp_path / "run.prev.cmd").read_bytes() == RUN_HEAD + RUN_TAIL_OLD
    assert restarted == ["2099-01-01a"] and sb.staged_update()["state"] == "done"
    # same tail again: no approval needed
    (tmp_path / "stoeckie_bridge.next.py").unlink(missing_ok=True)
    r = asyncio.run(sb.admin_bridge_update({"ref": "abcdef1"}))
    assert "needs_approval" not in r


def test_run_tail_rules():
    with pytest.raises(RuntimeError):
        sb.run_tail_check(b'"%~dp0venv\\Scripts\\python.exe" "%~dp0stoeckie_bridge.py"\r\ngoto loop\r\n')
    with pytest.raises(RuntimeError):
        sb.run_tail_check(b"exit /b 0\r\n")
    assert sb.run_tail_check(b"goto loop\n\n") == b"goto loop\r\n"
    assert sb.run_split(b"no python line") is None


def test_installer_tail_matches_repo_tail():
    here = Path(__file__).parent.parent
    ps1 = (here / "install-remote.ps1").read_text(encoding="utf-8")
    i = ps1.index('$run += "`"%~dp0venv\\Scripts\\python.exe`"')
    lines = []
    for ln in ps1[i:].splitlines()[1:]:
        ln = ln.strip()
        if not ln.startswith('$run += "'):
            break
        lines.append(ln[len('$run += "'):-1].replace("`\"", '"'))
    assert lines == (here / "run-tail.cmd").read_text().replace("\r", "").strip().split("\n")


def test_capability_put_creates_and_updates(monkeypatch):
    calls = []
    store = {}
    files = {
        "capabilities/robotMission.json": b'{"name": "Robot Mission", "attributes": {"lastRun": {"schema": {}}}, "commands": {}}',
        "capabilities/robotMission-pres.json": b'{"dashboard": {"states": []}, "detailView": []}',
        "capabilities/robotMission-en.json": b'{"tag": "en", "label": "Last run"}',
        "capabilities/robotMission-nl.json": b'{"tag": "nl", "label": "Laatste beurt"}',
        "capabilities/other.json": b"{}",
    }

    async def fake_tree(owner, repo, ref):
        return files

    async def fake_st(method, url, data=None, ctype=None, body=None):
        u = url.replace("https://api.smartthings.com", "")
        calls.append((method, u))
        if u == "/capabilities/namespaces":
            return [{"name": "silvervalley08660", "ownerType": "user"}, {"name": "other12345", "ownerType": "user"}]
        if method == "GET":
            if u in store:
                return store[u]
            raise RuntimeError(f"SmartThings GET {u}: HTTP 404 x")
        if method == "POST" and u.startswith("/capabilities?namespace="):
            store["/capabilities/silvervalley08660.robotMission/1"] = {**body, "id": "silvervalley08660.robotMission",
                                                                       "status": "proposed"}
            return {"id": "silvervalley08660.robotMission"}
        if method == "POST" and u.endswith("/presentation"):
            store[u] = body
        if method == "POST" and u.endswith("/i18n"):
            store[u + "/" + body["tag"]] = body
        return {}
    monkeypatch.setattr(sb, "admin_fetch_tree", fake_tree)
    monkeypatch.setattr(sb, "admin_st_raw", fake_st)
    with pytest.raises(RuntimeError, match="pass namespace"):  # two namespaces, neither has it yet
        asyncio.run(sb.admin_capability({"repo": "smartthings-irobot-roomba-local", "ref": "abcdef1", "name": "robotMission"}))
    r = asyncio.run(sb.admin_capability({"repo": "smartthings-irobot-roomba-local", "ref": "abcdef1", "name": "robotMission",
                                         "namespace": "silvervalley08660"}))
    assert r["capability"] == "silvervalley08660.robotMission"
    assert r["done"] == ["definition created", "presentation created", "en created", "nl created"]
    calls.clear()
    r = asyncio.run(sb.admin_capability({"repo": "smartthings-irobot-roomba-local", "ref": "abcdef1", "name": "robotMission"}))
    assert r["done"] == ["definition unchanged", "presentation updated", "en updated", "nl updated"]
    assert ("PUT", "/capabilities/silvervalley08660.robotMission/1/i18n/nl") in calls
    with pytest.raises(RuntimeError):
        asyncio.run(sb.admin_capability({"repo": "smartthings-irobot-roomba-local", "ref": "abcdef1", "name": "x.y"}))
    with pytest.raises(ValueError):
        asyncio.run(sb.admin_capability({"repo": "other-repo", "ref": "abcdef1", "name": "robotMission"}))


def test_st_get_only_allowed_paths(monkeypatch):
    seen = []

    async def fake(method, url, data=None, ctype=None, body=None):
        seen.append((method, url))
        return {"ok": True}
    monkeypatch.setattr(sb, "admin_st_raw", fake)
    ok = ["/devices/231b8968-c689-42f2-86f0-bf3c080857b3", "/devices/231b8968-c689-42f2-86f0-bf3c080857b3/presentation",
          "/presentation?presentationId=728c6ce2-7f98-33fd-9730-565f217d7eb3&manufacturerName=SmartThingsCommunity",
          "/capabilities/silvervalley08660.applianceProgram/1/presentation"]
    for p in ok:
        assert asyncio.run(sb.admin_st_get({"path": p})) == {"ok": True}
    assert all(m == "GET" for m, _ in seen)
    for p in ["/devices", "/devices/x/commands", "/installedapps", "/capabilities/a.b/1/../../x", "//evil"]:
        with pytest.raises(RuntimeError):
            asyncio.run(sb.admin_st_get({"path": p}))


def test_capability_put_new_capability_not_ready(monkeypatch):
    """A just made capability: GET 403, POST 422 already exists, presentation 403 for a while, en made by SmartThings."""
    files = {
        "capabilities/carBattery.json": b'{"name": "Car Battery", "attributes": {}, "commands": {}}',
        "capabilities/carBattery-pres.json": b'{"dashboard": {"states": []}, "detailView": []}',
        "capabilities/carBattery-en.json": b'{"tag": "en", "label": "Car battery"}',
        "capabilities/carBattery-nl.json": b'{"tag": "nl", "label": "Accu auto"}',
    }
    refuse = {"n": 2}
    calls = []

    async def fake_tree(owner, repo, ref):
        return files

    async def fake_st(method, url, data=None, ctype=None, body=None):
        u = url.replace("https://api.smartthings.com", "")
        calls.append((method, u))
        if u == "/capabilities/namespaces":
            return [{"name": "silvervalley08660", "ownerType": "user"}]
        if method == "GET":
            raise RuntimeError(f"SmartThings GET {u}: HTTP 403 x")
        if method == "POST" and u.startswith("/capabilities?namespace="):
            raise RuntimeError("SmartThings POST /capabilities: HTTP 422 Capability already exists. Please choose")
        if method == "POST" and u.endswith("/presentation"):
            if refuse["n"]:
                refuse["n"] -= 1
                raise RuntimeError(f"SmartThings POST {u}: HTTP 403 FORBIDDEN_ERROR")
            return {}
        if method == "POST" and u.endswith("/i18n") and body["tag"] == "en":
            raise RuntimeError("SmartThings POST i18n: HTTP 422 Localization already exists.")
        return {}
    monkeypatch.setattr(sb, "admin_fetch_tree", fake_tree)
    monkeypatch.setattr(sb, "admin_st_raw", fake_st)
    monkeypatch.setattr(sb, "CAP_RETRY_SECS", 0)

    async def go():
        r = await sb.admin_capability({"repo": "smartthings-stoeckie-bridge", "ref": "abcdef1", "name": "carBattery"})
        await sb.CAP_LATER["silvervalley08660.carBattery"]
        return r
    r = asyncio.run(go())
    assert r["done"][0].startswith("definition exists")
    assert "tries again" in r["done"][1]
    assert refuse["n"] == 0
    assert ("PUT", "/capabilities/silvervalley08660.carBattery/1/i18n/en") in calls
    assert ("POST", "/capabilities/silvervalley08660.carBattery/1/i18n") in calls


def test_device_rename(monkeypatch):
    devs = [{"deviceId": "d1", "label": "Plug Kitchen Fridge", "roomId": "r1"},
            {"deviceId": "d2", "label": "Light Hall", "roomId": "r1"}]
    cache = {"loc": {"locationId": "L"}, "rooms": [{"roomId": "r1", "name": "Kitchen"}, {"roomId": "r2", "name": "Hall"}],
             "devices": devs}
    calls = []

    async def load(force=False):
        return cache

    async def fake(method, url, data=None, ctype=None, body=None):
        calls.append((method, url, body))
        devs[0].update(body)
        return {}
    monkeypatch.setattr(sb.ST_CLOUD, "load", load)
    monkeypatch.setattr(sb, "admin_st_raw", fake)
    r = asyncio.run(sb.admin_device_rename({"device": "Plug Kitchen Fridge", "name": "  Light  Kitchen Fridge "}))
    assert r == {"id": "d1", "was": {"name": "Plug Kitchen Fridge", "room": "Kitchen"},
                 "now": {"name": "Light Kitchen Fridge", "room": "Kitchen"}}
    assert calls == [("PUT", "https://api.smartthings.com/devices/d1", {"label": "Light Kitchen Fridge"})]
    for bad in [{"device": "d1"}, {"device": "d1", "name": "x" * 81}, {"device": "d1", "name": "a\x01b"},
                {"device": "d1", "name": "light hall"}, {"device": "", "name": "x"}, {"device": "d1", "room": "Attic"}]:
        with pytest.raises(ValueError):
            asyncio.run(sb.admin_device_rename(bad))
    assert len(calls) == 1
    r = asyncio.run(sb.admin_device_rename({"device": "d1", "room": "hall"}))
    assert r["now"] == {"name": "Light Kitchen Fridge", "room": "Hall"} and calls[-1][2] == {"roomId": "r2"}
    asyncio.run(sb.admin_device_rename({"device": "d1", "room": "Hall", "name": "Light Kitchen Fridge"}))
    assert len(calls) == 2   # nothing to change, nothing sent
    assert "device_rename" in sb.ADMIN_NAMES


def test_new_devices(monkeypatch, tmp_path):
    a, b, c = ({"deviceId": x, "label": x.upper()} for x in "abc")
    assert sb.new_devices_diff(None, [a, b]) == (["a", "b"], [])
    assert sb.new_devices_diff(["a", "b"], [a, b]) == (["a", "b"], [])
    assert sb.new_devices_diff(["a", "b"], [a, c]) == (["a", "b", "c"], [c])   # a removed device stays known
    devs = [a, b]
    pushed = []

    async def load(force=False):
        return {"devices": devs, "rooms": []}

    class Echo:
        async def push_to_phone(self, title, message):
            pushed.append((title, message))
            return True
    monkeypatch.setattr(sb.ST_CLOUD, "load", load)
    monkeypatch.setattr(sb, "NEW_DEVICES_FILE", tmp_path / "known-devices.json")
    monkeypatch.setattr(sb, "ECHO_NOW", Echo())
    assert asyncio.run(sb.new_devices_once()) == [] and pushed == []      # first run: only remember
    assert asyncio.run(sb.new_devices_once()) == []
    devs.append(c)
    assert asyncio.run(sb.new_devices_once()) == [c]
    assert pushed == [("SmartThings: new device", "New in SmartThings: C. Ask Claude to name it and put it in a room.")]
    assert asyncio.run(sb.new_devices_once()) == [] and len(pushed) == 1


def test_device_delete_and_driver_remove(monkeypatch):
    devs = [{"deviceId": "d1", "label": "Sonos", "type": "LAN", "roomId": "r1", "lan": {"driverId": "son", "hubId": "h1"}},
            {"deviceId": "d2", "label": "Sonos Living", "type": "LAN", "roomId": "r1", "lan": {"driverId": "son", "hubId": "h2"}},
            {"deviceId": "h1", "label": "Hub Office", "type": "HUB"}]
    cache = {"loc": {"locationId": "L"}, "rooms": [{"roomId": "r1", "name": "Outside"}], "devices": devs, "t": 1}
    calls = []

    async def load(force=False):
        return cache

    async def hubs(force=False):
        return [{"name": "Hub Office", "id": "h1"}, {"name": "Hub Home", "id": "h2"}]

    async def fake(method, url, data=None, ctype=None, body=None):
        calls.append((method, url))
        if method == "GET":
            return [{"driverId": "son", "name": "Sonos"}, {"driverId": "x", "name": "Wemo"}]
        if method == "DELETE" and "/devices/" in url:
            devs[:] = [d for d in devs if not url.endswith("/" + d["deviceId"])]
        return {}
    monkeypatch.setattr(sb.ST_CLOUD, "load", load)
    monkeypatch.setattr(sb, "admin_hubs", hubs)
    monkeypatch.setattr(sb, "admin_st_raw", fake)
    for bad in ({"id": "d1", "name": "Sonos Living"}, {"id": "Sonos", "name": "Sonos"}, {"id": "h1", "name": "Hub Office"}):
        with pytest.raises(ValueError):
            asyncio.run(sb.admin_device_delete(bad))
    with pytest.raises(ValueError, match="still used on Hub Office by: Sonos"):
        asyncio.run(sb.admin_driver_remove({"hub": "hub office", "driver": "sonos"}))
    assert not [c for c in calls if c[0] == "DELETE"]
    r = asyncio.run(sb.admin_device_delete({"id": "d1", "name": "Sonos"}))
    assert r["deleted"] == {"id": "d1", "name": "Sonos", "type": "LAN", "room": "Outside"}
    r = asyncio.run(sb.admin_driver_remove({"hub": "Hub Office", "driver": "Sonos"}))
    assert r["removed"] == {"driver": "Sonos", "driverId": "son", "hub": "Hub Office"}
    assert calls[-1] == ("DELETE", "https://api.smartthings.com/hubdevices/h1/drivers/son")
    with pytest.raises(ValueError):
        asyncio.run(sb.admin_driver_remove({"hub": "Hub TV", "driver": "Sonos"}))
    assert {"device_delete", "driver_remove"} <= sb.ADMIN_NAMES


def test_st_export_listed():
    assert "st_export" in sb.ADMIN_NAMES
