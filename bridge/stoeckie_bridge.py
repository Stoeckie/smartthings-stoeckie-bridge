"""Stoeckie Bridge: brings cloud appliances onto the LAN for a SmartThings Edge driver.

Sources
  * AEG / Electrolux appliances (dryer, washer-dryer) via the official Electrolux Group Developer API
    (developer.electrolux.one): state at start, live updates over SSE, poll as fallback.
  * Fujitsu air conditioners with an FGLair wifi adapter, via the Ayla cloud that the FGLair app uses
    (library ayla-iot-unofficial, the same one Home Assistant uses). Polled every 60 s.
  * Škoda cars via the official MyŠkoda public API (API key from the MyŠkoda app): battery, range, charging,
    plug, doors, climate; start/stop charging and climate. Polled every 10 minutes (the API allows 20 calls/hour).
  * iRobot account (optional): favorite names and rooms for the "iRobot Roomba (local)" Edge driver
    (library roombapy-prime). Only read, twice a day; the robot itself is controlled locally by the hub.
  * Rain radar (optional): rain now and the next 2 hours for an address with a radius, every 5 minutes. Buienradar in
    the Netherlands and Belgium (5 minute steps), Open-Meteo elsewhere (15 minute steps). Addresses: PDOK (NL
    postcode) or OpenStreetMap Nominatim (anywhere). The same device also shows the outdoor dew point now and the
    highest dew point in the next 48 hours (Open-Meteo hourly forecast, refreshed every hour), for routines that
    have to look ahead (e.g. keep a crawl space dryer on when humid air is coming).
  * Home Connect (optional, local): Bosch / Siemens / Neff dishwashers, ovens and more over their own local
    websocket (library homeconnect-websocket, Python 3.13+). Keys and descriptions come once from the Home Connect
    cloud with the Home Connect Profile Downloader; put its zips in the homeconnect folder next to config.json.
  * VELUX ACTIVE (optional): departure mode lock/unlock via the VELUX/Netatmo cloud. Unlock is signed with a key
    the gateway hands out locally once (button press). The windows stay local (HomeKit driver on the hub).
  * Tuya / Smart Life (optional, local): thermostats and heaters over the LAN (library tinytuya). The Tuya IoT
    Platform is only asked once for the device list, local keys and data point mapping; then everything is local.

  * UniFi (optional, local): a switch per chosen firewall policy of a UniFi console (official Network API, API
    key), e.g. internet open for a while for devices that are normally blocked; back by itself after X minutes.

Credentials live only in config.json next to this script (never in the code).

LAN API (default port 8787, LAN only; after pairing only requests signed with the hub token are accepted)
  GET  /stbridge/info                    -> {"service": "stoeckie-bridge", "id": ..., "version": ...}
  GET  /stbridge/devices                 -> {"devices": [ {id, type, name, online, state{...}} ]}
  POST /stbridge/devices/<id>/command    body {"cmd": "...", "value": ...}
      dryer:   run | pause | resume | stop | refresh
      aircon:  on | off | mode (auto cool dry fan heat) | setpoint (C) | fan (quiet low medium high auto)
               | swing (off vertical horizontal both) | vdir n | hdir n | refresh | settings {poll_seconds}
      car:     on | off (charging) | climate_on | climate_off | limit (percent) | refresh
      velux_lock: lock | unlock | refresh | settings {poll_seconds}
      choice (a pick list, e.g. the heat plan): mode <option> | refresh
      net_switch (UniFi firewall policy): on | off | refresh (on = policy in its other state, back after X min)
      protect_alarms (UniFi Protect alarms, from their webhook): refresh (state: at = ms of the last alarm, kind = button, last = text)
      proxmox_alerts (Proxmox VE notifications, from its webhook): refresh (state: at, kind = error/warning/info, last = text)
      rain:    refresh (VELUX gateway rain sensor)
      dishwasher / oven (Home Connect): on | off | stop | pause | resume (oven) | refresh
      tuya_thermostat / tuya_heater (Tuya, local): on | off | setpoint (C) | mode (off heat auto eco away ...)
               | child_lock true/false | eco true/false | refresh
      rainradar: refresh | settings {postcode, housenumber, address, location, radius_m, threshold, provider,
               humid_hours} (state: raining, rainRate mm/h, minutesUntilRain, minutesOfRain, intensity, summary,
               dewPointNow, dewPointMax and dewPointMaxAt over the next humid_hours hours, humidSummary; windSpeed, windGust (km/h) and windDirection now)
  POST /stbridge/buienradar               body {"enabled": true} (from the bridge device)
  POST /proxmox/notify (Bearer <secret>)   webhook of a Proxmox VE notification target -> proxmox_alerts
  POST /protect/alarm (Bearer <secret>) or /protect/alarm/<secret>[/<name>]   webhook of a UniFi Protect alarm -> protect_alarms
  GET  /stbridge/irobot/<blid>[?refresh=1] -> {"name", "favorites": [{name, id, command, params}], "updated"}
  POST /stbridge/srp                      body {"nonce", "box"} (signed and encrypted, paired hubs only)
      One SRP step of a HomeKit pairing for an Edge driver on the hub (e.g. Somfy (HomeKit local)): the hub
      needs minutes for it, some accessories give up sooner. The bridge only computes; it never talks to the
      accessory and keeps nothing.

Usage
  python stoeckie_bridge.py           run the bridge
  python stoeckie_bridge.py --check   test the AEG and FGLair logins and list appliances
  python stoeckie_bridge.py --demo    fake devices, to test the Edge driver
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import datetime as dt
import gzip
import hashlib
import hmac
import html
import ipaddress
import json
import os
import random
import re
import secrets
import logging
import logging.handlers
import socket
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.abc import AbstractResolver

VERSION = "2026-12-27a"
HERE = Path(__file__).resolve().parent
# Data folder: next to the script on Windows, /data in the Docker image (STBRIDGE_DATA)
DATA = Path(os.environ.get("STBRIDGE_DATA") or HERE)
DATA.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = DATA / "config.json"
LOG_FILE = DATA / "bridge.log"
LOG_DAYS = 7  # days of bridge.log kept
# Extra networks allowed to open the setup page, e.g. "192.168.2.0/24" (Docker without host networking)
SETUP_ALLOW = [ipaddress.ip_network(n.strip(), strict=False)
               for n in os.environ.get("STBRIDGE_SETUP_ALLOW", "").split(",") if n.strip()]


def in_container() -> bool:
    return (os.environ.get("STBRIDGE_IN_DOCKER") == "1" or os.path.exists("/.dockerenv")
            or os.path.exists("/run/.containerenv"))


def container_gateway(route_file: str = "/proc/net/route", sys_net: str = "/sys/class/net"):
    """In Docker with a bridge network (port mapping, Docker Desktop), a browser on the Docker host reaches the
    container from the network's gateway, not from 127.0.0.1. Return that gateway so the host can open the setup
    page. Only when the default route goes over a virtual (veth) interface: with host networking the default
    gateway is the real LAN router, which must not be allowed. LAN clients keep their own source address and still
    need STBRIDGE_SETUP_ALLOW."""
    try:
        with open(route_file, encoding="ascii") as fh:
            next(fh)
            for line in fh:
                f = line.split()
                if len(f) < 3 or f[1] != "00000000":
                    continue
                iface, gw_hex = f[0], f[2]
                ifindex = Path(sys_net, iface, "ifindex").read_text().strip()
                iflink = Path(sys_net, iface, "iflink").read_text().strip()
                if ifindex == iflink:  # a real interface: host networking
                    return None
                gw = ipaddress.ip_address(int(gw_hex, 16).to_bytes(4, "little"))
                return gw if gw.is_private else None
    except (OSError, ValueError, StopIteration):
        return None
    return None


SETUP_GATEWAY = (container_gateway() if in_container() and os.environ.get("STBRIDGE_SETUP_ALLOW_GATEWAY", "1") != "0"
                 else None)
# The gateway is not always the Docker host alone: on Docker Desktop (Windows, macOS) and with rootless Docker or
# Podman every connection from the LAN to a published port arrives from that same address. So a browser that
# comes from the gateway must first enter the setup key (written to the log and to data/setup-key.txt).
SETUP_KEY_FILE = DATA / "setup-key.txt"


def setup_key() -> str:
    try:
        k = SETUP_KEY_FILE.read_text(encoding="ascii").strip()
        if len(k) >= 24:
            return k
    except OSError:
        pass
    k = secrets.token_urlsafe(18)
    SETUP_KEY_FILE.write_text(k + "\n", encoding="ascii")
    try:
        os.chmod(SETUP_KEY_FILE, 0o600)
    except OSError:
        pass
    return k


def setup_cookie_value() -> str:
    return hmac.new(setup_key().encode(), b"stbridge-setup", hashlib.sha256).hexdigest()


# STBRIDGE_SETUP_LAN_KEY=1: any device on the own network (private address, e.g. a phone whose address changes)
# may open the setup page after entering the setup key once (remembered in a cookie). The key is shown on the
# setup page of an allowed computer, in the log and in data/setup-key.txt.
SETUP_LAN_KEY = os.environ.get("STBRIDGE_SETUP_LAN_KEY", "") == "1"


def setup_source_allowed(ip) -> bool:
    return (ip.is_loopback or ip == SETUP_GATEWAY or any(ip in net for net in SETUP_ALLOW)
            or (SETUP_LAN_KEY and ip.is_private and not ip.is_link_local))


def setup_needs_key(ip) -> bool:
    """The Docker gateway and, with STBRIDGE_SETUP_LAN_KEY, other devices on the own network need the key:
    localhost is this computer, STBRIDGE_SETUP_ALLOW is your own choice."""
    if any(ip in net for net in SETUP_ALLOW):
        return False
    if SETUP_GATEWAY is not None and ip == SETUP_GATEWAY:
        return True
    return SETUP_LAN_KEY and ip.is_private and not ip.is_loopback

log = logging.getLogger("bridge")

# ---------------------------------------------------------------- registry

class Registry:
    """All devices the bridge exposes, keyed by a stable id."""

    def __init__(self) -> None:
        self.devices: dict[str, dict[str, Any]] = {}
        self.handlers: dict[str, Any] = {}  # id -> async fn(cmd, value)
        self.diag: dict[str, dict[str, Any]] = {}       # id -> what the Edge driver reports (build, profile, unit)
        self.commands: dict[str, list[str]] = {}        # id -> last commands from SmartThings (for the setup page)
        self.info: dict[str, str] = {}                  # id -> extra line for the setup page (e.g. louver properties)

    def note_command(self, dev_id: str, cmd: str, value: Any) -> None:
        lst = self.commands.setdefault(dev_id, [])
        lst.append(time.strftime("%H:%M:%S") + " " + cmd + ("" if value is None else " " + str(value)[:40]))
        del lst[:-5]

    def upsert(self, dev_id: str, dev_type: str, name: str, state: dict[str, Any],
               online: bool = True, handler=None) -> None:
        d = self.devices.setdefault(dev_id, {"id": dev_id, "type": dev_type, "name": name})
        d["type"], d["name"], d["online"] = dev_type, name, online
        d.setdefault("state", {}).update(state)
        d["updated"] = int(time.time())
        if handler:
            self.handlers[dev_id] = handler

    def set_online(self, prefix: str, online: bool) -> None:
        for d in self.devices.values():
            if d["id"].startswith(prefix):
                d["online"] = online


REG = Registry()


def load_config() -> dict[str, Any]:
    if not CONFIG_FILE.exists():
        return {}
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


def save_config(cfg: dict[str, Any]) -> None:
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_FILE)


# ---------------------------------------------------------------- Electrolux / AEG

DRYER_TYPES = {"TD", "WD"}  # tumble dryer, washer-dryer


def aeg_configured(e: dict[str, Any]) -> bool:
    keys = ("api_key", "access_token", "refresh_token")
    return all(e.get(k) and not str(e.get(k)).startswith("PLAK_HIER") for k in keys)


def _iso_in(seconds: float | None) -> str | None:
    if seconds is None or seconds < 0:
        return None
    # whole minutes: the end time then stays the same between polls
    t = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=int(seconds) + 30)).replace(second=0, microsecond=0)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def dryer_state(reported: dict[str, Any], connection: str | None) -> dict[str, Any]:
    """Flatten an Electrolux TD/WD reported state into what the Edge driver needs."""
    app_state = str(reported.get("applianceState") or "OFF").upper()
    phase = str(reported.get("cyclePhase") or "").upper()
    sel = reported.get("userSelections") or {}
    tte = reported.get("timeToEnd")
    try:
        tte = float(tte) if tte is not None else None
    except (TypeError, ValueError):
        tte = None
    running = app_state in ("RUNNING", "DELAYED_START")
    return {
        "applianceState": app_state,       # OFF IDLE RUNNING PAUSED READY_TO_START DELAYED_START END_OF_CYCLE
        "cyclePhase": phase,
        "program": sel.get("programUID"),
        "timeToEnd": tte,                  # seconds
        "completionTime": _iso_in(tte) if running else None,
        "doorState": reported.get("doorState"),
        "remoteControl": reported.get("remoteControl"),
        "alerts": reported.get("alerts") or [],
        "connection": connection,
    }


class Electrolux:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.client = None
        self.appliances: dict[str, dict[str, Any]] = {}  # id -> {type, name, reported, connection}

    def _on_tokens(self, access: str, refresh: str, api_key: str) -> None:
        e = self.cfg.setdefault("electrolux", {})
        if e.get("refresh_token") != refresh or e.get("access_token") != access:
            e["access_token"], e["refresh_token"], e["api_key"] = access, refresh, api_key
            # merge into config.json as it is now: self.cfg is a copy from the start, saving it would undo
            # everything saved since (hub pairing, VELUX key, rain radar settings, TV tokens)
            cur = load_config()
            ce = cur.setdefault("electrolux", {})
            ce["access_token"], ce["refresh_token"], ce["api_key"] = access, refresh, api_key
            save_config(cur)
            log.info("[aeg] tokens refreshed and saved")

    def _publish(self, app_id: str) -> None:
        a = self.appliances[app_id]
        online = str(a.get("connection") or "").lower() != "disconnected"
        REG.upsert("aeg-" + app_id, "dryer", a["name"],
                   dryer_state(a["reported"], a.get("connection")), online, self._command(app_id))

    def _command(self, app_id: str):
        async def handler(cmd: str, value: Any) -> None:
            if cmd == "refresh":
                await self._load_state(app_id)
                return
            mapping = {"run": "START", "pause": "PAUSE", "resume": "RESUME", "stop": "STOPRESET"}
            if cmd not in mapping:
                raise ValueError(f"unsupported command {cmd}")
            await self.client.send_command(app_id, {"executeCommand": mapping[cmd]})
        return handler

    async def _load_state(self, app_id: str) -> None:
        st = await self.client.get_appliance_state(app_id)
        a = self.appliances[app_id]
        a["reported"] = (st.properties or {}).get("reported", {}) or {}
        a["connection"] = st.connectionState
        self._publish(app_id)

    def _on_event(self, event: dict[str, Any]) -> None:
        app_id = event.get("applianceId")
        if app_id not in self.appliances:
            return
        prop, value = event.get("property"), event.get("value")
        if prop is None:
            return
        a = self.appliances[app_id]
        if prop in ("connectionState", "connectivityState"):
            a["connection"] = value
        if prop != "connectionState":
            target = a["reported"]
            path = prop.split("/")
            for key in path[:-1]:
                target = target.setdefault(key, {})
            target[path[-1]] = value
        log.info("[aeg] %s %s = %s", a["name"], prop, value)
        self._publish(app_id)

    async def run(self) -> None:
        e = self.cfg.get("electrolux") or {}
        if not aeg_configured(e):
            log.info("[aeg] not configured: open http://localhost:%s/setup on this pc", self.cfg.get("port", 8787))
            return
        from electrolux_group_developer_sdk.auth.token_manager import TokenManager
        from electrolux_group_developer_sdk.client.appliance_client import ApplianceClient

        tm = TokenManager(e["access_token"], e["refresh_token"], e["api_key"], on_token_update=self._on_tokens)
        self.client = ApplianceClient(tm, external_user_agent=f"StoeckieBridge/{VERSION}")
        while True:
            try:
                apps = await self.client.get_appliances()
                break
            except Exception as ex:  # noqa: BLE001
                log.error("[aeg] cannot list appliances: %s (retry in 60 s)", ex)
                await asyncio.sleep(60)
        for app in apps:
            t = str(app.applianceType).upper()
            log.info("[aeg] appliance %s '%s' type %s", app.applianceId, app.applianceName, t)
            if t not in DRYER_TYPES:
                continue
            self.appliances[app.applianceId] = {"type": t, "name": app.applianceName or "Droger",
                                                "reported": {}, "connection": None}
            self.client.add_listener(app.applianceId, self._on_event)
            try:
                await self._load_state(app.applianceId)
            except Exception as ex:  # noqa: BLE001
                log.error("[aeg] state of %s failed: %s", app.applianceId, ex)
        if not self.appliances:
            log.warning("[aeg] no dryer found on this account")
            return

        async def resync() -> None:
            for app_id in self.appliances:
                try:
                    await self._load_state(app_id)
                except Exception as ex:  # noqa: BLE001
                    log.warning("[aeg] resync %s failed: %s", app_id, ex)

        async def poll() -> None:  # fallback when the stream is quiet or broken
            while True:
                await asyncio.sleep(int(e.get("poll_seconds", 300)))
                await resync()

        poller = asyncio.create_task(poll())
        try:
            await self.client.start_event_stream(do_on_livestream_opening_list=[resync])
        finally:
            poller.cancel()  # else every restart of this source adds another polling loop


# ---------------------------------------------------------------- Fujitsu FGLair (Ayla cloud)

def fglair_configured(f: dict[str, Any]) -> bool:
    return bool(f.get("username") and f.get("password") and not str(f.get("password")).startswith("PLAK_HIER"))


def _name(e) -> str:
    return getattr(e, "name", str(e)).lower()


SWING_NAMES = {"OFF": "off", "SWING_VERTICAL": "vertical", "SWING_HORIZONTAL": "horizontal", "SWING_BOTH": "both"}


def aircon_state(dev) -> dict[str, Any]:
    """Flatten a FujitsuHVAC object into what the Edge driver needs."""
    def safe(fn, default=None):
        try:
            return fn()
        except Exception:  # noqa: BLE001  (missing property on this model)
            return default
    mode = safe(lambda: _name(dev.op_mode), "off")
    lo, hi = safe(lambda: dev.temperature_range, (16.0, 30.0)) if mode not in ("off", "on") else (16.0, 30.0)
    has_min = min_heat_writable(dev)
    min_on = has_min and bool(safe(lambda: dev.get_property_value(MIN_HEAT_PROP), 0))
    modes = [m for m in (_name(x) for x in safe(lambda: dev.supported_op_modes, [])) if m not in ("off", "on")]
    if has_min:
        modes.append("minheat")  # the FGLair app shows Minimum Heat as an operation mode
    if min_on:
        mode = "minheat"
    vnum = vdir_count(dev)
    vdir = safe(lambda: int(dev.get_property_value(VDIR_PROP)), None) if vnum else None
    hnum = hdir_count(dev)
    hdir = safe(lambda: int(dev.get_property_value(HDIR_PROP)), None) if hnum else None
    return {
        "power": "off" if mode == "off" else "on",
        "mode": mode,                                   # off on auto cool dry fan heat minheat
        "setpoint": safe(lambda: dev.set_temp),
        "temperature": safe(lambda: dev.sensed_temp),   # None on models without a room sensor
        "outdoorTemperature": safe(lambda: dev.outdoor_temperature),
        "fan": safe(lambda: _name(dev.fan_speed)),
        "swing": safe(lambda: SWING_NAMES.get(dev.swing_mode.name, "off"), "off"),
        "supportedModes": modes,
        "supportedFans": [_name(x) for x in safe(lambda: dev.supported_fan_speeds, [])],
        "supportedSwings": [SWING_NAMES.get(x.name, "off") for x in safe(lambda: dev.supported_swing_modes, [])],
        "setpointRange": [lo, hi],
        "model": getattr(dev, "oem_model_number", None),
        # Minimum Heat (frost protection, about 10 C): a separate min_heat property in the cloud, shown as
        # mode "minheat" above. None when the unit has no such property.
        "minHeat": min_on if has_min else None,
        # louver position 1..vDirCount when swing is off (None: unit has no positions)
        "vDir": vdir if vdir and 1 <= vdir <= vnum else None,
        "vDirCount": vnum or None,
        # same for the horizontal louvers (left/right)
        "hDir": hdir if hdir and 1 <= hdir <= hnum else None,
        "hDirCount": hnum or None,
    }


# Property name used by the FGLair cloud for Minimum Heat. Not in ayla-iot-unofficial (it only has the
# capability bit OP_MIN_HEAT); the bridge logs every unit's property names once so this can be checked.
MIN_HEAT_PROP = "min_heat"
# Vertical airflow direction (louver position when swing is off): position 1..count, written as raw properties
# because the library has no setter for it.
VDIR_PROP, VNUM_PROP, VSWING_PROP = "af_vertical_direction", "af_vertical_num_dir", "af_vertical_swing"
# Horizontal airflow direction (left/right louvers), same scheme; units without horizontal louvers report 0
HDIR_PROP, HNUM_PROP, HSWING_PROP = "af_horizontal_direction", "af_horizontal_num_dir", "af_horizontal_swing"
VDIR_MAX = 8


def min_heat_writable(dev) -> bool:
    """True when the unit has a Minimum Heat property that can be switched (some units only report it)."""
    try:
        prop = dev.properties_full.get(MIN_HEAT_PROP)
    except Exception:  # noqa: BLE001
        return False
    return bool(prop) and not prop.get("read_only")


def vdir_count(dev, dir_prop: str = VDIR_PROP, num_prop: str = VNUM_PROP) -> int:
    """Number of louver positions the unit reports, 0 if it has none (vertical; horizontal with the H props)."""
    try:
        props = dev.properties_full
        if dir_prop not in props or num_prop not in props:
            return 0
        return max(0, min(VDIR_MAX, int(dev.get_property_value(num_prop) or 0)))
    except Exception:  # noqa: BLE001
        return 0


def hdir_count(dev) -> int:
    return vdir_count(dev, HDIR_PROP, HNUM_PROP)


def louver_info(dev) -> str:
    """Setup page: louver positions the bridge found, and the airflow property names the unit has."""
    try:
        names = sorted(str(k) for k in dev.properties_full.keys() if str(k).startswith("af_"))
    except Exception:  # noqa: BLE001
        names = []
    return (f"vertical positions {vdir_count(dev) or 'none'}, horizontal positions {hdir_count(dev) or 'none'}; "
            f"airflow properties: {', '.join(names) or 'none'}")


def describe_unit(dev) -> str:
    """One log line per unit: property names and the min heat capability bit (no values)."""
    try:
        names = sorted(str(k) for k in dev.properties_full.keys())
    except Exception:  # noqa: BLE001
        names = []
    try:
        from ayla_iot_unofficial.fujitsu_consts import Capability
        cap = "yes" if dev.has_capability(Capability.OP_MIN_HEAT) else "no"
    except Exception:  # noqa: BLE001
        cap = "?"
    try:
        mh = dev.properties_full.get(MIN_HEAT_PROP)
        mh_txt = "none" if not mh else ("read only" if mh.get("read_only") else "writable")
    except Exception:  # noqa: BLE001
        mh_txt = "?"
    return f"min heat capability {cap}, min_heat property {mh_txt}, properties: {', '.join(names)}"


class FGLair:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.f = cfg.get("fglair") or {}
        self.api = None
        self.devices: dict[str, Any] = {}  # dsn -> FujitsuHVAC
        self.skipped: set[str] = set()
        self.lock = asyncio.Lock()
        self.last_sense: dict[str, float] = {}  # dsn -> time of the last "refresh" write to the adapter
        self.described: set[str] = set()         # units whose property names are logged already

    # The library writes "refresh" = 1 to the adapter on every update so it reads the room temperature again
    # from the indoor unit. Every minute that keeps the adapter busy (the FGLair app then shows "information
    # acquisition not completed"), so the bridge only does that every REFRESH_EVERY seconds and otherwise just
    # reads the cloud values.
    REFRESH_EVERY = 900

    def _new_api(self, session):
        from ayla_iot_unofficial import new_ayla_api
        from ayla_iot_unofficial.fujitsu_consts import FGLAIR_APP_CREDENTIALS
        region = str(self.f.get("region") or "eu").lower()
        app_id, app_secret = FGLAIR_APP_CREDENTIALS.get(region, FGLAIR_APP_CREDENTIALS["default"])
        return new_ayla_api(self.f["username"], self.f["password"], app_id, app_secret,
                            websession=session, europe=(region == "eu"))

    async def _auth(self) -> None:
        from ayla_iot_unofficial.exc import AylaAuthExpiringError
        try:
            self.api.check_auth()
            return
        except AylaAuthExpiringError:
            try:
                await self.api.async_refresh_auth()
                return
            except Exception as ex:  # noqa: BLE001
                log.info("[fglair] token refresh failed (%s), signing in again", ex)
        except Exception:  # noqa: BLE001  (not signed in or expired)
            pass
        await self.api.async_sign_in()

    def _publish(self, dsn: str) -> None:
        dev = self.devices[dsn]
        try:
            name = dev.device_name or dev.name
        except Exception:  # noqa: BLE001
            name = getattr(dev, "name", None) or "Air conditioner"
        REG.upsert("fglair-" + dsn, "aircon", name, aircon_state(dev), dev.is_online(), self._command(dsn))

    async def _refresh(self, dsn: str) -> None:
        dev = self.devices[dsn]
        if dev.is_online():
            from ayla_iot_unofficial.fujitsu_hvac import FujitsuHVAC
            await super(FujitsuHVAC, dev).async_update()  # read only, no write to the adapter
            if dsn not in self.described:
                self.described.add(dsn)
                log.info("[fglair] unit %s: %s", dsn, describe_unit(dev))
            REG.info["fglair-" + dsn] = louver_info(dev)
            if time.time() - self.last_sense.get(dsn, 0) >= self.REFRESH_EVERY:
                self.last_sense[dsn] = time.time()
                await dev.refresh_sensed_temp()
        self._publish(dsn)

    async def _sync(self) -> None:
        """List devices (online state), then read every unit."""
        from ayla_iot_unofficial.fujitsu_hvac import FujitsuHVAC
        async with self.lock:
            await self._auth()
            listed = await self.api.async_get_devices()
            for d in listed:
                dsn = d.serial_number
                if not isinstance(d, FujitsuHVAC):
                    if dsn not in self.skipped:
                        self.skipped.add(dsn)
                        log.warning("[fglair] device %s '%s' model %s not supported by ayla-iot-unofficial",
                                    dsn, d.name, getattr(d, "oem_model_number", "?"))
                    continue
                if dsn in self.devices:
                    self.devices[dsn]._connection_status = d._connection_status
                else:
                    log.info("[fglair] unit %s '%s' model %s", dsn, d.name, d.oem_model_number)
                    self.devices[dsn] = d
                try:
                    await self._refresh(dsn)
                except Exception as ex:  # noqa: BLE001
                    log.warning("[fglair] update %s failed: %s", dsn, ex)
                    REG.set_online("fglair-" + dsn, False)

    @staticmethod
    async def _min_heat(dev, on: bool, strict: bool = False) -> None:
        """Switch Minimum Heat; when switching it off, only write if it is on (other units: no-op)."""
        if not min_heat_writable(dev):
            if on or strict:
                raise ValueError("this unit has no Minimum Heat that can be switched from the cloud")
            return
        if not on and not dev.get_property_value(MIN_HEAT_PROP):
            return
        await dev.async_set_property_value(MIN_HEAT_PROP, 1 if on else 0)

    def _command(self, dsn: str):
        async def handler(cmd: str, value: Any) -> None:
            from ayla_iot_unofficial.fujitsu_consts import FanSpeed, OpMode
            if cmd == "settings":  # from the SmartThings device settings (all air conditioners share it)
                sec = poll_seconds((value or {}).get("poll_seconds"), int(self.f.get("poll_seconds", 60)))
                self.f["poll_seconds"] = sec
                save_poll_seconds("fglair", sec)
                log.info("[fglair] settings from SmartThings: every %s s", sec)
                return
            dev = self.devices[dsn]
            async with self.lock:
                await self._auth()
                if cmd == "refresh":
                    pass
                elif cmd == "on":
                    await dev.async_set_op_mode(OpMode.ON)
                elif cmd == "off":
                    await self._min_heat(dev, False)
                    await dev.async_set_op_mode(OpMode.OFF)
                elif cmd == "mode" and str(value).lower() == "minheat":
                    await self._min_heat(dev, True)
                elif cmd == "mode":
                    await self._min_heat(dev, False)  # another mode ends Minimum Heat
                    await dev.async_set_op_mode(OpMode[str(value).upper()])
                elif cmd == "setpoint":
                    await dev.async_set_set_temp(float(value))
                elif cmd == "fan":
                    await dev.async_set_fan_speed(FanSpeed[str(value).upper()])
                elif cmd == "vdir":
                    n, count = int(value), vdir_count(dev)
                    if not 1 <= n <= count:
                        raise ValueError(f"airflow direction must be 1..{count}")
                    if dev.get_property_value(VSWING_PROP):  # a fixed position ends vertical swing
                        await dev.async_set_property_value(VSWING_PROP, 0)
                    await dev.async_set_property_value(VDIR_PROP, n)
                elif cmd == "hdir":
                    n, count = int(value), hdir_count(dev)
                    if not 1 <= n <= count:
                        raise ValueError(f"horizontal airflow direction must be 1..{count}")
                    if dev.get_property_value(HSWING_PROP):  # a fixed position ends horizontal swing
                        await dev.async_set_property_value(HSWING_PROP, 0)
                    await dev.async_set_property_value(HDIR_PROP, n)
                elif cmd == "minheat":  # older drivers (2026-11-06b) used a separate switch
                    await self._min_heat(dev, str(value).lower() in ("on", "1", "true"), strict=True)
                elif cmd == "swing":
                    # set each axis the unit has (the library also touches axes the unit lacks)
                    from ayla_iot_unofficial.fujitsu_consts import Capability
                    want = str(value).lower()
                    if want not in ("off", "vertical", "horizontal", "both"):
                        raise ValueError(f"unsupported swing {value}")
                    if dev.has_capability(Capability.SWING_VERTICAL):
                        await dev.async_set_vertical_swing(want in ("vertical", "both"))
                    if dev.has_capability(Capability.SWING_HORIZONTAL):
                        await dev.async_set_horizontal_swing(want in ("horizontal", "both"))
                else:
                    raise ValueError(f"unsupported command {cmd}")
                log.info("[fglair] %s %s %s", dsn, cmd, "" if value is None else value)
                if cmd != "refresh":
                    await asyncio.sleep(2)  # the cloud needs a moment before the unit reports back
                await self._refresh(dsn)
        return handler

    async def run(self) -> None:
        if not fglair_configured(self.f):
            log.info("[fglair] not configured")
            return
        import aiohttp
        async with aiohttp.ClientSession() as session:
            self.api = self._new_api(session)
            while True:
                try:
                    await self.api.async_sign_in()
                    break
                except Exception as ex:  # noqa: BLE001
                    log.error("[fglair] login failed: %s (retry in 5 min)", ex)
                    await asyncio.sleep(300)
            log.info("[fglair] logged in")
            while True:
                try:
                    await self._sync()
                except Exception as ex:  # noqa: BLE001
                    log.warning("[fglair] poll failed: %s", ex)
                    REG.set_online("fglair-", False)
                await asyncio.sleep(int(self.f.get("poll_seconds", 60)))


def poll_seconds(value: Any, default: int = 60) -> int:
    """Update interval from SmartThings or the setup page: 30..600 seconds."""
    try:
        return max(30, min(600, int(float(str(value).replace(",", ".")))))
    except (TypeError, ValueError):
        return default


def save_poll_seconds(section: str, seconds: int) -> None:
    cfg = load_config()
    if cfg.setdefault(section, {}).get("poll_seconds") != seconds:
        cfg[section]["poll_seconds"] = seconds
        save_config(cfg)


# ---------------------------------------------------------------- Škoda (official MyŠkoda public API)

SKODA_API = "https://public.api.connect.skoda-auto.cz/api/v1"
SKODA_PARTS = "info,status,fuelStatus,odometer,airConditioning,charging"


def skoda_configured(k: dict[str, Any]) -> bool:
    return bool(k.get("api_key") and k.get("vin") and not str(k.get("api_key")).startswith("PLAK_HIER"))


def _g(d: Any, *path: str) -> Any:
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def car_state(v: dict[str, Any]) -> dict[str, Any]:
    """Flatten a MyŠkoda vehicle into what the Edge driver needs. Missing parts stay None."""
    st = _g(v, "charging", "status") or {}
    bat = st.get("battery") or {}
    fuel = v.get("fuelStatus") or {}
    elec = None
    for eng in (fuel.get("primaryEngineRange"), fuel.get("secondaryEngineRange")):
        if isinstance(eng, dict) and str(eng.get("engineType", "")).lower() == "electric":
            elec = eng
    soc = bat.get("stateOfChargeInPercent")
    if soc is None and elec:
        soc = elec.get("currentSoCInPercent")
    rng = bat.get("remainingCruisingRangeInMeters")
    rng = round(rng / 1000) if isinstance(rng, (int, float)) else (elec or {}).get("remainingRangeInKm")
    overall = _g(v, "status", "overall") or {}
    ac = v.get("airConditioning") or {}
    return {
        "battery": soc,
        "electricRange": rng,
        "totalRange": fuel.get("totalRangeInKm"),
        "fuelLevel": next((e.get("currentFuelLevelInPercent") for e in (fuel.get("primaryEngineRange"),
                          fuel.get("secondaryEngineRange")) if isinstance(e, dict)
                          and e.get("currentFuelLevelInPercent") is not None), None),
        "charging": str(st.get("state") or "").upper() or None,          # e.g. CHARGING, READY_FOR_CHARGING
        "chargePowerKw": st.get("chargePowerInKw"),
        "minutesToFull": st.get("remainingTimeToFullyChargedInMinutes"),
        "plug": str(st.get("plugConnectionState") or "").upper() or None,  # CONNECTED / DISCONNECTED
        "targetSoc": _g(v, "charging", "settings", "targetStateOfChargeInPercent"),
        "atHome": _g(v, "charging", "isVehicleInSavedLocation"),
        "odometer": _g(v, "odometer", "mileageInKm"),
        "locked": str(overall.get("locked") or overall.get("doorsLocked") or "").upper() or None,
        "doors": str(overall.get("doors") or "").upper() or None,
        "windows": str(overall.get("windows") or "").upper() or None,
        "climate": str(ac.get("state") or "").upper() or None,             # ON / OFF / HEATING / COOLING ...
        "climateTarget": _g(ac, "targetTemperature", "value"),
        "updated": _g(v, "charging", "carCapturedTimestamp") or _g(v, "status", "carCapturedTimestamp"),
    }


def skoda_settings(poll: Any, temp: Any, current: dict[str, Any]) -> dict[str, Any]:
    """Validated poll interval (5..60 min) and climate temperature (16..29 C)."""
    out = {"poll_minutes": current.get("poll_minutes", 10), "climate_temp": current.get("climate_temp", 21.0)}
    try:
        if poll not in (None, ""):
            out["poll_minutes"] = max(5, min(60, int(float(str(poll).replace(",", ".")))))
    except ValueError:
        pass
    try:
        if temp not in (None, ""):
            out["climate_temp"] = max(16.0, min(29.0, round(float(str(temp).replace(",", ".")) * 2) / 2))
    except ValueError:
        pass
    return out


class Skoda:
    POLL = 600  # 6 calls per hour by default, leaves room for commands within the 20/hour limit

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.k = cfg.get("skoda") or {}
        self.vin = str(self.k.get("vin") or "").strip().upper()
        try:  # optional "poll_minutes" in config.json, at least 5
            self.POLL = max(300, int(float(self.k.get("poll_minutes") or 10) * 60))
        except (TypeError, ValueError):
            pass
        self.session = None
        self.wake = asyncio.Event()
        self.pause_until = 0.0
        self.last: dict[str, Any] = {}
        self.expect: tuple | None = None  # (command, value, retries left) after a command

    async def _call(self, method: str, path: str, body: Any = None) -> Any:
        if time.time() < self.pause_until:
            raise RuntimeError("rate limited, waiting")
        headers = {"X-API-Key": self.k["api_key"], "Accept": "application/json"}
        async with self.session.request(method, SKODA_API + path, headers=headers, json=body) as r:
            exp = r.headers.get("X-API-Key-Expires-At")
            if exp:
                self.last["keyExpires"] = exp
            if r.status == 429:
                wait = int(r.headers.get("Retry-After") or 600)
                self.pause_until = time.time() + wait
                raise RuntimeError(f"rate limited for {wait} s")
            if r.status in (401, 403):
                raise PermissionError("API key expired or not valid for this car (make a new one in the MyŠkoda app)")
            text = await r.text()
            if r.status >= 400:
                raise RuntimeError(f"HTTP {r.status}: {text[:200]}")
            return json.loads(text) if text else {}

    async def _refresh(self) -> None:
        data = await self._call("GET", f"/vehicles/{self.vin}?include={SKODA_PARTS}")
        v = data.get("vehicle") or {}
        state = car_state(v)
        state["keyExpires"] = self.last.get("keyExpires")
        state["pollMinutes"] = self.POLL // 60
        state["climateTemp"] = float(self.k.get("climate_temp") or 21)
        state["errors"] = [e.get("type") for e in data.get("errors") or [] if isinstance(e, dict)]
        name = v.get("name") or v.get("licensePlate") or "Škoda"
        REG.upsert("skoda-" + self.vin, "car", name, state, True, self._command())
        log.info("[skoda] %s: battery %s%%, %s km, charging %s, plug %s", name, state["battery"],
                 state["electricRange"], state["charging"], state["plug"])
        if self.expect:
            cmd, value, left = self.expect
            done = {"on": state["charging"] == "CHARGING", "off": state["charging"] != "CHARGING",
                    "climate_on": state["climate"] not in (None, "OFF"), "climate_off": state["climate"] == "OFF",
                    "limit": state["targetSoc"] == value}.get(cmd, True)
            self.expect = None
            if not done and left > 0:
                self.expect = (cmd, value, left - 1)
                asyncio.get_running_loop().call_later(60, self.wake.set)

    def _command(self):
        async def handler(cmd: str, value: Any) -> None:
            paths = {"on": "/charging/start", "off": "/charging/stop",
                     "climate_off": "/air-conditioning/stop"}
            if cmd == "refresh":
                self.wake.set()
                return
            if cmd == "settings":  # from the SmartThings device settings
                v = value if isinstance(value, dict) else {}
                cfg = load_config()
                k = cfg.setdefault("skoda", {})
                new = skoda_settings(v.get("poll_minutes"), v.get("climate_temp"), k)
                if new != {"poll_minutes": k.get("poll_minutes", 10), "climate_temp": k.get("climate_temp", 21.0)}:
                    k.update(new)
                    save_config(cfg)
                self.k.update(new)
                self.POLL = int(new["poll_minutes"]) * 60
                log.info("[skoda] settings from SmartThings: every %s min, climate %s C", new["poll_minutes"],
                         new["climate_temp"])
                return
            if cmd == "climate_on":
                temp = float(self.k.get("climate_temp") or 21)
                await self._call("POST", f"/vehicles/{self.vin}/air-conditioning/start",
                                 {"targetTemperature": {"value": temp, "unit": "CELSIUS"}})
            elif cmd == "limit":
                await self._call("PUT", f"/vehicles/{self.vin}/charging/limit",
                                 {"targetStateOfChargeInPercent": int(value)})
            elif cmd in paths:
                await self._call("POST", f"/vehicles/{self.vin}{paths[cmd]}")
            else:
                raise ValueError(f"unsupported command {cmd}")
            log.info("[skoda] command %s %s", cmd, "" if value is None else value)
            # the car needs a moment to report back: look after 30 s, and once more 60 s later if the
            # change is not visible yet (each look costs one of the 20 requests per hour)
            self.expect = (cmd, value, 1)
            asyncio.get_running_loop().call_later(30, self.wake.set)
        return handler

    async def run(self) -> None:
        if not skoda_configured(self.k):
            log.info("[skoda] not configured")
            return
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            self.session = session
            while True:
                try:
                    await self._refresh()
                except PermissionError as ex:
                    log.error("[skoda] %s", ex)
                    REG.set_online("skoda-", False)
                    return
                except Exception as ex:  # noqa: BLE001
                    log.warning("[skoda] update failed: %s", ex)
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=self.POLL)
                except asyncio.TimeoutError:
                    pass


# ---------------------------------------------------------------- UniFi firewall switches (local Network API)
# A SmartThings switch per chosen firewall policy of a UniFi console (official Network Integration API, an API key
# made in UniFi Network, Settings, Control Plane, Integrations). "On" puts the policy in its other state: a block
# policy is paused (e.g. internet open for devices that are normally kept off it), an allow policy is enabled.
# After the set minutes the bridge puts it back by itself, also after a restart of the bridge. Only local: the
# console is reached on the LAN, its self-signed certificate is pinned when the key is saved.

UNIFI: dict[str, Any] = {"policies": [], "error": None, "updated": 0, "site": None}
UNIFI_POLL = 60  # seconds between two reads of the chosen policies (also how soon "back after X min" happens)
UNIFI_READONLY = ("id", "_id", "index", "metadata")  # fields the API sends but does not take back in a PUT


def unifi_configured(u: dict[str, Any]) -> bool:
    return bool(u.get("host") and u.get("api_key") and u.get("pin"))


def unifi_blocking(policy: dict[str, Any]) -> bool:
    """A policy that stops traffic (block or reject): its switch pauses it."""
    act = policy.get("action")
    kind = act.get("type") if isinstance(act, dict) else act
    return str(kind or "").upper() in ("BLOCK", "REJECT", "DROP")


def unifi_switch_on(policy: dict[str, Any]) -> bool:
    """Switch on = the policy is not in its normal state: a block policy paused, an allow policy enabled."""
    return (not policy.get("enabled")) if unifi_blocking(policy) else bool(policy.get("enabled"))


def unifi_put_body(policy: dict[str, Any], enabled: bool) -> dict[str, Any]:
    """The whole policy back (a PUT replaces it), only "enabled" changed."""
    body = {k: v for k, v in policy.items() if k not in UNIFI_READONLY}
    body["enabled"] = bool(enabled)
    return body


def unifi_policy_id(policy: dict[str, Any]) -> str | None:
    for k in ("id", "_id"):
        if policy.get(k) not in (None, ""):
            return str(policy[k])
    return None


def unifi_policy_list(policies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The policies a switch can be made for: own ones (not the built-in ones), with an id, ids always as text."""
    return [{"id": unifi_policy_id(p), "name": str(p.get("name") or unifi_policy_id(p)), "enabled": p.get("enabled"),
             "blocking": unifi_blocking(p)}
            for p in policies if isinstance(p, dict) and unifi_policy_id(p)
            and str((p.get("metadata") or {}).get("origin", "USER_DEFINED")).upper() != "SYSTEM_DEFINED"]


def unifi_minutes(value: Any, default: int = 60) -> int:
    try:
        return max(0, min(1440, int(float(value))))
    except (TypeError, ValueError):
        return default


def unifi_fetch_pin(host: str, port: int = 443) -> str:
    """SHA-256 of the console certificate (hex), to pin it (the console has a self-signed certificate)."""
    import ssl
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=10) as raw, ctx.wrap_socket(raw, server_hostname=host) as tls:
        der = tls.getpeercert(binary_form=True)
    return hashlib.sha256(der).hexdigest()


class UnifiFirewall:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.u = cfg.get("unifi") or {}
        self.session = None
        self.wake = asyncio.Event()
        self.site: str | None = None
        self.policies: dict[str, dict[str, Any]] = {}  # id -> last policy read

    def _base(self) -> str:
        return f"https://{self.u['host']}/proxy/network/integration/v1"

    async def _call(self, method: str, path: str, body: Any = None) -> Any:
        import aiohttp
        headers = {"X-API-KEY": str(self.u["api_key"]), "Accept": "application/json"}
        try:
            async with self.session.request(method, self._base() + path, headers=headers, json=body,
                                            ssl=aiohttp.Fingerprint(bytes.fromhex(self.u["pin"]))) as r:
                text = await r.text()
                if r.status in (401, 403):
                    raise PermissionError(f"API key refused (HTTP {r.status}): make a new key in UniFi Network, "
                                          "Settings, Control Plane, Integrations")
                if r.status >= 400:
                    raise RuntimeError(f"HTTP {r.status}: {text[:300]}")
                return json.loads(text) if text else {}
        except aiohttp.ServerFingerprintMismatch:
            raise PermissionError("the certificate of the console changed: press \"Trust the console certificate "
                                  "again\" on the setup page if you renewed it yourself") from None

    async def _site(self) -> str:
        if self.site:
            return self.site
        data = await self._call("GET", "/sites?limit=50")
        sites = data.get("data") or []
        want = str(self.u.get("site") or "default")
        for st in sites:
            if want in (st.get("internalReference"), st.get("name"), st.get("id")):
                self.site = st["id"]
                break
        else:
            if not sites:
                raise RuntimeError("no site on the console")
            self.site = sites[0]["id"]
        UNIFI["site"] = self.site
        return self.site

    async def _all_policies(self) -> list[dict[str, Any]]:
        site = await self._site()
        out: list[dict[str, Any]] = []
        offset = 0
        while True:
            data = await self._call("GET", f"/sites/{site}/firewall/policies?offset={offset}&limit=200")
            items = data.get("data") or []
            out += items
            offset += len(items)
            if not items or offset >= int(data.get("totalCount") or 0):
                return out

    def _switches(self) -> list[dict[str, Any]]:
        return [x for x in self.u.get("switches") or [] if isinstance(x, dict) and x.get("id")]

    def _until(self) -> dict[str, float]:
        return (load_config().get("unifi") or {}).get("until") or {}

    def _set_until(self, pid: str, until: float | None) -> None:
        cfg = load_config()
        u = cfg.setdefault("unifi", {})
        lst = u.setdefault("until", {})
        if until:
            lst[pid] = until
        else:
            lst.pop(pid, None)
        save_config(cfg)

    def _publish(self, sw: dict[str, Any], p: dict[str, Any] | None) -> None:
        pid = sw["id"]
        until = self._until().get(pid)
        name = sw.get("name") or ("UniFi " + str((p or {}).get("name") or pid))
        state = {"policy": (p or {}).get("name"), "policyEnabled": (p or {}).get("enabled"),
                 "minutes": unifi_minutes(sw.get("minutes")),
                 "until": dt.datetime.fromtimestamp(until).astimezone().isoformat(timespec="minutes") if until else None}
        if p is not None:
            state["switch"] = "on" if unifi_switch_on(p) else "off"
        REG.upsert("unifi-" + pid, "net_switch", name, state, p is not None, self._command(sw))

    async def _set(self, pid: str, on: bool) -> dict[str, Any]:
        site = await self._site()
        p = await self._call("GET", f"/sites/{site}/firewall/policies/{pid}")
        enabled = (not on) if unifi_blocking(p) else on
        if bool(p.get("enabled")) != enabled:
            await self._call("PUT", f"/sites/{site}/firewall/policies/{pid}", unifi_put_body(p, enabled))
            p = await self._call("GET", f"/sites/{site}/firewall/policies/{pid}")
            if bool(p.get("enabled")) != enabled:
                raise RuntimeError("the console did not take the change")
        self.policies[pid] = p
        return p

    def _command(self, sw: dict[str, Any]):
        async def handler(cmd: str, value: Any) -> None:
            pid = sw["id"]
            if cmd == "refresh":
                self.wake.set()
                return
            if cmd not in ("on", "off"):
                raise ValueError(f"unsupported command {cmd}")
            p = await self._set(pid, cmd == "on")
            minutes = unifi_minutes(sw.get("minutes"))
            self._set_until(pid, time.time() + minutes * 60 if cmd == "on" and minutes else None)
            log.info("[unifi] %s switched %s (policy %s %s)%s", sw.get("name") or pid, cmd, p.get("name"),
                     "enabled" if p.get("enabled") else "paused", f", back after {minutes} min" if cmd == "on"
                     and minutes else "")
            self._publish(sw, p)
        return handler

    async def _round(self) -> None:
        site = await self._site()
        until = self._until()
        for sw in self._switches():
            pid = sw["id"]
            try:
                p = await self._call("GET", f"/sites/{site}/firewall/policies/{pid}")
            except RuntimeError as ex:
                log.warning("[unifi] policy %s: %s", pid, ex)
                self._publish(sw, None)
                continue
            if until.get(pid) and time.time() >= until[pid]:
                if unifi_switch_on(p):
                    p = await self._set(pid, False)
                    log.info("[unifi] %s back to normal after %s min", sw.get("name") or p.get("name"),
                             unifi_minutes(sw.get("minutes")))
                self._set_until(pid, None)
            elif until.get(pid) and not unifi_switch_on(p):
                self._set_until(pid, None)  # put back in UniFi itself: nothing left to do
            self.policies[pid] = p
            self._publish(sw, p)

    async def run(self) -> None:
        if not unifi_configured(self.u):
            log.info("[unifi] not configured")
            return
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            self.session = session
            last_list = 0.0
            while True:
                try:
                    if time.time() - last_list > 3600 or not UNIFI["policies"]:
                        allp = await self._all_policies()
                        UNIFI["policies"] = unifi_policy_list(allp)
                        last_list = time.time()
                        log.info("[unifi] connected: %d policies, %d of them own", len(allp), len(UNIFI["policies"]))
                        if allp:
                            kinds: dict[str, int] = {}
                            for p in allp:
                                k = f"{(p.get('metadata') or {}).get('origin')}/{'id' if unifi_policy_id(p) else 'no id'}"
                                kinds[k] = kinds.get(k, 0) + 1
                            log.info("[unifi] policy kinds %s, fields %s", kinds, sorted(allp[-1])[:25])
                    await self._round()
                    UNIFI["error"], UNIFI["updated"] = None, int(time.time())
                except PermissionError as ex:
                    UNIFI["error"] = str(ex)
                    log.error("[unifi] %s", ex)
                    REG.set_online("unifi-", False)
                    return
                except Exception as ex:  # noqa: BLE001
                    UNIFI["error"] = safe_err(ex)
                    log.warning("[unifi] update failed: %s", safe_err(ex))
                    REG.set_online("unifi-", False)
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=UNIFI_POLL)
                except asyncio.TimeoutError:
                    pass


# ---------------------------------------------------------------- UniFi Protect alarms (webhook of the Alarm Manager)
# An alarm in UniFi Protect (Alarm Manager) can call a webhook: a fixed address that a hub driver cannot offer (an
# Edge driver only gets a random port). The bridge has a fixed port and shows all alarms on ONE device
# "Protect Alarms" with a button per kind (known vehicle, known face, glass break, smoke, door, leak, site ...), so
# one webhook (or one per Protect category) is enough and a routine per kind is all you make in SmartThings.
# What the Protect driver already has (person, vehicle, animal per camera) does not need this.
# Address: http://<bridge>:<port>/protect/alarm with "Authorization: Bearer <secret>" (Protect: Authentication
# Bearer), or http://<bridge>:<port>/protect/alarm/<secret>. The secret is made on the setup page, never logged.

PROTECT: dict[str, Any] = {"last": None, "count": 0, "wrong": 0}
PROTECT_ID = "protect-alarms"

# (component in the driver, label, pattern on the trigger key); first match wins, the rest is "other"
PROTECT_KINDS: list[tuple[str, str, str]] = [
    ("knownVehicle", "Known vehicle", r"plate|vehicle.?of.?interest|known.?vehicle|lpr"),
    ("knownFace", "Known face", r"face|person.?of.?interest|known.?(person|face)"),
    ("glassBreak", "Glass break", r"glass"),
    ("smokeCo", "Smoke or CO alarm", r"smoke|cmonx|carbon|(^|[^a-z])co([^a-z]|$)|coalarm"),
    ("siren", "Siren", r"siren"),
    ("burglar", "Burglar", r"burglar"),
    ("sound", "Other sound", r"horn|bark|speak|baby|audio|sound|alrm"),
    ("waterLeak", "Water leak", r"leak|water"),
    ("doorWindow", "Door or window", r"open|close|entry|window|contact|door(?!bell)"),
    ("sensor", "Sensor", r"battery|extreme|temperat|humid|tamper|sensor"),
    ("site", "Site", r"device|offline|online|update|admin|adopt|discover|limit|geofence|application|setting|issue"),
    ("detection", "Detection (line, zone)", r"person|vehicle|animal|package|motion|line|zone|loiter|ring|idle|count|speed"),
]


def protect_kind(key: str) -> str:
    k = (key or "").lower()
    for comp, _label, pat in PROTECT_KINDS:
        if re.search(pat, k):
            return comp
    return "other"


def protect_alarm_info(body: Any, path_name: str | None = None) -> tuple[str, str, str]:
    """(alarm name, kind = component, short description) from the JSON Protect sends."""
    alarm = body.get("alarm") if isinstance(body, dict) else None
    alarm = alarm if isinstance(alarm, dict) else {}
    name = str(alarm.get("name") or path_name or "Protect alarm").strip()[:50] or "Protect alarm"
    trigs = alarm.get("triggers") if isinstance(alarm.get("triggers"), list) else []
    t = trigs[0] if trigs and isinstance(trigs[0], dict) else {}
    key = str(t.get("key") or "")
    parts = [key]
    group = t.get("group") if isinstance(t.get("group"), dict) else {}
    val = t.get("value") or group.get("name")
    if val:
        parts.append(str(val))
    zones = t.get("zones") if isinstance(t.get("zones"), dict) else {}
    parts += [w for w in ("line", "zone", "loiter") if zones.get(w)]
    if t.get("device"):
        parts.append("camera " + str(t["device"])[-6:])
    kind = protect_kind(key) if key else protect_kind(name)
    return name, kind, ", ".join(x for x in parts if x)[:100]


async def protect_command(cmd: str, value: Any) -> None:
    """Nothing to command (refresh from SmartThings is fine)."""


def protect_register(state: dict[str, Any] | None = None) -> str:
    REG.upsert(PROTECT_ID, "protect_alarms", "Protect Alarms", state or {"at": 0, "kind": "", "last": ""}, True,
               protect_command)
    return PROTECT_ID


def protect_restore(cfg: dict[str, Any]) -> None:
    """After a bridge restart the device is back with at 0 (the driver does not see that as an alarm)."""
    if (cfg.get("protect") or {}).get("token"):
        protect_register()


def protect_fire(body: Any, path_name: str | None = None) -> str:
    name, kind, what = protect_alarm_info(body, path_name)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    last = f"{stamp} {name}" + (f" ({what})" if what else "")
    protect_register({"at": int(time.time() * 1000), "kind": kind, "last": last})
    PROTECT.update(last=f"{last} -> {kind}", count=PROTECT["count"] + 1)
    log.info("[protect] alarm '%s' -> %s%s", name, kind, f" ({what})" if what else "")
    try:
        asyncio.get_running_loop().create_task(protect_to_ha(kind, name))
    except RuntimeError:
        pass
    return PROTECT_ID


async def protect_to_ha(kind: str, name: str) -> None:
    """Pass the alarm on to Home Assistant as event protect_alarm {kind, name} (the HA notifications listen to it), so
    the alarms in UniFi need no new webhook address. Needs cfg hass.url and hass.token; never logs the token."""
    hs = load_config().get("hass") or {}
    if not (hs.get("url") and hs.get("token")):
        return
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.post(f"{hs['url']}/api/events/protect_alarm", json={"kind": kind, "name": name},
                                    headers={"Authorization": "Bearer " + hs["token"]}) as r:
                if r.status >= 300:
                    log.warning("[protect] Home Assistant event: HTTP %s", r.status)
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        log.warning("[protect] Home Assistant event: %s", e)


# ---------------------------------------------------------------- SmartThings cloud devices -> Home Assistant
# A few devices exist only in the SmartThings cloud (the light and sound sensor inside a Samsung TV: the TV gives them
# out locally only with a key that cannot be read). cfg hass.mirror = {deviceId: name} passes their values on to Home
# Assistant as event st_mirror {name, attribute, value, unit, at}; trigger based template sensors there keep them.

MIRROR_EVERY = 60
MIRROR_ATTRS = ("illuminance", "brightnessIntensity", "soundDetected")
# cfg hass.control = {deviceId: name}: devices that stay on a SmartThings hub for now but can be used from Home
# Assistant (and so by voice). Home Assistant fires the event st_command {name, command: on | off | setLevel, level};
# their switch and level come back as st_mirror events. Only the devices listed there, only these commands.
CONTROL_ATTRS = ("switch", "level")
CONTROL_WAKE: asyncio.Event | None = None


def control_command(control: dict[str, str], data: Any) -> tuple[str, dict[str, Any]] | None:
    """The SmartThings device id and command for an st_command event, or None when it is not allowed."""
    if not isinstance(data, dict):
        return None
    did = next((d for d, n in (control or {}).items() if n and n == data.get("name")), None)
    cmd = data.get("command")
    if not did:
        return None
    if cmd in ("on", "off"):
        return did, {"component": "main", "capability": "switch", "command": cmd}
    if cmd == "setLevel":
        try:
            level = max(1, min(100, int(float(data.get("level")))))
        except (TypeError, ValueError):
            return None
        return did, {"component": "main", "capability": "switchLevel", "command": "setLevel", "arguments": [level]}
    return None


# cfg hass.local = {bridge device id: name}: devices this bridge drives on the LAN itself (Tuya heaters: they accept one
# local connection, so Home Assistant can not talk to them next to the bridge). The same st_command event with
# command on | off | setpoint (temperature); the state goes to Home Assistant as event st_local {name, online, ...}
# at each change and again when the connection with Home Assistant was made anew.
LOCAL_KEYS = ("power", "temperature", "setpoint", "floorTemperature", "operatingState")
LOCAL_SEEN: dict[str, Any] = {}


def local_command(local: dict[str, str], data: Any) -> tuple[str, str, Any] | None:
    """The bridge device id, command and value for an st_command event, or None when it is not allowed."""
    if not isinstance(data, dict):
        return None
    did = next((d for d, n in (local or {}).items() if n and n == data.get("name")), None)
    cmd = data.get("command")
    if did and cmd in ("on", "off"):
        return did, cmd, None
    if did and cmd == "setpoint":
        try:
            return did, cmd, float(data.get("temperature"))
        except (TypeError, ValueError):
            return None
    return None


def local_event(name: str, dev: dict[str, Any] | None) -> dict[str, Any]:
    st = (dev or {}).get("state") or {}
    return {"name": name, "online": bool((dev or {}).get("online")), **{k: st.get(k) for k in LOCAL_KEYS}}


async def local_loop() -> None:
    await asyncio.sleep(25)
    warned = ""
    while True:
        hs = load_config().get("hass") or {}
        if not (hs.get("local") and hs.get("url") and hs.get("token")):
            await asyncio.sleep(60)
            continue
        try:
            for did, name in hs["local"].items():
                ev = local_event(str(name), REG.devices.get(did))
                if LOCAL_SEEN.get(did) == ev:
                    continue
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
                    async with session.post(f"{hs['url']}/api/events/st_local", json=ev,
                                            headers={"Authorization": "Bearer " + hs["token"]}) as r:
                        if r.status >= 300:
                            raise RuntimeError(f"Home Assistant event: HTTP {r.status}")
                LOCAL_SEEN[did] = ev
            warned = ""
        except Exception as ex:  # noqa: BLE001
            msg = safe_err(ex)
            if msg != warned:
                warned = msg
                log.info("[local] %s", msg)
        await asyncio.sleep(2)


async def control_loop() -> None:
    warned = ""
    await asyncio.sleep(20)
    while True:
        hs = load_config().get("hass") or {}
        if not ((hs.get("control") or hs.get("local")) and hs.get("url") and hs.get("token")):
            await asyncio.sleep(60)
            continue
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(hs["url"].rstrip("/").replace("http", "ws", 1) + "/api/websocket",
                                              heartbeat=30) as ws:
                    await ws.receive_json(timeout=15)
                    await ws.send_json({"type": "auth", "access_token": hs["token"]})
                    if (await ws.receive_json(timeout=15)).get("type") != "auth_ok":
                        raise RuntimeError("Home Assistant did not accept the token")
                    await ws.send_json({"id": 1, "type": "subscribe_events", "event_type": "st_command"})
                    log.info("[control] listening to Home Assistant, %d device(s)",
                             len(hs.get("control") or {}) + len(hs.get("local") or {}))
                    LOCAL_SEEN.clear()   # Home Assistant may have restarted: send the states again
                    warned = ""
                    async for m in ws:
                        if m.type != aiohttp.WSMsgType.TEXT:
                            continue
                        ev = json.loads(m.data)
                        if ev.get("type") != "event":
                            continue
                        data = (ev.get("event") or {}).get("data")
                        own = local_command(hs.get("local") or {}, data)
                        if own:
                            handler = REG.handlers.get(own[0])
                            try:
                                if handler is None:
                                    raise RuntimeError("device not known to the bridge")
                                await handler(own[1], own[2])
                            except Exception as ex:  # noqa: BLE001
                                log.warning("[local] %s: %s", data.get("name"), safe_err(ex))
                            continue
                        hit = control_command(hs.get("control") or {}, data)
                        if not hit:
                            log.info("[control] event not allowed")
                            continue
                        try:
                            await ST_CLOUD.call("POST", f"/devices/{hit[0]}/commands", {"commands": [hit[1]]})
                        except Exception as ex:  # noqa: BLE001
                            log.warning("[control] %s", safe_err(ex))
                        if CONTROL_WAKE is not None:
                            CONTROL_WAKE.set()
        except Exception as ex:  # noqa: BLE001
            msg = safe_err(ex)
            if msg != warned:
                warned = msg
                log.info("[control] %s", msg)
        await asyncio.sleep(10)



def mirror_new(name: str, status: dict[str, Any], events: list[dict[str, Any]], seen: dict[str, Any],
               attrs: tuple[str, ...] = MIRROR_ATTRS) -> list[dict[str, Any]]:
    """The changes since the last time, oldest first. status = GET /devices/{id}/status, events = the history items of
    the device; seen (changed in place) keeps the last value and time of each attribute."""
    out: list[dict[str, Any]] = []
    start = not seen
    for e in sorted(events or [], key=lambda x: x.get("epoch") or 0):
        at, ms = str(e.get("attribute") or ""), int(e.get("epoch") or 0)
        if at not in attrs or ms <= seen.get("ms:" + at, 0):
            continue
        seen["ms:" + at] = ms
        if start:   # after a restart: only remember where the history was
            continue
        seen[at] = e.get("value")
        out.append({"name": name, "attribute": at, "value": e.get("value"), "unit": e.get("unit") or None, "at": ms})
    main = ((status or {}).get("components") or {}).get("main") or {}
    for cap in main.values():
        for at, v in (cap or {}).items():
            if at in attrs and isinstance(v, dict) and v.get("value") is not None and seen.get(at) != v["value"]:
                seen[at] = v["value"]
                out.append({"name": name, "attribute": at, "value": v["value"], "unit": v.get("unit") or None,
                            "at": _iso_ms(v.get("timestamp"))})
    return out


async def mirror_loop() -> None:
    global CONTROL_WAKE
    CONTROL_WAKE = asyncio.Event()
    seen: dict[str, dict[str, Any]] = {}
    warned = ""
    await asyncio.sleep(45)
    while True:
        hs = load_config().get("hass") or {}
        control = hs.get("control") or {}
        mirror = {**(hs.get("mirror") or {}), **control}
        if mirror and hs.get("url") and hs.get("token") and STCloud.configured():
            try:
                loc = (await ST_CLOUD.load())["loc"]["locationId"]
                for did, name in mirror.items():
                    st = await ST_CLOUD.call("GET", f"/devices/{did}/status") or {}
                    hist = {} if did in control else await ST_CLOUD.call(
                        "GET", f"/history/devices?locationId={loc}&deviceId={did}&limit=20") or {}
                    state = dict(seen.get(did) or {})
                    new = mirror_new(str(name), st, hist.get("items") or [], state,
                                     CONTROL_ATTRS if did in control else MIRROR_ATTRS)
                    if new:
                        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
                            for ev in new:
                                async with session.post(f"{hs['url']}/api/events/st_mirror", json=ev,
                                                        headers={"Authorization": "Bearer " + hs["token"]}) as r:
                                    if r.status >= 300:
                                        raise RuntimeError(f"Home Assistant event: HTTP {r.status}")
                    seen[did] = state  # only after Home Assistant took them, otherwise they go again next time
                warned = ""
            except Exception as ex:  # noqa: BLE001
                msg = safe_err(ex)
                if msg != warned:
                    warned = msg
                    log.info("[mirror] %s", msg)
        try:   # sooner after a command, so Home Assistant sees the result
            await asyncio.wait_for(CONTROL_WAKE.wait(), timeout=MIRROR_EVERY)
            CONTROL_WAKE.clear()
            await asyncio.sleep(4)
        except asyncio.TimeoutError:
            pass


# ---------------------------------------------------------------- Proxmox notifications (webhook -> one device)
# Proxmox VE (Datacenter, Notifications) can send every notification (backup, disk, updates, cron mail) to a webhook.
# The bridge shows them on ONE device "Proxmox Alerts" with a button per severity (error, warning, info), so a
# routine can send a push notification; no mail server and no password. Address: POST
# http://<bridge>:<port>/proxmox/notify with "Authorization: Bearer <secret>"; the secret is made by the admin tool
# pve_notify (or the setup page), stored in config.json and in Proxmox as a webhook secret; never logged.

PVENOTE: dict[str, Any] = {"last": None, "count": 0, "wrong": 0}
PVENOTE_ID = "proxmox-alerts"
PVENOTE_FILE = DATA / "proxmox_notifications.json"   # the last 30, full text, shown on the setup page (LAN only)


def pve_note_items() -> list[dict[str, Any]]:
    try:
        items = json.loads(PVENOTE_FILE.read_text("utf-8"))
        return items if isinstance(items, list) else []
    except (OSError, ValueError):
        return []


def pve_note_html() -> str:
    items = pve_note_items()
    if not items:
        return "<p>No notification from Proxmox yet.</p>"
    out = []
    for it in reversed(items):
        sev = html.escape(str(it.get("severity") or ""))
        head = f"{html.escape(str(it.get('time') or ''))} &middot; {sev} &middot; {html.escape(str(it.get('title') or ''))}"
        out.append(f"<details><summary>{head}</summary><pre style=\"white-space:pre-wrap\">"
                   f"{html.escape(str(it.get('message') or ''))}</pre></details>")
    return "".join(out)


def pve_note_kind(severity: Any) -> str:
    sev = str(severity or "").lower()
    if sev in ("error", "err", "critical", "crit", "alert", "emerg"):
        return "error"
    if sev in ("warning", "warn", "unknown"):     # unknown = a forwarded system mail (e.g. a cron error)
        return "warning"
    return "info"


async def pve_note_command(cmd: str, value: Any) -> None:
    """Nothing to command (refresh from SmartThings is fine)."""


def pve_note_register(state: dict[str, Any] | None = None) -> str:
    REG.upsert(PVENOTE_ID, "proxmox_alerts", "Proxmox Alerts", state or {"at": 0, "kind": "", "last": ""}, True,
               pve_note_command)
    return PVENOTE_ID


def pve_note_restore(cfg: dict[str, Any]) -> None:
    if (cfg.get("pve_notify") or {}).get("token"):
        pve_note_register()


async def pve_note_phone(kind: str, title: str, message: str) -> None:
    """Also push it to the phone through the Home Assistant app (cfg pve_notify.ha_notify = notify service, e.g.
    mobile_app_<phone>; ha_levels = which severities, default error and warning): full text, tap opens the list."""
    cfg = load_config()
    pn, hs = cfg.get("pve_notify") or {}, cfg.get("hass") or {}
    svc = str(pn.get("ha_notify") or "")
    if not (svc and hs.get("url") and hs.get("token")) or kind not in (pn.get("ha_levels") or ["error", "warning"]):
        return
    word = {"error": "fout", "warning": "waarschuwing"}.get(kind, "melding")
    body = {"title": f"Proxmox {word}: {title}"[:120], "message": (message or title)[:1500],
            "data": {"clickAction": str(pn.get("link") or "https://192.168.2.12:8443/setup#proxmox"),
                     "channel": "Proxmox", "importance": "high" if kind == "error" else "default",
                     "group": "proxmox"}}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.post(f"{hs['url']}/api/services/notify/{svc}", json=body,
                                    headers={"Authorization": "Bearer " + hs["token"]}) as r:
                if r.status >= 300:
                    log.warning("[proxmox] Home Assistant notify %s: HTTP %s", svc, r.status)
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        log.warning("[proxmox] Home Assistant notify %s: %s", svc, e)


def pve_note_fire(body: Any) -> str:
    b = body if isinstance(body, dict) else {}
    title = " ".join(str(b.get("title") or "Proxmox notification").split())[:90]
    kind = pve_note_kind(b.get("severity"))
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    last = f"{stamp} {title}"
    items = pve_note_items()
    items.append({"time": stamp, "severity": kind, "title": title, "message": str(b.get("message") or "")[:20000]})
    try:
        tmp = PVENOTE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(items[-30:], ensure_ascii=False), "utf-8")
        tmp.replace(PVENOTE_FILE)
    except OSError as e:
        log.warning("[proxmox] could not save the notification list: %s", e)
    pve_note_register({"at": int(time.time() * 1000), "kind": kind, "last": last})
    PVENOTE.update(last=f"{last} -> {kind}", count=PVENOTE["count"] + 1)
    log.info("[proxmox] notification '%s' -> %s", title, kind)
    try:
        asyncio.get_running_loop().create_task(pve_note_phone(kind, title, str(b.get("message") or "")))
    except RuntimeError:
        pass                                   # no loop (tests)
    return PVENOTE_ID


# ---------------------------------------------------------------- iRobot account (favorites for the Roomba driver)

IROBOT: dict[str, Any] = {"robots": {}, "updated": 0, "error": None, "refresh": None}


def irobot_configured(r: dict[str, Any]) -> bool:
    return bool(r.get("username") and r.get("password") and not str(r.get("password")).startswith("PLAK_HIER"))


def favorites_for(raw: list[dict[str, Any]], blid: str) -> list[dict[str, Any]]:
    """Turn the account's favorites into local start commands for one robot."""
    out = []
    for f in raw or []:
        if not isinstance(f, dict) or f.get("deleted") or f.get("hidden"):
            continue
        cmds = [c for c in (f.get("commanddefs") or []) if isinstance(c, dict)]
        mine = [c for c in cmds if str(c.get("robot_id") or c.get("robotId") or blid) == blid]
        if not mine:
            continue
        c = mine[0]
        # "id" names the command inside the favorite; the robot does not need it
        params = {k: v for k, v in c.items()
                  if k not in ("id", "robot_id", "robotId", "command", "time", "initiator")}
        out.append({"name": f.get("name") or "Favorite", "id": f.get("favorite_id"),
                    "command": c.get("command") or "start", "params": params, "order": f.get("display_order")})
    out.sort(key=lambda x: (x["order"] is None, x["order"] or 0))
    return out


class IRobotCloud:
    REFRESH = 12 * 3600
    MIN_GAP = 600

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.r = cfg.get("irobot") or {}
        self.account = None
        self.wake = asyncio.Event()

    async def _fetch(self) -> None:
        raw = await self.account.classic_rest().get_favorites()
        robots = {}
        for blid, entry in (self.account.robots or {}).items():
            robots[blid] = {"name": getattr(entry, "name", None), "favorites": favorites_for(raw, blid)}
        IROBOT.update(robots=robots, updated=int(time.time()), error=None)
        log.info("[irobot] %d favorite(s) for %d robot(s)", sum(len(r["favorites"]) for r in robots.values()),
                 len(robots))

    async def run(self) -> None:
        if not irobot_configured(self.r):
            log.info("[irobot] not configured (optional: favorite names for the Roomba driver)")
            return
        import aiohttp
        from roombapy_prime import CloudAccount
        from roombapy_prime.auth import AuthCredentialsError, AuthRateLimitedError
        IROBOT["refresh"] = self.wake
        async with aiohttp.ClientSession() as session:
            last = 0.0
            while True:
                try:
                    if self.account is None:
                        self.account = await CloudAccount.login(session, self.r["username"], self.r["password"],
                                                                str(self.r.get("country") or "NL").upper())
                        log.info("[irobot] logged in, %d robot(s) on the account", len(self.account.robots or {}))
                    last = time.time()
                    await self._fetch()
                except AuthCredentialsError as ex:
                    IROBOT["error"] = "login refused (check e-mail and password)"
                    log.error("[irobot] login refused: %s. Not retrying; fix it on the setup page", ex)
                    return
                except AuthRateLimitedError as ex:
                    IROBOT["error"] = "iRobot asks to wait (too many logins)"
                    log.warning("[irobot] rate limited: %s (retry in 30 min)", ex)
                    self.account = None
                    await asyncio.sleep(1800)
                    continue
                except Exception as ex:  # noqa: BLE001
                    IROBOT["error"] = str(ex)[:200]
                    log.warning("[irobot] update failed: %s", ex)
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=self.REFRESH)
                except asyncio.TimeoutError:
                    pass
                gap = self.MIN_GAP - (time.time() - last)  # refresh from the hub: at most every 10 minutes
                if gap > 0:
                    await asyncio.sleep(gap)


# ---------------------------------------------------------------- Amazon Echo (speak, announce, volume, voice commands)
# Amazon has no official API for this. Like Alexa Media Player (Home Assistant) the bridge uses the Alexa web API
# through alexapy (Apache-2.0, gitlab.com/keatontaylor/alexapy). The login runs once through the setup page: the
# bridge relays the Amazon login page (proxy, so captchas and 2FA work in your own browser) and keeps only the
# OAuth refresh token in config.json. It can stop working when Amazon changes its website.

ECHO_DOMAINS = ("amazon.de", "amazon.com", "amazon.co.uk", "amazon.fr", "amazon.it", "amazon.es", "amazon.nl")
ECHO_LOGIN: dict[str, Any] = {"login": None, "proxy": None, "url": None, "error": None, "done": False}
ECHO: dict[str, Any] = {"devices": 0, "error": None, "updated": 0}
ECHO_DIR = DATA / "echo"


def echo_configured(a: dict[str, Any]) -> bool:
    return bool(a.get("email") and (a.get("oauth") or {}).get("refresh_token"))


def echo_wanted(d: dict[str, Any]) -> bool:
    """Speakers and screens that can play audio; not the Alexa app, Fire TV remotes or third party devices."""
    caps = set(d.get("capabilities") or [])
    fam = str(d.get("deviceFamily") or "")
    # speaker groups from the Alexa app (WHA) also get a device: speak or play music on the whole group
    return "AUDIO_PLAYER" in caps and fam not in ("VOX", "THIRD_PARTY_AVS_MEDIA_DISPLAY", "TABLET")


def echo_volume(value: Any) -> int:
    v = int(round(float(value)))
    return max(0, min(100, v))


def echo_text(value: Any, limit: int = 250) -> str:
    t = " ".join(str(value or "").split())
    if not t:
        raise ValueError("empty text")
    return t[:limit]


def echo_volumes_from(js: Any) -> dict[str, int]:
    """Speaker volume per serial from Amazon's allDeviceVolumes answer."""
    out: dict[str, int] = {}
    for v in (js or {}).get("volumes") or [] if isinstance(js, dict) else []:
        try:
            if v.get("dsn") is not None and v.get("speakerVolume") is not None:
                out[str(v["dsn"])] = echo_volume(v["speakerVolume"])
        except (TypeError, ValueError, AttributeError):
            continue
    return out


ECHO_PUSH_KNOWN = {"PUSH_VOLUME_CHANGE", "PUSH_DOPPLER_CONNECTION_CHANGE", "PUSH_AUDIO_PLAYER_STATE",
                   "PUSH_MEDIA_CHANGE", "PUSH_MEDIA_QUEUE_CHANGE", "PUSH_BLUETOOTH_STATE_CHANGE",
                   "PUSH_NOTIFICATION_CHANGE", "PUSH_MEDIA_PROGRESS_CHANGE", "PUSH_ACTIVITY", "PUSH_EQUALIZER_STATE_CHANGE",
                   "PUSH_CONTENT_FOCUS_CHANGE", "PUSH_DEVICE_SETUP_STATE_CHANGE", "PUSH_LIST_ITEM_CHANGE",
                   "PUSH_LIST_CHANGE", "PUSH_MICROPHONE_STATE", "PUSH_DELETE_DOPPLER_ACTIVITIES",
                   "PUSH_MEDIA_PREFERENCE_CHANGE", "PUSH_TODO_CHANGE"}


def echo_sensors_from(appliances: Any) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Built-in Echo sensors from Alexa's network details: (serial -> entityId of an Echo with a temperature, motion or
    light sensor, serial -> sensor types).
    Only Amazon's own appliances that name the Echo serial in alexaDeviceIdentifierList."""
    temp: dict[str, str] = {}
    kinds: dict[str, list[str]] = {}
    for a in appliances or []:
        if not isinstance(a, dict) or not str(a.get("manufacturerName") or "").lower().startswith("amazon"):
            continue
        serials = [str(x.get("dmsDeviceSerialNumber")) for x in a.get("alexaDeviceIdentifierList") or []
                   if isinstance(x, dict) and x.get("dmsDeviceSerialNumber")]
        types = [str(t) for t in a.get("applianceTypes") or []]
        ifaces = [str(c.get("interfaceName")) for c in a.get("capabilities") or []
                  if isinstance(c, dict) and c.get("interfaceName")]
        for serial in serials:
            k = kinds.setdefault(serial, [])
            for t in types + [i for i in ifaces if i not in ("Alexa", "Alexa.EndpointHealth")]:
                if t not in k:
                    k.append(t)
            if a.get("entityId") and ("TEMPERATURE_SENSOR" in types or "Alexa.TemperatureSensor" in ifaces
                                      or "Alexa.MotionSensor" in ifaces or "Alexa.LightSensor" in ifaces):
                temp[serial] = str(a["entityId"])
    return temp, kinds


def echo_appliances_in(js: Any, out: list | None = None, depth: int = 0) -> list[dict[str, Any]]:
    """Every appliance dict (one with applianceTypes) anywhere in an Alexa answer (GraphQL or the older phoenix one,
    whose networkDetail is a JSON string)."""
    out = [] if out is None else out
    if depth > 12:
        return out
    if isinstance(js, str) and js[:1] == "{" and "applianceTypes" in js:
        try:
            js = json.loads(js)
        except ValueError:
            return out
    if isinstance(js, dict):
        if "applianceTypes" in js:
            out.append(js)
            return out
        for v in js.values():
            echo_appliances_in(v, out, depth + 1)
    elif isinstance(js, list):
        for v in js:
            echo_appliances_in(v, out, depth + 1)
    return out


ECHO_GQL_ENDPOINTS = """query CustomerSmartHome { endpoints(endpointsQueryParams: { paginationParams: { disablePagination: true } })
 { items { id legacyAppliance { applianceId applianceTypes manufacturerName entityId capabilities
 alexaDeviceIdentifierList } } } }"""
ECHO_GQL_TEMPS = """query getEndpointFeatures($endpointIds: [String]!) { listEndpoints(listEndpointsInput: {
 latencyTolerance: LOW, endpointIds: $endpointIds, includeHouseholdDevices: true }) { endpoints { endpointId: id
 features { name properties { __typename ... on TemperatureSensor { value { value scale } }
 ... on DetectionState { detectionStateValue } } } } } }"""


def echo_endpoint_ids(js: Any) -> dict[str, str]:
    """entityId -> GraphQL endpoint id from the endpoints answer."""
    out: dict[str, str] = {}
    items = ((((js or {}).get("data") or {}).get("endpoints") or {}).get("items") or []) if isinstance(js, dict) else []
    for it in items:
        if isinstance(it, dict) and it.get("id") and isinstance(it.get("legacyAppliance"), dict):
            e = it["legacyAppliance"].get("entityId")
            if e:
                out[str(e)] = str(it["id"])
    return out


def echo_gql_values(js: Any) -> dict[str, dict[str, Any]]:
    """endpoint id -> {"temperature": °C, "motion": "active"/"inactive"} from the getEndpointFeatures answer."""
    out: dict[str, dict[str, Any]] = {}
    rows = ((((js or {}).get("data") or {}).get("listEndpoints") or {}).get("endpoints") or []) if isinstance(js, dict) else []
    for row in rows:
        try:
            ep = str(row["endpointId"])
            for f in row.get("features") or []:
                for p in f.get("properties") or []:
                    if p.get("__typename") == "DetectionState" and f.get("name") == "motionSensor":
                        v = str(p.get("detectionStateValue") or "").upper()
                        if v in ("DETECTED", "NOT_DETECTED"):
                            out.setdefault(ep, {})["motion"] = "active" if v == "DETECTED" else "inactive"
        except (TypeError, ValueError, AttributeError, KeyError):
            continue
    for ep, t in echo_gql_temps(js).items():
        out.setdefault(ep, {})["temperature"] = t
    return out


def echo_gql_features(js: Any) -> list[str]:
    """'feature: types' of all endpoints (each kind once), to see what Alexa offers (no names or ids)."""
    rows = ((((js or {}).get("data") or {}).get("listEndpoints") or {}).get("endpoints") or []) if isinstance(js, dict) else []
    out: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        for f in (row.get("features") or []) if isinstance(row, dict) else []:
            if isinstance(f, dict):
                k = "%s:%s" % (f.get("name"), "/".join(str(p.get("__typename")) for p in f.get("properties") or []
                                                      if isinstance(p, dict)))
                if k not in out:
                    out.append(k)
    return out


def echo_gql_temps(js: Any) -> dict[str, float]:
    """endpoint id -> temperature in °C from the getEndpointFeatures answer."""
    out: dict[str, float] = {}
    rows = ((((js or {}).get("data") or {}).get("listEndpoints") or {}).get("endpoints") or []) if isinstance(js, dict) else []
    for row in rows:
        try:
            for f in row.get("features") or []:
                for p in f.get("properties") or []:
                    if p.get("__typename") != "TemperatureSensor":
                        continue
                    v = p.get("value") or {}
                    t = float(v.get("value"))
                    if str(v.get("scale") or "CELSIUS").upper().startswith("F"):
                        t = (t - 32) * 5 / 9
                    if -40 < t < 80:
                        out[str(row["endpointId"])] = round(t, 1)
        except (TypeError, ValueError, AttributeError, KeyError):
            continue
    return out


def echo_temps_from(js: Any) -> dict[str, float]:
    """entityId -> temperature in °C from Alexa's /api/phoenix/state answer."""
    out: dict[str, float] = {}
    for st in (js or {}).get("deviceStates") or [] if isinstance(js, dict) else []:
        try:
            eid = str(((st or {}).get("entity") or {}).get("entityId") or "")
            for c in st.get("capabilityStates") or []:
                c = json.loads(c) if isinstance(c, str) else c
                if c.get("namespace") == "Alexa.TemperatureSensor" and c.get("name") == "temperature":
                    v = c.get("value") or {}
                    t = float(v.get("value"))
                    if str(v.get("scale") or "CELSIUS").upper().startswith("F"):
                        t = (t - 32) * 5 / 9
                    if eid and -40 < t < 80:
                        out[eid] = round(t, 1)
        except (TypeError, ValueError, AttributeError):
            continue
    return out


ECHO_TEXT_CMDS = ("speak", "announce", "command", "routine", "music", "push", "skill", "bluetooth")
# Alexa sound library ids for the SmartThings list (any other amzn_sfx_ id also works)
ECHO_SOUNDS = {
    "doorbell": "amzn_sfx_doorbell_chime_01", "doorbell2": "amzn_sfx_doorbell_01",
    "bell": "amzn_sfx_church_bell_1x_02", "alarm": "amzn_sfx_scifi_alarm_01", "buzzer": "amzn_sfx_buzz_electronic_01",
    "bugle": "amzn_sfx_trumpet_bugle_04", "applause": "amzn_sfx_crowd_applause_01", "cat": "amzn_sfx_cat_meow_1x_01",
    "dog": "amzn_sfx_dog_med_bark_1x_02", "ding": "amzn_sfx_scifi_sheilds_up_01",
}
ECHO_PROVIDERS = {"spotify": "SPOTIFY", "amazon": "AMAZON_MUSIC", "tunein": "TUNEIN", "apple": "APPLE_MUSIC",
                  "deezer": "DEEZER", "radio": "TUNEIN"}


def echo_music(text: Any) -> tuple[str | None, str]:
    """'spotify: Coldplay' -> ("SPOTIFY", "Coldplay"); without a known prefix Alexa picks the default service."""
    t = echo_text(text)
    head, sep, rest = t.partition(":")
    if sep and head.strip().lower() in ECHO_PROVIDERS and rest.strip():
        return ECHO_PROVIDERS[head.strip().lower()], rest.strip()
    return None, t


def echo_dnd_from(js: Any) -> dict[str, bool]:
    out: dict[str, bool] = {}
    for x in (js or {}).get("doNotDisturbDeviceStatusList") or [] if isinstance(js, dict) else []:
        if isinstance(x, dict) and x.get("deviceSerialNumber"):
            out[str(x["deviceSerialNumber"])] = bool(x.get("enabled"))
    return out


def echo_bluetooth_from(js: Any) -> dict[str, dict[str, Any]]:
    """Per serial: the connected device name ('' = none) and the paired devices (name -> address)."""
    out: dict[str, dict[str, Any]] = {}
    for x in (js or {}).get("bluetoothStates") or [] if isinstance(js, dict) else []:
        if not isinstance(x, dict) or not x.get("deviceSerialNumber"):
            continue
        paired = [p for p in x.get("pairedDeviceList") or [] if isinstance(p, dict)]
        con = next((p.get("friendlyName") or p.get("address") or "" for p in paired if p.get("connected")), "")
        out[str(x["deviceSerialNumber"])] = {"connected": str(con),
                                             "paired": {str(p.get("friendlyName") or ""): p.get("address")
                                                        for p in paired if p.get("address")}}
    return out


def echo_alarms_from(items: Any, now: float, tz=None) -> dict[str, dict[str, str]]:
    """Next active alarm and running timer per serial, as local 'ddd HH:MM' / 'HH:MM'."""
    import datetime as dt
    best: dict[str, dict[str, float]] = {}
    for n in items or []:
        if not isinstance(n, dict) or n.get("status") != "ON" or not n.get("deviceSerialNumber"):
            continue
        serial, kind = str(n["deviceSerialNumber"]), str(n.get("type") or "")
        when = None
        if kind == "Timer" and n.get("remainingTime") is not None:
            try:
                when = now + float(n["remainingTime"]) / 1000
            except (TypeError, ValueError):
                when = None
            key = "timer"
        elif kind in ("Alarm", "MusicAlarm"):
            key = "nextAlarm"
            try:
                if n.get("alarmTime"):
                    when = float(n["alarmTime"]) / 1000
                if (when is None or when < now) and n.get("originalDate") and n.get("originalTime"):
                    d = dt.datetime.fromisoformat(f"{n['originalDate']}T{str(n['originalTime'])[:8]}")
                    when = d.replace(tzinfo=tz).timestamp() if tz else d.timestamp()
            except (TypeError, ValueError):
                when = None
        else:
            continue
        if when is None or when < now:
            continue
        cur = best.setdefault(serial, {})
        if key not in cur or when < cur[key]:
            cur[key] = when
    out: dict[str, dict[str, str]] = {}
    for serial, v in best.items():
        o = {}
        for key, when in v.items():
            t = dt.datetime.fromtimestamp(when, tz) if tz else dt.datetime.fromtimestamp(when)
            o[key] = t.strftime("%H:%M") if key == "timer" or when - now < 20 * 3600 else t.strftime("%a %H:%M")
        out[serial] = o
    return out


def echo_player_from(js: Any) -> dict[str, str]:
    p = (js or {}).get("playerInfo") or {} if isinstance(js, dict) else {}
    state = str(p.get("state") or "").upper()
    playback = {"PLAYING": "playing", "PAUSED": "paused"}.get(state, "stopped")
    info = p.get("infoText") or {}
    title = " - ".join(x for x in (info.get("title"), info.get("subText1")) if x) if isinstance(info, dict) else ""
    return {"playback": playback, "nowPlaying": (title or "")[:250] if playback != "stopped" else ""}


def echo_push_parse(msg: Any) -> list[tuple[str, dict[str, Any]]]:
    """Alexa push (HTTP2 directive) -> [(command, payload)]."""
    out = []
    try:
        ups = msg["directive"]["payload"]["renderingUpdates"]
    except (KeyError, TypeError):
        ups = [msg] if isinstance(msg, dict) and msg.get("command") else []
    for u in ups or []:
        meta = u.get("resourceMetadata") if isinstance(u, dict) and "resourceMetadata" in u else u
        try:
            meta = json.loads(meta) if isinstance(meta, str) else meta
            pl = meta.get("payload")
            pl = json.loads(pl) if isinstance(pl, str) else (pl or {})
            if meta.get("command"):
                out.append((str(meta["command"]), pl if isinstance(pl, dict) else {}))
        except (ValueError, AttributeError, TypeError):
            continue
    return out


def echo_push_serial(pl: dict[str, Any]) -> str | None:
    d = pl.get("dopplerId") if isinstance(pl, dict) else None
    if isinstance(d, dict) and d.get("deviceSerialNumber"):
        return str(d["deviceSerialNumber"])
    key = (pl.get("key") or {}).get("entryId") if isinstance(pl, dict) and isinstance(pl.get("key"), dict) else None
    parts = str(key or "").split("#")
    return parts[2] if len(parts) > 2 and parts[2] else None


def echo_iso(ms: Any) -> str:
    import datetime as dt
    try:
        v = float(ms)
    except (TypeError, ValueError):
        return ""
    v = v / 1000 if v > 1e11 else v
    return dt.datetime.fromtimestamp(v, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class EchoDevice:
    """The few attributes AlexaAPI reads from a device."""

    def __init__(self, d: dict[str, Any]) -> None:
        self.device_serial_number = d.get("serialNumber")
        self._device_type = d.get("deviceType")
        self._device_family = d.get("deviceFamily")
        self._locale = d.get("locale") or "nl-NL"
        self._cluster_members = d.get("clusterMembers") or []


ECHO_LIMIT_PAUSE = 900  # seconds without voice history requests after "Too Many Requests"


def echo_history_wait(push_ok: bool) -> int:
    """Seconds between voice history checks when no live event asks for one. With live events working the
    history is only read after an event (and every 10 min as a safety net); without them once a minute.
    Every 15 s got the account rate limited by Amazon (bursts of "Too Many Requests")."""
    return 600 if push_ok else 60


def echo_too_many(ex: BaseException) -> bool:
    return "TooManyRequests" in type(ex).__name__ or "Too Many Requests" in str(ex)


def echo_login_obj(a: dict[str, Any]):
    from alexapy import AlexaLogin
    ECHO_DIR.mkdir(parents=True, exist_ok=True)
    return AlexaLogin(url=str(a.get("url") or "amazon.de"), email=str(a.get("email") or ""),
                      password=str(a.get("password") or ""), outputpath=lambda p: str(ECHO_DIR / p),
                      otp_secret=str(a.get("otp_secret") or ""), oauth=a.get("oauth") or {}, oauth_login=True)


def echo_save_tokens(login) -> None:
    cfg = load_config()
    a = cfg.setdefault("echo", {})
    a["oauth"] = {"access_token": login.access_token, "refresh_token": login.refresh_token,
                  "expires_in": login.expires_in, "mac_dms": login.mac_dms,
                  "code_verifier": login.code_verifier, "authorization_code": login.authorization_code}
    a.pop("password", None)  # not needed after the first login; the refresh token is enough
    save_config(cfg)


ECHO_LIVE: Any = None  # the running EchoCloud (for the Alexa routine tools)


class EchoCloud:
    REFRESH = 900  # device list every 15 minutes

    def __init__(self, cfg: dict[str, Any]) -> None:
        global ECHO_LIVE
        ECHO_LIVE = self
        self.a = cfg.get("echo") or {}
        self.login = None
        self.wake = asyncio.Event()
        self.devs: dict[str, dict[str, Any]] = {}
        self.volume: dict[str, int] = {}
        self.bt: dict[str, dict[str, Any]] = {}
        self.last_ts: dict[str, int] = {}  # newest voice history record per serial (ms)
        self.hist_wake = asyncio.Event()
        self.status_wake = asyncio.Event()
        self.player_due: set[str] = set()
        self.push_ok = False
        self.bg: list[asyncio.Task] = []
        self.sensor_wake = asyncio.Event()
        self.temp_ids: dict[str, str] = {}  # Echo serial -> Alexa entityId of its built-in temperature sensor
        self.sensors_at = 0.0

    async def _connect(self) -> None:
        self.login = echo_login_obj(self.a)
        await self.login.login(cookies=await self.login.load_cookie())
        if not await self.login.test_loggedin():
            raise PermissionError("Amazon login expired: log in again on the setup page")
        await self.login.finalize_login()
        echo_save_tokens(self.login)
        global ECHO_NOW
        ECHO_NOW = self
        log.info("[echo] logged in")

    async def push_to_phone(self, title: str, message: str) -> bool:
        """A notification in the Alexa app on the phone (not spoken). False when no Echo is known yet."""
        from alexapy import AlexaAPI
        d = next(iter(self.devs.values()), None)
        if d is None or self.login is None:
            return False
        await AlexaAPI(EchoDevice(d), self.login).send_mobilepush(message, title=title, queue_delay=0)
        return True

    async def _fetch(self) -> None:
        from alexapy import AlexaAPI
        raw = await AlexaAPI.get_devices(self.login) or []
        await self._fetch_volumes()
        seen = set()
        for d in raw:
            if not isinstance(d, dict) or not echo_wanted(d) or not d.get("serialNumber"):
                continue
            serial = str(d["serialNumber"])
            seen.add(serial)
            self.devs[serial] = d
            state = {"volume": self.volume.get(serial), "family": d.get("deviceFamily"),
                     "model": d.get("deviceType")}
            REG.upsert("echo-" + serial, "echo", d.get("accountName") or "Echo", state,
                       bool(d.get("online", True)), self._command(serial))
        missing = [x for x in seen if x not in self.volume]
        if missing:
            await self._fetch_player_volumes()
            for x in missing:
                if x in self.volume:
                    d = self.devs[x]
                    REG.upsert("echo-" + x, "echo", d.get("accountName") or "Echo", {"volume": self.volume[x]},
                               bool(d.get("online", True)))
        log.info("[echo] volume known for %d of %d", sum(1 for x in seen if x in self.volume), len(seen))
        for serial in list(self.devs):
            if serial not in seen:
                REG.set_online("echo-" + serial, False)
        ECHO.update(devices=len(seen), error=None, updated=int(time.time()))
        log.info("[echo] %d Echo device(s)", len(seen))

    def _set(self, serial: str, state: dict[str, Any]) -> None:
        d = self.devs.get(serial)
        if d is not None:
            REG.upsert("echo-" + serial, "echo", d.get("accountName") or "Echo", state, bool(d.get("online", True)))

    async def _fetch_history(self) -> None:
        """Newest spoken command per Echo from the Alexa voice history (the text is never logged)."""
        from alexapy import AlexaAPI
        # The voice history needs an anti-CSRF token from an Amazon page; alexapy sends None as a header when that
        # page gives none (TypeError 'Cannot serialize non-str key None'). Get it here, and wait a minute when
        # Amazon gives none; the next try still covers the last 10 minutes, so no command is lost.
        now = time.time()
        if now < getattr(self, "csrf_retry", 0):
            return
        made = getattr(self.login, "csrf_token_created_at", 0) or 0
        if not getattr(self.login, "csrf_token", None) or now - made > 23 * 3600:
            if not await self.login.get_csrf_token():
                self.csrf_retry = now + 60
                log.warning("[echo] voice history: Amazon gave no CSRF token, next try in 1 min")
                return
        start = int((time.time() - (600 if self.last_ts else 86400)) * 1000)
        recs = await AlexaAPI.get_customer_history_records(self.login, start_time=start, max_record_size=20)
        if not recs:
            return
        newest: dict[str, tuple[int, str]] = {}
        for r in recs:
            if not isinstance(r, dict) or not AlexaAPI._is_usable_history_activity(r):
                continue
            try:
                ts = int(float(r.get("creationTimestamp") or 0))
            except (TypeError, ValueError):
                continue
            serial = str(r["deviceSerialNumber"])
            if ts > newest.get(serial, (self.last_ts.get(serial, 0), ""))[0]:
                newest[serial] = (ts, str((r.get("description") or {}).get("summary") or ""))
        for serial, (ts, text) in newest.items():
            self.last_ts[serial] = ts
            if serial in self.devs:
                self._set(serial, {"lastCommand": " ".join(text.split())[:250], "lastCommandTime": echo_iso(ts)})
                log.info("[echo] %s: voice command (%d chars)", self.devs[serial].get("accountName") or serial,
                         len(text))

    async def _fetch_status(self) -> None:
        """Do not disturb, bluetooth, alarms/timers and what is playing (a few requests for all Echos)."""
        from alexapy import AlexaAPI
        dnd = echo_dnd_from(await AlexaAPI.get_dnd_state(self.login))
        self.bt = echo_bluetooth_from(await AlexaAPI.get_bluetooth(self.login)) or self.bt
        notes = await AlexaAPI.get_notifications(self.login)
        alarms = echo_alarms_from(notes, time.time()) if notes is not None else None
        for serial in list(self.devs):
            st: dict[str, Any] = {}
            if serial in dnd:
                st["dnd"] = "on" if dnd[serial] else "off"
            if serial in self.bt:
                st["bluetooth"] = self.bt[serial]["connected"] or "none"
            if alarms is not None:
                a = alarms.get(serial, {})
                st["nextAlarm"], st["timer"] = a.get("nextAlarm", "none"), a.get("timer", "none")
            if st:
                self._set(serial, st)
        for serial in list(self.devs):
            await self._fetch_player(serial)
        if not getattr(self, "locales_logged", False):
            # the language of each Echo (a skill only answers on Echos with one of its languages); once per start
            self.locales_logged = True
            try:
                from alexapy.helpers import get_json_value
                r = await AlexaAPI._static_request("get", self.login, "/api/device-preferences")
                js, *_ = await get_json_value(r, None, dict)
                loc = {str(p.get("deviceSerialNumber")): p.get("locale") for p in (js or {}).get("devicePreferences") or []
                       if isinstance(p, dict)}
                log.info("[echo] languages: %s", ", ".join("%s %s" % ((self.devs.get(s) or {}).get("accountName") or s[-4:], l)
                                                          for s, l in sorted(loc.items()) if s in self.devs))
            except Exception as ex:  # noqa: BLE001
                log.info("[echo] languages: %s", safe_err(ex))

    async def _fetch_player(self, serial: str) -> None:
        from alexapy import AlexaAPI
        d = self.devs.get(serial)
        if d is None:
            return
        try:
            js = await AlexaAPI(EchoDevice(d), self.login).get_state()
        except Exception:  # noqa: BLE001
            return
        if js is None:
            return
        st: dict[str, Any] = dict(echo_player_from(js))
        v = (((js or {}).get("playerInfo") or {}).get("volume") or {}).get("volume")
        if v is not None:
            self.volume[serial] = echo_volume(v)
            st["volume"] = self.volume[serial]
        self._set(serial, st)

    async def _on_push(self, msg: Any) -> None:
        for cmd, pl in echo_push_parse(msg):
            serial = echo_push_serial(pl)
            if cmd == "PUSH_VOLUME_CHANGE" and serial and pl.get("volumeSetting") is not None:
                self.volume[serial] = echo_volume(pl["volumeSetting"])
                self._set(serial, {"volume": self.volume[serial]})
            elif cmd == "PUSH_DOPPLER_CONNECTION_CHANGE" and serial in self.devs:
                self.devs[serial]["online"] = pl.get("dopplerConnectionState") == "ONLINE"
                self._set(serial, {})
            elif cmd in ("PUSH_AUDIO_PLAYER_STATE", "PUSH_MEDIA_CHANGE", "PUSH_MEDIA_QUEUE_CHANGE") and serial:
                self.player_due.add(serial)
            elif cmd in ("PUSH_BLUETOOTH_STATE_CHANGE", "PUSH_NOTIFICATION_CHANGE"):
                self.status_wake.set()
            elif cmd not in ECHO_PUSH_KNOWN:
                # find out whether Amazon pushes sensor changes (motion): each new kind is logged once (name and the
                # payload's keys only), and one that looks like a smart home change reads the sensors right away
                seen = self.__dict__.setdefault("push_seen", set())
                if cmd not in seen and len(seen) < 50:
                    seen.add(cmd)
                    log.info("[echo] push %s (keys %s)", str(cmd)[:60], sorted(pl)[:12] if isinstance(pl, dict) else "-")
                if any(w in str(cmd).upper() for w in ("SMART_HOME", "SMARTHOME", "ENDPOINT", "SENSOR", "MOTION",
                                                       "PRESENCE", "OCCUPANCY")):
                    self.sensor_wake.set()
            # a voice command arrives as activity; Amazon does not always send that one, so other pushes also
            # trigger a (cheap) history check
            if cmd != "PUSH_MEDIA_PROGRESS_CHANGE":
                self.hist_wake.set()

    async def _history_loop(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self.hist_wake.wait(), timeout=echo_history_wait(self.push_ok))
                await asyncio.sleep(2)  # the record shows up in the history shortly after the push
            except asyncio.TimeoutError:
                pass
            self.hist_wake.clear()
            if self.login is None:
                continue
            try:
                await self._fetch_history()
                for serial in list(self.player_due):
                    self.player_due.discard(serial)
                    await self._fetch_player(serial)
            except Exception as ex:  # noqa: BLE001
                if echo_too_many(ex):
                    log.info("[echo] Amazon says too many requests: voice history paused for %d min", ECHO_LIMIT_PAUSE // 60)
                    await asyncio.sleep(ECHO_LIMIT_PAUSE)
                    self.hist_wake.clear()
                else:
                    log.debug("[echo] history: %s", safe_err(ex))

    async def _status_loop(self) -> None:
        while True:
            if self.login is not None:
                try:
                    await self._fetch_status()
                except Exception as ex:  # noqa: BLE001
                    log.info("[echo] status: %s", safe_err(ex))
            self.status_wake.clear()
            try:
                await asyncio.wait_for(self.status_wake.wait(), timeout=300)
                await asyncio.sleep(2)
            except asyncio.TimeoutError:
                pass

    async def _fetch_sensors(self) -> None:
        """Built-in temperature sensors (Echo 4th gen, Dot 5th gen and newer). The list every 6 hours, values each run."""
        if time.time() - self.sensors_at > 6 * 3600:
            apps = await self._appliances()
            self.temp_ids, kinds = echo_sensors_from(apps)
            self.sensors_at = time.time()
            for serial, k in kinds.items():
                d = self.devs.get(serial) or {}
                log.info("[echo] sensors %s: %s", d.get("accountName") or serial[-4:], ", ".join(k) or "none")
            log.info("[echo] temperature sensor in %d Echo(s)", len(self.temp_ids))
            if not self.temp_ids:  # what Alexa does report (types and makers only, no names or ids)
                seen: dict[str, int] = {}
                for a in apps if isinstance(apps, list) else []:
                    if isinstance(a, dict):
                        k = "%s/%s/%s" % (a.get("manufacturerName"), ",".join(map(str, a.get("applianceTypes") or [])),
                                          "dms" if a.get("alexaDeviceIdentifierList") else "-")
                        seen[k] = seen.get(k, 0) + 1
                log.info("[echo] %d appliance(s): %s", len(apps or []), "; ".join("%s x%d" % kv for kv in sorted(seen.items()))[:1500])
        if not self.temp_ids:
            return
        # GraphQL getEndpointFeatures (Alexa app identity); for temperature the phoenix state call (website identity)
        # when that fails
        vals: dict[str, dict[str, Any]] = {}
        eps = {e: getattr(self, "endpoint_ids", {}).get(e) for e in self.temp_ids.values()}
        if all(eps.values()):
            status, js, body = await self._alexa_json("post", "/nexus/v1/graphql", {
                "operationName": "getEndpointFeatures", "query": ECHO_GQL_TEMPS,
                "variables": {"endpointIds": list(eps.values())}})
            # Alexa never updates the motion state it reports here (presence only drives its own routines), so
            # only the temperature is used; presence comes through Alexa routines and virtual switches
            by_ep = {ep: {k: v for k, v in d.items() if k != "motion"} for ep, d in echo_gql_values(js).items()}
            by_ep = {ep: d for ep, d in by_ep.items() if d}
            vals = {e: by_ep[ep] for e, ep in eps.items() if ep in by_ep}
            if not getattr(self, "features_logged", False):
                self.features_logged = True
                log.info("[echo] features: %s", ", ".join(echo_gql_features(js))[:1200])
            if not vals and not getattr(self, "gql_temp_logged", False):
                self.gql_temp_logged = True
                err = js.get("errors") if isinstance(js, dict) else None
                log.info("[echo] sensors (graphql): HTTP %s, none (%s%s)", status,
                         sorted(js)[:6] if isinstance(js, dict) else repr(body[:60]),
                         ", error " + str((err or [{}])[0].get("message"))[:160] if isinstance(err, list) else "")
        if all(eps.values()) and not getattr(self, "motion_probed", False):
            # is motion detection on (Alexa app setting)? Logged once per Echo
            self.motion_probed = True
            q = ("query getEndpointFeatures($endpointIds: [String]!) { listEndpoints(listEndpointsInput: { latencyTolerance:"
                 " LOW, endpointIds: $endpointIds, includeHouseholdDevices: true }) { endpoints { endpointId: id features {"
                 " name properties { __typename ... on EnablementState { enablementStateValue }"
                 " ... on DetectionState { detectionStateValue timeOfSample timeOfLastChange } } } } } }")
            try:
                status, js, body = await self._alexa_json("post", "/nexus/v1/graphql", {
                    "operationName": "getEndpointFeatures", "query": q, "variables": {"endpointIds": list(eps.values())}})
                names = {ep: (self.devs.get(sr) or {}).get("accountName") or sr[-4:]
                         for sr, e in self.temp_ids.items() for ep in [eps.get(e)] if ep}
                rows = ((((js or {}).get("data") or {}).get("listEndpoints") or {}).get("endpoints") or []) if isinstance(js, dict) else []
                for row in rows:
                    for f in row.get("features") or []:
                        if f.get("name") == "motionSensor":
                            log.info("[echo] motion %s: %s", names.get(row.get("endpointId"), "?"), "; ".join(
                                json.dumps({k: v for k, v in p.items() if k != "__typename"}) for p in f.get("properties") or []
                                if p.get("__typename") in ("EnablementState", "DetectionState"))[:300])
                err = js.get("errors") if isinstance(js, dict) else None
                if err:
                    log.info("[echo] motion probe: %s", str((err or [{}])[0].get("message"))[:200])
            except Exception as ex:  # noqa: BLE001
                log.info("[echo] motion probe: %s", safe_err(ex))
        if not vals:
            from alexapy import AlexaAPI
            js = await AlexaAPI.get_entity_state(self.login, entity_ids=list(self.temp_ids.values()))
            vals = {e: {"temperature": t} for e, t in echo_temps_from(js).items()}
        if vals and not getattr(self, "temp_logged", False):
            self.temp_logged = True
            log.info("[echo] sensor values for %d Echo(s): %s", len(vals),
                     ", ".join(sorted({k for v in vals.values() for k in v})))
        self.has_motion = any("motion" in v for v in vals.values())
        for serial, eid in self.temp_ids.items():
            if eid in vals:
                self._set(serial, vals[eid])

    # Amazon answers the smart home GraphQL and state calls only to the Alexa app's identity (403 with the website
    # one); the same user agent as alexapy 1.38+ (RequestProfile.WEB_API).
    ALEXA_APP_UA = "AppleWebKit PitanguiBridge/2.2.785556.0-[HARDWARE=iPhone19_7][SOFTWARE=27.2.1][DEVICE=iPhone]"

    async def _alexa_json(self, method: str, path: str, data: Any = None) -> tuple[int, Any, str]:
        lg = self.login
        hdr = lg._headers.copy()
        csrf = next((c.value for c in lg.session.cookie_jar if c.key == "csrf"), None)
        if csrf and "csrf" not in hdr:
            hdr["csrf"] = csrf
        hdr.update({"User-Agent": self.ALEXA_APP_UA, "Accept": "application/json",
                    "Content-Type": "application/json; charset=utf-8"})
        async with getattr(lg.session, method)("https://alexa." + lg.url + path, json=data, headers=hdr,
                                               ssl=lg._ssl, timeout=aiohttp.ClientTimeout(total=30)) as r:
            body = await r.text()
        try:
            return r.status, json.loads(body), body
        except ValueError:
            return r.status, None, body

    async def _appliances(self) -> list[dict[str, Any]]:
        """Alexa's smart home appliances (GraphQL; the older phoenix list when that gives none)."""
        for how, method, path, data in (("graphql", "post", "/nexus/v1/graphql", {"query": ECHO_GQL_ENDPOINTS}),
                                        ("phoenix", "get", "/api/phoenix", None)):
            try:
                status, js, body = await self._alexa_json(method, path, data)
                apps = echo_appliances_in(js)
                if apps:
                    self.endpoint_ids = echo_endpoint_ids(js)
                    return apps
                err = js.get("errors") if isinstance(js, dict) else None
                log.info("[echo] %s: HTTP %s, no appliances (%s%s)", how, status,
                         sorted(js)[:8] if isinstance(js, dict) else repr(body[:60]),
                         ", error " + str((err or [{}])[0].get("message"))[:160] if isinstance(err, list) else "")
            except Exception as ex:  # noqa: BLE001
                log.info("[echo] %s: %s", how, safe_err(ex))
        return []

    async def _sensor_loop(self) -> None:
        while True:
            if self.login is not None and self.devs:
                try:
                    await self._fetch_sensors()
                except Exception as ex:  # noqa: BLE001
                    log.info("[echo] sensors: %s", safe_err(ex))
            # motion every 30 s (one request for all Echos), otherwise every 5 minutes
            self.sensor_wake.clear()
            try:
                await asyncio.wait_for(self.sensor_wake.wait(), timeout=30 if getattr(self, "has_motion", False) else 300)
                await asyncio.sleep(1)
            except asyncio.TimeoutError:
                pass

    async def _push_loop(self) -> None:
        """Live events from Amazon (volume, playing, voice activity); without it the history is checked every 15 s."""
        from alexapy import HTTP2EchoClient
        while True:
            if self.login is None:
                await asyncio.sleep(30)
                continue
            closed = asyncio.Event()

            async def on_open() -> None:
                self.push_ok = True
                log.info("[echo] live events connected")

            async def on_close() -> None:
                self.push_ok = False
                closed.set()

            async def on_error(err: str) -> None:
                self.push_ok = False
                log.info("[echo] live events: %s", str(err)[:100])
                closed.set()

            try:
                client = HTTP2EchoClient(self.login, self._on_push, on_open, on_close, on_error)
                await client.async_run()
                await closed.wait()
            except Exception as ex:  # noqa: BLE001
                log.info("[echo] live events unavailable: %s", safe_err(ex))
            self.push_ok = False
            await asyncio.sleep(60)

    def _start_background(self) -> None:
        if not self.bg:
            self.bg = [asyncio.create_task(self._history_loop()), asyncio.create_task(self._status_loop()),
                       asyncio.create_task(self._push_loop()), asyncio.create_task(self._sensor_loop())]

    async def _fetch_volumes(self) -> None:
        """Current speaker volume of every Echo (one request for all devices)."""
        from alexapy import AlexaAPI
        from alexapy.helpers import get_json_value
        try:
            r = await AlexaAPI._static_request("get", self.login, "/api/devices/deviceType/dsn/audio/v1/allDeviceVolumes")
            js, *_ = await get_json_value(r, None, dict)
            self.volume.update(echo_volumes_from(js))
        except Exception as e:  # noqa: BLE001
            log.info("[echo] volumes not available: %s", type(e).__name__)

    async def _fetch_player_volumes(self) -> None:
        """Fallback per device: the volume in the player state (for Echos missing from allDeviceVolumes)."""
        from alexapy import AlexaAPI
        for serial, d in self.devs.items():
            if serial in self.volume:
                continue
            try:
                st = await AlexaAPI(EchoDevice(d), self.login).get_state()
                v = (((st or {}).get("playerInfo") or {}).get("volume") or {}).get("volume")
                if v is not None:
                    self.volume[serial] = echo_volume(v)
            except Exception:  # noqa: BLE001
                continue

    def _command(self, serial: str):
        async def handler(cmd: str, value: Any) -> None:
            from alexapy import AlexaAPI
            if cmd == "refresh":
                self.wake.set()
                return
            d = self.devs.get(serial)
            if d is None or self.login is None:
                raise RuntimeError("Echo not available yet")
            api = AlexaAPI(EchoDevice(d), self.login)
            if cmd == "speak":
                await api.send_tts(echo_text(value), queue_delay=0)
            elif cmd == "announce":
                await api.send_announcement(echo_text(value), method="all", title="SmartThings",
                                            targets=[serial], queue_delay=0)
            elif cmd == "command":  # anything you can say to Alexa, e.g. "play Radio 538"
                await api.run_custom(echo_text(value))
            elif cmd in ("volume", "volumeUp", "volumeDown"):
                cur = self.volume.get(serial, 30)
                v = echo_volume(value if cmd == "volume" else cur + (10 if cmd == "volumeUp" else -10))
                await api.set_volume(v / 100, queue_delay=0)
                self.volume[serial] = v
                REG.upsert("echo-" + serial, "echo", d.get("accountName") or "Echo", {"volume": v},
                           bool(d.get("online", True)))
            elif cmd == "stop":
                await api.stop(queue_delay=0)
                self.player_due.add(serial)
                self.hist_wake.set()
            elif cmd in ("play", "pause", "next", "previous"):
                await getattr(api, cmd)()
                self.player_due.add(serial)
                self.hist_wake.set()
            elif cmd == "routine":
                await api.run_routine(echo_text(value), queue_delay=0)
            elif cmd == "skill":
                await api.run_skill(echo_text(value))
            elif cmd == "dnd":
                on = str(value).lower() in ("on", "true", "1")
                await api.set_dnd_state(on)
                self._set(serial, {"dnd": "on" if on else "off"})
            elif cmd == "music":
                provider, phrase = echo_music(value)
                if provider:
                    await api.play_music(provider, phrase, queue_delay=0)
                else:
                    await api.run_custom("play " + phrase)
                self.player_due.add(serial)
                self.hist_wake.set()
            elif cmd == "sound":
                name = echo_text(value, 80)
                sid = ECHO_SOUNDS.get(name.lower(), name)
                if not sid.startswith("amzn_sfx_"):
                    raise ValueError("unknown sound")
                await api.play_sound(sid, queue_delay=0)
            elif cmd == "push":  # notification in the Alexa app on the phone
                await api.send_mobilepush(echo_text(value), title="SmartThings", queue_delay=0)
            elif cmd == "bluetooth":
                want = str(value or "").strip()
                if want.lower() in ("", "off", "none", "disconnect"):
                    await api.disconnect_bluetooth()
                else:
                    paired = (self.bt.get(serial) or {}).get("paired") or {}
                    mac = next((a for n, a in paired.items() if n.lower() == want.lower()), None)
                    mac = mac or next((a for a in paired.values() if str(a).lower() == want.lower()), None)
                    if not mac:
                        raise ValueError("bluetooth device not paired with this Echo")
                    await api.set_bluetooth(mac)
                self.status_wake.set()
            else:
                raise ValueError(f"unsupported command {cmd}")
            # the text itself can be personal: only its length goes into the log
            log.info("[echo] %s: %s%s", d.get("accountName") or serial, cmd,
                     f" ({len(str(value))} chars)" if cmd in ("speak", "announce", "command", "routine", "music",
                                                              "push", "skill", "bluetooth") else
                     ("" if value is None else f" {value}"))
        return handler

    async def run(self) -> None:
        if not echo_configured(self.a):
            log.info("[echo] not configured (optional: Amazon Echo speak, announce, volume)")
            return
        while True:
            try:
                if self.login is None:
                    await self._connect()
                await self._fetch()
                self._start_background()
            except PermissionError as ex:
                ECHO["error"] = str(ex)
                log.error("[echo] %s", ex)
                REG.set_online("echo-", False)
                return
            except Exception as ex:  # noqa: BLE001
                ECHO["error"] = safe_err(ex)[:200]
                log.warning("[echo] update failed: %s", safe_err(ex))
                self.login = None
                await asyncio.sleep(120)
                continue
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=self.REFRESH)
            except asyncio.TimeoutError:
                pass


# ---------------------------------------------------------------- VELUX ACTIVE departure mode (lock / unlock)
# The windows themselves are controlled locally over HomeKit by the VELUX driver on the hub. The departure mode
# (away = all windows and blinds blocked) only exists in the VELUX/Netatmo cloud. Locking is a plain command,
# unlocking must be signed with a key that the gateway hands out locally (port 25050) after its button is pressed.
# Protocol as documented by ha-velux-active (github.com/Niek/ha-velux-active, MIT).

VELUX_NETATMO = "https://api.netatmo.com/"
VELUX_SYNC = "https://app.velux-active.com/syncapi/v1/"
VELUX_CLIENT = {"client_id": "5931426da127d981e76bdd3f", "client_secret": "6ae2d89d15e767ae5c56b456b452d319"}
VELUX_APP_VERSION = "791302006"
VELUX_PAIR: dict[str, Any] = {"state": None, "error": None, "start": None}

# --- HomeKit pair-setup SRP helper ------------------------------------------------------------------------
# SRP-6a (RFC 5054 3072-bit group, SHA-512) with the HomeKit conventions, same as srp.lua in the Edge drivers.
SRP_N = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B"
    "302B0A6DF25F14374FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7EDEE386BFB5A899FA5AE9F24117C4B1FE6"
    "49286651ECE45B3DC2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB9ED529077096966D"
    "670C354E4ABC9804F1746C08CA18217C32905E462E36CE3BE39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF695581718"
    "3995497CEA956AE515D2261898FA051015728E5A8AAAC42DAD33170D04507A33A85521ABDF1CBA64ECFB850458DBEF0A8AEA71575D060C7D"
    "B3970F85A6E1E4C7ABF5AE8CDB0933D71E8C94E04A25619DCEE3D2261AD2EE6BF12FFA06D98A0864D87602733EC86A64521F2B18177B200C"
    "BBE117577A615D6C770988C0BAD946E208E24FA074E5AB3143DB5BFCE0FD108E4B82D120A93AD2CAFFFFFFFFFFFFFFFF", 16)
SRP_G = 5
_SRP_LAST = {"t": 0.0}


def srp_homekit_client(salt: bytes, b_pub: bytes, pin: str) -> tuple[bytes, bytes, bytes]:
    """Client side of HomeKit pair-setup M3: returns (A, M1 proof, session key K)."""
    def h(*parts: bytes) -> bytes:
        return hashlib.sha512(b"".join(parts)).digest()

    def pad(v: int) -> bytes:
        return v.to_bytes(384, "big")

    n_bytes = pad(SRP_N)
    big_b = int.from_bytes(b_pub, "big")
    if big_b % SRP_N == 0:
        raise ValueError("invalid accessory key")
    k = int.from_bytes(h(n_bytes, pad(SRP_G)), "big")
    x = int.from_bytes(h(salt, h(b"Pair-Setup:" + pin.encode())), "big")
    a = int.from_bytes(secrets.token_bytes(32), "big")
    big_a = pow(SRP_G, a, SRP_N)
    u = int.from_bytes(h(pad(big_a), pad(big_b)), "big")
    if u == 0:
        raise ValueError("invalid accessory key")
    base = (big_b - k * pow(SRP_G, x, SRP_N)) % SRP_N
    key = h(pad(pow(base, a + u * x, SRP_N)))
    group = bytes(p ^ q for p, q in zip(h(n_bytes), h(bytes([SRP_G]))))
    proof = h(group, h(b"Pair-Setup"), salt, pad(big_a), pad(big_b), key)
    return pad(big_a), proof, key


def srp_box_key(token: str, direction: str) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return HKDF(algorithm=hashes.SHA512(), length=32, salt=b"stbridge-srp",
                info=direction.encode()).derive(token.encode())


# --- LAN API authentication -------------------------------------------------------------------------
# After pairing, every request from the hub carries an HMAC-SHA512 signature made with a shared token
# (X-Stbridge-Time, X-Stbridge-Sig) and every answer is signed back. The token itself never crosses the
# LAN again after pairing, a replayed request is refused, and a device pretending to be the bridge cannot
# produce a valid answer. Until a hub is paired the API is closed: only /stbridge/info and /stbridge/pair answer.
# Pairing: the hub asks while "Pair" is open, the setup page shows the asking address and the token only goes to
# the address you press Allow for (no race: another device on the LAN cannot grab the token first).
PAIRING: dict[str, Any] = {"until": 0.0, "asked": {}, "allowed": None, "last_ip": None}
PAIR_WINDOW = 300          # seconds the "Pair" button keeps pairing open
SIG_MAX_AGE = 300          # seconds a signed request stays valid (hub and pc clocks use NTP)
_SEEN_SIGS: dict[str, float] = {}


def api_token(cfg: dict[str, Any] | None = None) -> str:
    """The shared secret for hub requests; created on first use and kept in config.json."""
    cfg = cfg if cfg is not None else load_config()
    tok = cfg.get("api_token")
    if not tok:
        tok = cfg["api_token"] = secrets.token_hex(32)
        save_config(cfg)
    return tok


def api_paired(cfg: dict[str, Any] | None = None) -> bool:
    cfg = cfg if cfg is not None else load_config()
    return bool(cfg.get("api_paired") and cfg.get("api_token"))


def sign(token: str, msg: bytes | str) -> str:
    return hmac.new(token.encode(), msg if isinstance(msg, bytes) else msg.encode(), hashlib.sha512).hexdigest()


def request_message(method: str, path: str, ts: str, body: bytes) -> bytes:
    return f"{method}\n{path}\n{ts}\n".encode() + body


def check_request_sig(token: str, method: str, path: str, ts: str, sig: str, body: bytes,
                      now: float | None = None) -> str | None:
    """None when the signature is valid and fresh, else the reason."""
    now = time.time() if now is None else now
    try:
        age = abs(now - float(ts))
    except (TypeError, ValueError):
        return "bad time"
    if age > SIG_MAX_AGE:
        return "request too old (check the clock)"
    sig = str(sig).lower()  # one spelling for the check and the replay list (else upper case replays a request)
    if not hmac.compare_digest(sign(token, request_message(method, path, ts, body)), sig):
        return "bad signature"
    for k in [k for k, t in _SEEN_SIGS.items() if now - t > SIG_MAX_AGE * 2]:
        del _SEEN_SIGS[k]
    if sig in _SEEN_SIGS:
        return "replayed request"
    _SEEN_SIGS[sig] = now
    return None


def safe_err(ex: BaseException) -> str:
    """An exception as text for logs and HTTP answers, without query strings (a websocket error carries the URL,
    and the Samsung TV token is in that URL) and without anything that looks like a token."""
    s = str(ex)
    s = re.sub(r"\?[^\s'\"]*", "", s)                          # query strings
    s = re.sub(r"(?i)(token|key|secret|password)=\S+", r"\1=...", s)
    return s[:300]


def velux_configured(v: dict[str, Any]) -> bool:
    return bool(v.get("username") and v.get("password"))


def velux_sign(hash_sign_key: str, message: str) -> str:
    """HMAC-SHA512 with the gateway key (base64), url-safe base64 like the VELUX app."""
    import hashlib
    import hmac
    raw = hash_sign_key.strip().replace("-", "+").replace("_", "/")
    key = base64.b64decode(raw + "=" * (-len(raw) % 4))
    digest = hmac.new(key, message.encode(), hashlib.sha512).digest()
    return base64.b64encode(digest).decode().replace("+", "-").replace("/", "_")


def velux_scenario_hash(hash_sign_key: str, scenario: str, ts: int, nonce: int, gateway: str) -> str:
    return velux_sign(hash_sign_key, f"scenario{scenario}{ts}{nonce}{gateway}")


def velux_retrieve_key(host: str, timeout: float = 180.0, port: int = 25050) -> tuple[str, str]:
    """Wait for the gateway's pairing listener (after its button is pressed) and fetch a signing key.
    Returns (sign_key_id, hash_sign_key), both url-safe base64. Blocking: run it in a thread."""
    import hashlib
    import struct
    from cryptography.hazmat.primitives.asymmetric import x25519
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives import serialization

    PING, PONG, CLOSE, SECURE = 0x0000, 0x0001, 0x0008, 0x0200
    ECDH_REQ, ECDH_RESP = 0x0201, 0x0202
    NONCE_REQ, NONCE_RESP, CHAL_REQ, CHAL_RESP, KEY_REQ, KEY_RESP = 0x020A, 0x020B, 0x020C, 0x020D, 0x020E, 0x020F

    def frame(t: int, payload: bytes = b"") -> bytes:
        return struct.pack("<HH", t, len(payload)) + payload

    def bump(n: bytearray) -> None:
        for i in range(11, 3, -1):
            if n[i] < 0xFF:
                n[i] += 1
                return
            n[i] = 0
        n[:] = bytes(12)

    def attempt() -> tuple[str, str]:
        s = socket.create_connection((host, port), timeout=10)
        s.settimeout(10)
        buf = bytearray()

        def recv() -> tuple[int, bytes]:
            while True:
                if len(buf) >= 4:
                    t, n = struct.unpack_from("<HH", buf)
                    if len(buf) >= 4 + n:
                        out = (t, bytes(buf[4:4 + n]))
                        del buf[:4 + n]
                        if t == PING:
                            s.sendall(frame(PONG))
                            continue
                        return out
                chunk = s.recv(4096)
                if not chunk:
                    raise ConnectionError("gateway closed the connection")
                buf.extend(chunk)

        try:
            s.sendall(frame(PING))
            if recv()[0] != PONG:
                raise ConnectionError("no pong")
            priv = x25519.X25519PrivateKey.generate()
            pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            s.sendall(frame(ECDH_REQ, b"\x01" + pub))
            t, gw_pub = recv()
            if t != ECDH_RESP:
                raise ConnectionError(f"unexpected frame {t:#06x}")
            if len(gw_pub) == 33 and gw_pub[0] in (0, 1):
                gw_pub = gw_pub[1:]
            shared = priv.exchange(x25519.X25519PublicKey.from_public_bytes(gw_pub))
            aead = ChaCha20Poly1305(hashlib.sha512(shared).digest()[:32])
            tx, rx = bytearray(12), bytearray(12)

            def send_secure(t: int, payload: bytes = b"") -> None:
                s.sendall(frame(SECURE, aead.encrypt(bytes(tx), frame(t, payload), None)))
                bump(tx)

            def recv_secure(want: int) -> bytes:
                t, p = recv()
                if t != SECURE:
                    raise ConnectionError(f"unexpected frame {t:#06x}")
                plain = aead.decrypt(bytes(rx), p, None)
                bump(rx)
                t, n = struct.unpack_from("<HH", plain)
                if t != want or len(plain) != 4 + n:
                    raise ConnectionError(f"unexpected secure frame {t:#06x}")
                return plain[4:]

            key_id = uuid.uuid4().bytes
            send_secure(KEY_REQ, b"\x00" + key_id)
            r = recv_secure(KEY_RESP)
            if not r or r[0] != 0 or len(r) != 33:
                raise PermissionError({1: "refused", 2: "bad key id", 3: "key table full"}.get(r[0] if r else -1,
                                                                                           "refused"))
            gw_key = r[1:]
            send_secure(NONCE_REQ, b"\x00")
            nonce = recv_secure(NONCE_RESP)
            send_secure(CHAL_REQ, key_id + hashlib.sha512(key_id + gw_key + nonce).digest())
            r = recv_secure(CHAL_RESP)
            if not r or r[0] != 0:
                raise PermissionError("gateway refused the key check")
            send_secure(CLOSE)
            return base64.urlsafe_b64encode(key_id).decode(), base64.urlsafe_b64encode(gw_key).decode()
        finally:
            s.close()

    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                pass
        except OSError:
            time.sleep(1)
            continue
        try:
            return attempt()
        except PermissionError:
            raise
        except Exception as ex:  # noqa: BLE001  (listener not ready yet: try again)
            last = ex
            time.sleep(1)
    raise TimeoutError(f"gateway did not open its pairing port ({last or 'button not pressed?'})")


class VeluxCloud:
    POLL = 60  # default, "poll_seconds" in config.json (setup page or SmartThings)

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.v = cfg.get("velux") or {}
        self.session = None
        self.wake = asyncio.Event()
        self.home: dict[str, Any] | None = None  # {"id", "timezone", "gateway", "name"}
        self.last_ts, self.last_nonce = 0, -1
        self.fast = 0  # fast polls left after a command

    # -- auth
    async def _tokens(self, data: dict[str, str]) -> None:
        body = {**VELUX_CLIENT, "app_version": VELUX_APP_VERSION, **data}
        async with self.session.post(VELUX_NETATMO + "oauth2/token", data=body) as r:
            raw = await r.json(content_type=None)
        if r.status >= 400 or "access_token" not in (raw or {}):
            err = (raw or {}).get("error") if isinstance(raw, dict) else None
            if r.status in (400, 401, 403) or err == "invalid_grant":
                raise PermissionError(f"login refused ({err or r.status})")
            raise RuntimeError(f"token request failed: HTTP {r.status}")
        t = {"access_token": raw["access_token"], "refresh_token": raw.get("refresh_token"),
             "expires_at": int(time.time()) + int(raw.get("expires_in") or raw.get("expire_in") or 3600)}
        self.v["tokens"] = t
        cfg = load_config()
        cfg.setdefault("velux", {})["tokens"] = t
        save_config(cfg)

    async def _access(self) -> str:
        t = self.v.get("tokens") or {}
        if t.get("access_token") and time.time() < t.get("expires_at", 0) - 60:
            return t["access_token"]
        if t.get("refresh_token"):
            try:
                await self._tokens({"grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
                return self.v["tokens"]["access_token"]
            except PermissionError:
                log.info("[velux] refresh token refused, logging in again")
        await self._tokens({"grant_type": "password", "username": self.v["username"], "password": self.v["password"],
                            "scope": "velux_scopes", "user_prefix": "velux"})
        return self.v["tokens"]["access_token"]

    async def _post(self, url: str, data: dict | None = None, body: dict | None = None) -> dict[str, Any]:
        for again in (True, False):
            headers = {"Authorization": "Bearer " + await self._access()}
            kw = {"json": body} if body is not None else {"data": data or {}}
            async with self.session.post(url, headers=headers, **kw) as r:
                text = await r.text()
            if r.status in (401, 403) and again:
                self.v.setdefault("tokens", {})["expires_at"] = 0  # token revoked: refresh once
                continue
            try:
                raw = json.loads(text) if text.strip() else {}
            except ValueError:
                raw = {"raw": text[:200]}
            if r.status >= 400:
                raise RuntimeError(f"HTTP {r.status}: {str(raw)[:200]}")
            errors = (raw.get("body") or {}).get("errors") if isinstance(raw.get("body"), dict) else None
            if errors:
                raise RuntimeError(f"VELUX refused: {errors}")
            return raw
        raise RuntimeError("unauthorized")

    # -- state
    async def _discover(self) -> None:
        raw = await self._post(VELUX_NETATMO + "api/homesdata")
        for h in (raw.get("body") or {}).get("homes") or []:
            gws = [m for m in h.get("modules") or [] if m.get("type") == "NXG"]
            if gws:
                gw = gws[0]
                self.home = {"id": h["id"], "timezone": h.get("timezone") or "Europe/Amsterdam",
                             "gateway": gw["id"], "name": gw.get("name") or h.get("name") or "VELUX"}
                log.info("[velux] home %s, gateway %s", h.get("name"), gw["id"])
                return
        raise RuntimeError("no VELUX gateway on this account")

    async def _refresh(self) -> None:
        if not self.home:
            await self._discover()
        raw = await self._post(VELUX_NETATMO + "api/homestatus", data={"home_id": self.home["id"]})
        mods = ((raw.get("body") or {}).get("home") or {}).get("modules") or []
        gw = next((m for m in mods if m.get("id") == self.home["gateway"]), None)
        if gw is None:
            REG.set_online("velux-", False)
            raise RuntimeError("gateway not in homestatus (offline?)")
        cfg = load_config().get("velux") or {}
        state = {"locked": bool(gw.get("locked")), "locking": bool(gw.get("locking")), "busy": bool(gw.get("busy")),
                 "canUnlock": bool(cfg.get("hash_sign_key") and cfg.get("sign_key_id")),
                 "pairing": VELUX_PAIR["state"]}
        REG.upsert("velux-" + self.home["gateway"], "velux_lock", "VELUX departure mode", state, True, self._command())
        if "is_raining" in gw:  # the gateway's rain sensor as its own device
            REG.upsert("velux-rain-" + self.home["gateway"], "rain", "VELUX rain sensor",
                       {"raining": bool(gw.get("is_raining"))}, True, self._refresh_only())
        log.debug("[velux] locked %s, raining %s", state["locked"], gw.get("is_raining"))

    async def _scenario(self, modules: list[dict]) -> None:
        payload = {"app_type": "app_velux", "app_version": VELUX_APP_VERSION,
                   "home": {"id": self.home["id"], "timezone": self.home["timezone"], "modules": modules}}
        await self._post(VELUX_SYNC + "setstate", body=payload)

    def _refresh_only(self):
        async def handler(cmd: str, value: Any) -> None:
            if cmd != "refresh":
                raise ValueError(f"unsupported command {cmd}")
            self.wake.set()
        return handler

    def _command(self):
        async def handler(cmd: str, value: Any) -> None:
            if cmd == "settings":  # from the SmartThings device settings
                sec = poll_seconds((value or {}).get("poll_seconds"), int(self.v.get("poll_seconds") or 60))
                self.v["poll_seconds"] = sec
                save_poll_seconds("velux", sec)
                log.info("[velux] settings from SmartThings: every %s s", sec)
                return
            if cmd == "refresh":
                self.wake.set()
                return
            if cmd == "lock":
                await self._scenario([{"id": self.home["gateway"], "scenario": "away"}])
            elif cmd == "unlock":
                cfg = load_config().get("velux") or {}
                key, key_id = cfg.get("hash_sign_key"), cfg.get("sign_key_id")
                if not (key and key_id):
                    raise PermissionError("unlock needs the gateway key: press 'Pair gateway' on the setup page")
                if cfg.get("sign_key_gateway") and cfg["sign_key_gateway"] != self.home["gateway"]:
                    raise PermissionError("key belongs to another gateway: pair again")
                now = int(time.time())
                ts, nonce = (self.last_ts, self.last_nonce + 1) if now <= self.last_ts else (now, 0)
                self.last_ts, self.last_nonce = ts, nonce
                await self._scenario([{"id": self.home["gateway"], "nonce": nonce, "sign_key_id": key_id,
                                       "scenario": "home", "timestamp": ts,
                                       "hash_scenario": velux_scenario_hash(key, "home", ts, nonce,
                                                                            self.home["gateway"])}])
            else:
                raise ValueError(f"unsupported command {cmd}")
            log.info("[velux] %s sent", cmd)
            self.fast = 4  # the gateway applies it with a delay
            self.wake.set()
        return handler

    async def pair(self, host: str) -> None:
        """Ask the cloud to put the gateway in key mode, then fetch the key locally once its button is pressed."""
        VELUX_PAIR.update(state="waiting", error=None, start=int(time.time()))
        try:
            if not self.home:
                await self._discover()
            await self._post(VELUX_NETATMO + "api/setstate", body={
                "home": {"id": self.home["id"], "modules": [{"id": self.home["gateway"], "retrieve_key": True}]}})
            log.info("[velux] gateway in key mode: press the button on the gateway now")
            VELUX_PAIR["state"] = "press"
            key_id, key = await asyncio.to_thread(velux_retrieve_key, host)
            cfg = load_config()
            v = cfg.setdefault("velux", {})
            v.update(sign_key_id=key_id, hash_sign_key=key, sign_key_gateway=self.home["gateway"], gateway_ip=host)
            save_config(cfg)
            VELUX_PAIR.update(state="done", error=None)
            log.info("[velux] gateway paired, unlocking is possible now")
            self.wake.set()
        except Exception as ex:  # noqa: BLE001
            VELUX_PAIR.update(state="failed", error=str(ex)[:200])
            log.warning("[velux] pairing failed: %s", ex)

    async def run(self) -> None:
        if not velux_configured(self.v):
            log.info("[velux] not configured (optional: VELUX departure mode lock/unlock)")
            return
        import aiohttp
        VELUX["source"] = self
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            self.session = session
            while True:
                try:
                    await self._refresh()
                except PermissionError as ex:
                    log.error("[velux] %s. Not retrying; fix it on the setup page", ex)
                    VELUX["error"] = str(ex)
                    REG.set_online("velux-", False)
                    return
                except Exception as ex:  # noqa: BLE001
                    log.warning("[velux] update failed: %s", ex)
                    self.home = None if "no VELUX gateway" in str(ex) else self.home
                self.wake.clear()
                wait = 5 if self.fast > 0 else int(self.v.get("poll_seconds") or self.POLL)
                self.fast = max(0, self.fast - 1)
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass


VELUX: dict[str, Any] = {"source": None, "error": None}


# ---------------------------------------------------------------- Buienradar (rain radar forecast, NL and BE)
# Two hours ahead in 5 minute steps for a point. For a radius the bridge also reads points on a ring around it
# (and a half ring) and takes the heaviest rain per time step. Data: Buienradar (gpsgadget raintext).

BUIENRADAR_URL = "https://gpsgadget.buienradar.nl/data/raintext"
RAIN_THRESHOLD = 0.1  # mm/h counts as rain


PDOK_URL = "https://api.pdok.nl/bzk/locatieserver/search/v3_1/free"  # Dutch addresses (Kadaster, free)
OPENMETEO_URL = "https://api.open-meteo.com/v1/forecast"  # worldwide, 15 minute steps (CC BY 4.0, no key)
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"  # addresses worldwide (OpenStreetMap, ODbL)
RAIN_PROVIDERS = ("auto", "buienradar", "openmeteo")
HUMID_POLL = 3600  # dew point forecast: the weather models are updated hourly
WIND_POLL = 900    # wind now: Open-Meteo "current" values change every 15 minutes


def wind_summary(data: Any) -> dict[str, Any]:
    """Open-Meteo current wind (km/h, 10 m) -> windSpeed, windGust (km/h) and windDirection (degrees)."""
    cur = (data or {}).get("current") or {}
    out: dict[str, Any] = {}
    for src, key in (("wind_speed_10m", "windSpeed"), ("wind_gusts_10m", "windGust"), ("wind_direction_10m", "windDirection")):
        v = cur.get(src)
        if isinstance(v, (int, float)):
            out[key] = round(float(v), 1) if key != "windDirection" else int(round(v)) % 360
    return out
HUMID_HOURS = 48   # default look-ahead for the highest dew point


def humid_summary(data: Any, hours: int = HUMID_HOURS, now: dt.datetime | None = None) -> dict[str, Any]:
    """Open-Meteo hourly + current dew point -> dew point now and the highest one in the next `hours` hours."""
    now = now or dt.datetime.now(dt.timezone.utc)
    h = (data or {}).get("hourly") or {}
    rows = []
    for t, dew in zip(h.get("time") or [], h.get("dew_point_2m") or []):
        start = dt.datetime.fromisoformat(t).replace(tzinfo=dt.timezone.utc)
        if dew is None or start + dt.timedelta(hours=1) <= now:  # hour is over
            continue
        rows.append((start, float(dew)))
        if len(rows) >= hours:
            break
    if not rows:
        return {}
    cur = (data or {}).get("current") or {}
    dnow = float(cur["dew_point_2m"]) if cur.get("dew_point_2m") is not None else rows[0][1]
    at, dmax = max(rows, key=lambda r: r[1])
    when = at.astimezone().strftime("%a %H:%M")  # bridge pc local time
    out = {"dewPointNow": round(dnow, 1), "dewPointMax": round(max(dmax, dnow), 1), "dewPointMaxAt": at.isoformat(),
           "humidHours": hours,
           "humidSummary": f"Dew point now {dnow:.1f} C, highest {dmax:.1f} C ({when}) in the next {hours} h"}
    if cur.get("relative_humidity_2m") is not None:
        out["humidityNow"] = cur["relative_humidity_2m"]
    if cur.get("temperature_2m") is not None:
        out["temperatureNow"] = cur["temperature_2m"]
    return out


def in_benelux(lat: float, lon: float) -> bool:
    """Area of the Buienradar radar forecast (the Netherlands, Belgium and a margin)."""
    return 49.4 <= lat <= 53.7 and 2.5 <= lon <= 7.3


def rain_provider(b: dict[str, Any]) -> str:
    p = b.get("provider") or "auto"
    if p == "auto":
        return "buienradar" if buienradar_configured(b) and in_benelux(float(b["lat"]), float(b["lon"])) else "openmeteo"
    return p


def buienradar_enabled(b: dict[str, Any]) -> bool:
    return bool(b.get("enabled")) or b.get("lat") is not None


def buienradar_configured(b: dict[str, Any]) -> bool:
    return b.get("lat") is not None and b.get("lon") is not None


def normalize_postcode(pc: Any) -> str | None:
    import re
    t = re.sub(r"\s+", "", str(pc or "")).upper()
    return t if re.fullmatch(r"\d{4}[A-Z]{2}", t) else None


def house_number(n: Any) -> int | None:
    import re
    m = re.match(r"\s*(\d+)", str(n or ""))
    return int(m.group(1)) if m else None


def parse_location(text: Any) -> tuple[float, float] | None:
    """'52.35, 5.62' or '52.35 5.62' -> (52.35, 5.62); None when not a valid location."""
    import re
    nums = re.findall(r"-?\d+(?:[.,]\d+)?", str(text or ""))
    if len(nums) != 2:
        return None
    lat, lon = (float(n.replace(",", ".")) for n in nums)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


def buienradar_settings(v: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Validated settings from the device or the setup page. Keys in v: postcode + housenumber (NL), address (any
    country, free text), location ('lat, lon', wins over both), radius_m (0..25000), threshold (mm/h), provider
    (auto, buienradar, openmeteo). Missing keys keep the current value; empty text clears it. lat/lon are filled in
    later from the postcode or the address."""
    out = {k: current.get(k) for k in ("postcode", "housenumber", "address", "location", "lat", "lon", "place")}
    out["provider"] = current.get("provider", "auto")
    if "address" in v:
        out["address"] = str(v.get("address") or "").strip()[:200] or None
    if v.get("provider") in RAIN_PROVIDERS:
        out["provider"] = v["provider"]
    out["radius_m"] = current.get("radius_m", int(float(current.get("radius_km") or 0) * 1000))
    out["threshold"] = current.get("threshold", RAIN_THRESHOLD)
    out["humid_hours"] = current.get("humid_hours", HUMID_HOURS)
    if "postcode" in v:
        out["postcode"] = normalize_postcode(v.get("postcode"))
    if "housenumber" in v:
        out["housenumber"] = house_number(v.get("housenumber"))
    if "location" in v:
        loc = parse_location(v.get("location"))
        out["location"] = f"{loc[0]}, {loc[1]}" if loc else None
    for key, lo, hi, cast in (("radius_m", 0, 25000, int), ("threshold", 0.05, 5.0, float), ("humid_hours", 6, 72, int)):
        try:
            if v.get(key) not in (None, ""):
                out[key] = max(lo, min(hi, cast(float(str(v[key]).replace(",", ".")))))
        except ValueError:
            pass
    loc = parse_location(out["location"]) if out["location"] else None
    if loc:
        out["lat"], out["lon"], out["place"] = round(loc[0], 4), round(loc[1], 4), out["location"]
    elif (not ((out["postcode"] and out["housenumber"]) or out["address"]) or current.get("location")
          or (out["postcode"], out["housenumber"], out["address"])
          != (current.get("postcode"), current.get("housenumber"), current.get("address"))):
        out["lat"] = out["lon"] = out["place"] = None  # look the address up again
    return out


async def geocode_address(session, address: str) -> tuple[float, float, str] | None:
    """Free text address anywhere -> (lat, lon, name) via OpenStreetMap Nominatim (once per address change)."""
    async with session.get(NOMINATIM_URL, params={"q": address, "format": "jsonv2", "limit": "1"},
                           headers={"User-Agent": f"stoeckie-bridge/{VERSION} (SmartThings Edge bridge)"}) as r:
        if r.status != 200:
            raise RuntimeError(f"Nominatim HTTP {r.status}")
        data = await r.json(content_type=None)
    if not data:
        return None
    d = data[0]
    return round(float(d["lat"]), 5), round(float(d["lon"]), 5), str(d.get("display_name") or address)[:120]


def parse_openmeteo(data: Any, now: dt.datetime | None = None) -> list[list[float]]:
    """Open-Meteo minutely_15 precipitation (mm per 15 min, one or more locations) -> mm/h per 5 minutes from now."""
    now = now or dt.datetime.now(dt.timezone.utc)
    out = []
    for loc in data if isinstance(data, list) else [data]:
        m = (loc or {}).get("minutely_15") or {}
        times, rain = m.get("time") or [], m.get("precipitation") or []
        rates: list[float] = []
        for t, mm in zip(times, rain):
            start = dt.datetime.fromisoformat(t).replace(tzinfo=dt.timezone.utc)
            for k in range(3):
                if start + dt.timedelta(minutes=5 * (k + 1)) > now:  # skip 5 minute steps that are over
                    rates.append(round(float(mm or 0) * 4, 2))
        out.append(rates[:24])
    return out


async def geocode_nl(session, postcode: str, number: int) -> tuple[float, float, str] | None:
    """Dutch postcode + house number -> (lat, lon, address) via the PDOK Locatieserver."""
    params = [("q", "*"), ("fq", f"postcode:{postcode}"), ("fq", f"huisnummer:{number}"), ("fq", "type:adres"),
              ("rows", "1"), ("fl", "weergavenaam,centroide_ll")]
    async with session.get(PDOK_URL, params=params) as r:
        if r.status != 200:
            raise RuntimeError(f"PDOK HTTP {r.status}")
        data = await r.json(content_type=None)
    docs = (data.get("response") or {}).get("docs") or []
    if not docs:
        return None
    import re
    m = re.match(r"POINT\(([-\d.]+) ([-\d.]+)\)", docs[0].get("centroide_ll") or "")
    if not m:
        return None
    return round(float(m.group(2)), 5), round(float(m.group(1)), 5), docs[0].get("weergavenaam") or postcode


def rain_points(lat: float, lon: float, radius_m: float) -> list[tuple[float, float]]:
    """Center plus rings at the radius (and half of it): 8 directions each, rounded like Buienradar (2 decimals)."""
    import math
    pts = [(round(lat, 2), round(lon, 2))]
    radius_km = radius_m / 1000
    rings = [radius_km] + ([radius_km / 2] if radius_km >= 3 else []) if radius_km > 0 else []
    for r in rings:
        for k in range(8):
            a = math.radians(45 * k)
            dlat = r * math.cos(a) / 111.32
            dlon = r * math.sin(a) / (111.32 * math.cos(math.radians(lat)))
            p = (round(lat + dlat, 2), round(lon + dlon, 2))
            if p not in pts:
                pts.append(p)
    return pts


def parse_raintext(text: str) -> list[float]:
    """Buienradar raintext ('077|10:35' per line) -> mm/h per 5 minutes."""
    out = []
    for line in text.splitlines():
        v = line.split("|")[0].strip()
        if not v.isdigit():
            continue
        n = int(v)
        out.append(0.0 if n == 0 else round(10 ** ((n - 109) / 32), 2))
    return out


def rain_summary(rates: list[float], threshold: float = RAIN_THRESHOLD, lang: str = "en") -> dict[str, Any]:
    """Now, minutes until rain, how long it rains, intensity class and a short summary (English)."""
    if not rates:
        return {}
    wet = [r >= threshold for r in rates]
    horizon = len(rates) * 5
    now = rates[0]
    if wet[0]:
        until = 0
        start = 0
    else:
        start = next((i for i, w in enumerate(wet) if w), None)
        until = 999 if start is None else start * 5
    lasts = 0
    if start is not None:
        end = next((i for i in range(start, len(wet)) if not wet[i]), len(wet))
        lasts = (end - start) * 5
    peak = max(rates[start:start + lasts // 5] or [0]) if start is not None else 0.0
    total = round(sum(rates) / 12, 1)  # mm in the next two hours

    def level(r: float) -> str:
        if r < threshold:
            return "none"
        if r < 2.5:
            return "light"
        if r < 10:
            return "moderate"
        if r < 50:
            return "heavy"
        return "violent"
    intensity = level(now)
    if intensity == "none" and until <= 15:
        intensity = "possiblePrecipitation"
    more = "+" if start is not None and start * 5 + lasts >= horizon else ""
    # Always English: device texts are not translated by the SmartThings app, so one language for everyone.
    if wet[0]:
        text = f"Raining now ({now:g} mm/h), {lasts}{more} more min"
    elif start is not None:
        text = f"Rain in {until} min, for {lasts}{more} min, up to {peak:g} mm/h"
    else:
        text = f"Dry, no rain expected ({horizon // 60} h)"
    return {"raining": bool(wet[0]), "rainRate": round(now, 2), "minutesUntilRain": until, "minutesOfRain": lasts,
            "peakRate": round(peak, 2), "totalMm": total, "intensity": intensity, "summary": text,
            "horizonMinutes": horizon}


class Buienradar:
    POLL = 300  # Buienradar refreshes every 5 minutes

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.b = cfg.get("buienradar") or {}
        self.session = None
        self.wake = asyncio.Event()
        self.error: str | None = None
        self.humid: dict[str, Any] = {}
        self.humid_key: tuple | None = None
        self.humid_next = 0.0  # next dew point forecast fetch (time.time())
        self.humid_ok = 0.0    # last good fetch
        self.wind: dict[str, Any] = {}
        self.wind_key: tuple | None = None
        self.wind_next = 0.0
        self.wind_ok = 0.0

    async def _fetch_humid(self, lat: float, lon: float, hours: int) -> dict[str, Any]:
        """Dew point forecast for one point (Open-Meteo, hourly; in NL the KNMI model)."""
        params = {"latitude": f"{lat:.4f}", "longitude": f"{lon:.4f}", "timezone": "UTC",
                  "hourly": "dew_point_2m", "current": "dew_point_2m,temperature_2m,relative_humidity_2m",
                  "forecast_hours": str(hours + 1)}
        async with self.session.get(OPENMETEO_URL, params=params,
                                    headers={"User-Agent": f"stoeckie-bridge/{VERSION}"}) as r:
            if r.status != 200:
                raise RuntimeError(f"Open-Meteo HTTP {r.status}")
            return humid_summary(await r.json(content_type=None), hours)

    async def _humid_state(self, lat: float, lon: float) -> dict[str, Any]:
        """Hourly; a failure never stops the rain radar (the last values stay up to 3 hours)."""
        hours = int(self.b.get("humid_hours") or HUMID_HOURS)
        key = (round(lat, 4), round(lon, 4), hours)
        now = time.time()
        if key != self.humid_key or now >= self.humid_next:
            try:
                self.humid = await self._fetch_humid(lat, lon, hours)
                self.humid_key, self.humid_ok, self.humid_next = key, now, now + HUMID_POLL
                log.info("[buienradar] %s", self.humid.get("humidSummary", "no dew point forecast"))
            except Exception as ex:  # noqa: BLE001
                log.warning("[buienradar] dew point forecast failed: %s", ex)
                self.humid_next = now + 600
                if now - self.humid_ok > 3 * HUMID_POLL:
                    self.humid = {}
        return self.humid

    async def _wind_state(self, lat: float, lon: float) -> dict[str, Any]:
        """Wind now (Open-Meteo, km/h), every 15 minutes; a failure never stops the rain radar."""
        key = (round(lat, 4), round(lon, 4))
        now = time.time()
        if key != self.wind_key or now >= self.wind_next:
            params = {"latitude": f"{lat:.4f}", "longitude": f"{lon:.4f}", "timezone": "UTC", "wind_speed_unit": "kmh",
                      "current": "wind_speed_10m,wind_gusts_10m,wind_direction_10m"}
            try:
                async with self.session.get(OPENMETEO_URL, params=params,
                                            headers={"User-Agent": f"stoeckie-bridge/{VERSION}"}) as r:
                    if r.status != 200:
                        raise RuntimeError(f"Open-Meteo HTTP {r.status}")
                    self.wind = wind_summary(await r.json(content_type=None))
                self.wind_key, self.wind_ok, self.wind_next = key, now, now + WIND_POLL
            except Exception as ex:  # noqa: BLE001
                log.warning("[buienradar] wind failed: %s", ex)
                self.wind_next = now + 300
                if now - self.wind_ok > 4 * WIND_POLL:
                    self.wind = {}
        return self.wind

    async def _fetch(self, lat: float, lon: float) -> list[float]:
        async with self.session.get(BUIENRADAR_URL, params={"lat": f"{lat:.2f}", "lon": f"{lon:.2f}"},
                                    headers={"User-Agent": "stoeckie-bridge (SmartThings)"}) as r:
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}")
            return parse_raintext(await r.text())

    async def _fetch_openmeteo(self, pts: list[tuple[float, float]]) -> list[list[float]]:
        """All points in one request (Open-Meteo accepts lists of coordinates)."""
        params = {"latitude": ",".join(f"{p[0]:.4f}" for p in pts), "longitude": ",".join(f"{p[1]:.4f}" for p in pts),
                  "minutely_15": "precipitation", "forecast_minutely_15": "9", "timezone": "UTC"}
        async with self.session.get(OPENMETEO_URL, params=params,
                                    headers={"User-Agent": f"stoeckie-bridge/{VERSION}"}) as r:
            if r.status != 200:
                raise RuntimeError(f"Open-Meteo HTTP {r.status}")
            return parse_openmeteo(await r.json(content_type=None))

    def _settings_state(self) -> dict[str, Any]:
        b = self.b
        return {"postcode": b.get("postcode"), "housenumber": b.get("housenumber"), "address": b.get("address"),
                "place": b.get("place"),
                "lat": b.get("lat"), "lon": b.get("lon"), "radiusM": b.get("radius_m", 0),
                "threshold": b.get("threshold", RAIN_THRESHOLD), "humidHours": b.get("humid_hours", HUMID_HOURS)}

    async def _locate(self) -> None:
        """Postcode + house number (NL) or an address (anywhere) -> lat/lon (once, stored in config.json)."""
        b = self.b
        if buienradar_configured(b):
            return
        if b.get("postcode") and b.get("housenumber"):
            found = await geocode_nl(self.session, b["postcode"], int(b["housenumber"]))
            what = f"{b['postcode']} {b['housenumber']}"
        elif b.get("address"):
            found = await geocode_address(self.session, b["address"])
            what = b["address"]
        else:
            return
        if not found:
            self.error = f"Address not found: {what}"
            return
        b["lat"], b["lon"], b["place"] = found
        cfg = load_config()
        cfg.setdefault("buienradar", {}).update({k: b[k] for k in ("lat", "lon", "place")})
        save_config(cfg)
        log.info("[buienradar] location from the address: %s", b["place"])

    async def _refresh(self) -> None:
        self.error = None
        await self._locate()
        if not buienradar_configured(self.b):
            summary = self.error or "No location: enter your address or coordinates in the device settings"
            REG.upsert("buienradar", "rainradar", "Buienradar", {"summary": summary, **self._settings_state()}, True,
                       self._command())
            return
        lat, lon = float(self.b["lat"]), float(self.b["lon"])
        radius = float(self.b.get("radius_m") or 0)
        pts = rain_points(lat, lon, radius)
        provider = rain_provider(self.b)
        if provider == "openmeteo":
            series = [s for s in await self._fetch_openmeteo(pts) if s]
        else:
            sem = asyncio.Semaphore(4)

            async def one(p):
                async with sem:
                    return await self._fetch(*p)
            series = [s for s in await asyncio.gather(*(one(p) for p in pts), return_exceptions=True)
                      if isinstance(s, list) and s]
        if not series:
            raise RuntimeError(f"no data from {provider}")
        n = min(len(s) for s in series)
        rates = [max(s[i] for s in series) for i in range(n)]  # heaviest rain anywhere in the radius
        state = rain_summary(rates, float(self.b.get("threshold") or RAIN_THRESHOLD))
        state.update(points=len(series), provider=provider, **self._settings_state())
        state.update(await self._humid_state(lat, lon))
        state.update(await self._wind_state(lat, lon))
        name = "Buienradar" if provider == "buienradar" else "Rain radar"
        REG.upsert("buienradar", "rainradar", name, state, True, self._command())
        log.info("[buienradar] %s (%d point(s), radius %g m)", state["summary"], len(series), radius)

    def apply_settings(self, v: dict[str, Any]) -> bool:
        """Store new settings; True when something changed (then the location is looked up again)."""
        cfg = load_config()
        cur = cfg.setdefault("buienradar", {})
        new = buienradar_settings(v, cur)
        changed = any(cur.get(k) != new.get(k) for k in new)
        if changed:
            cur.update(new)
            cur["enabled"] = True
            cur.pop("radius_km", None)
            save_config(cfg)
            self.b = dict(cur)
            log.info("[buienradar] settings changed: radius %s m, from %s mm/h", new.get("radius_m"), new.get("threshold"))
        return changed

    def _command(self):
        async def handler(cmd: str, value: Any) -> None:
            if cmd == "refresh":
                self.wake.set()
                return
            if cmd == "settings":  # from the SmartThings device settings
                if self.apply_settings(value if isinstance(value, dict) else {}):
                    self.wake.set()
                return
            raise ValueError(f"unsupported command {cmd}")
        return handler

    async def run(self) -> None:
        if not buienradar_enabled(self.b):
            log.info("[buienradar] off (optional: switch it on in the Stoeckie Bridge device or on the setup page)")
            return
        if "radius_m" not in self.b and self.b.get("radius_km") is not None:
            self.b["radius_m"] = int(float(self.b["radius_km"]) * 1000)
        import aiohttp
        BUIENRADAR["source"] = self
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            self.session = session
            while True:
                try:
                    await self._refresh()
                except Exception as ex:  # noqa: BLE001
                    log.warning("[buienradar] update failed: %s", ex)
                    REG.set_online("buienradar", False)
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=self.POLL)
                except asyncio.TimeoutError:
                    pass


BUIENRADAR: dict[str, Any] = {"source": None}


# ---------------------------------------------------------------- Home Connect (Bosch / Siemens / Neff / Gaggenau), local

HC_DIR = DATA / "homeconnect"
HC_TYPES = {"Dishwasher": "dishwasher", "Oven": "oven", "Washer": "washer", "Dryer": "hcdryer",
            "WasherDryer": "washer", "CoffeeMaker": "coffee", "Refrigerator": "fridge", "FridgeFreezer": "fridge"}
HC_OPERATION = {"Inactive": "inactive", "Ready": "ready", "DelayedStart": "delayedStart", "Run": "run",
                "Pause": "pause", "ActionRequired": "actionRequired", "Finished": "finished", "Error": "error",
                "Aborting": "aborting"}
# Home Connect program name -> key of the SmartThings capability silvervalley08660.applianceProgram (labels EN/NL in
# tools/presentation/gen_homeconnect.py). Programs not listed here are not offered in SmartThings.
_HC_DW = "Dishcare.Dishwasher.Program."
_HC_OV = "Cooking.Oven.Program."
HC_PROGRAMS = {
    _HC_DW + "Eco50": "eco50", _HC_DW + "Auto1": "auto1", _HC_DW + "Auto2": "auto2", _HC_DW + "Auto3": "auto3",
    _HC_DW + "Intensiv70": "intensive70", _HC_DW + "Intensiv45": "intensive45", _HC_DW + "Quick45": "quick45",
    _HC_DW + "Quick65": "quick65", _HC_DW + "Super60": "super60", _HC_DW + "Glas40": "glass40",
    _HC_DW + "NightWash": "night", _HC_DW + "MachineCare": "machineCare", _HC_DW + "PreRinse": "preRinse",
    "BSH.Common.Program.Favorite.001": "favorite",
    _HC_OV + "HeatingMode.HotAir": "hotAir", _HC_OV + "HeatingMode.HotAirEco": "hotAirEco",
    _HC_OV + "HeatingMode.TopBottomHeating": "topBottom", _HC_OV + "HeatingMode.TopBottomHeatingEco": "topBottomEco",
    _HC_OV + "HeatingMode.HotAirGrilling": "hotAirGrill", _HC_OV + "HeatingMode.PizzaSetting": "pizza",
    _HC_OV + "HeatingMode.SlowCook": "slowCook", _HC_OV + "HeatingMode.BottomHeating": "bottomHeat",
    _HC_OV + "HeatingMode.KeepWarm": "keepWarm", _HC_OV + "HeatingMode.PreheatOvenware": "preheatOvenware",
    _HC_OV + "HeatingMode.FrozenHeatupSpecial": "frozenFood", _HC_OV + "HeatingMode.GrillLargeArea": "grillLarge",
    _HC_OV + "HeatingMode.GrillSmallArea": "grillSmall", _HC_OV + "HeatingMode.SabbathProgramme": "sabbath",
    _HC_OV + "MicroCombiModes.HotAir": "microHotAir", _HC_OV + "MicroCombiModes.TopBottomHeating": "microTopBottom",
    _HC_OV + "MicroCombiModes.HotAirGrilling": "microHotAirGrill",
    _HC_OV + "MicroCombiModes.GrillLargeArea": "microGrillLarge",
    _HC_OV + "MicroCombiModes.GrillSmallArea": "microGrillSmall",
    _HC_OV + "Microwave.90Watt": "micro90", _HC_OV + "Microwave.180Watt": "micro180",
    _HC_OV + "Microwave.360Watt": "micro360", _HC_OV + "Microwave.600Watt": "micro600",
    _HC_OV + "Microwave.900Watt": "micro900", _HC_OV + "Microwave.Max": "microMax",
    _HC_OV + "Cleaning.Drying": "drying",
}
HC_PROGRAM_NAME = {v: k for k, v in HC_PROGRAMS.items()}
HC_DEFAULT = {"dishwasher": {"program": "eco50"}, "oven": {"program": "hotAir", "setpoint": 180, "duration": 0}}
HC_SETPOINT = "Cooking.Oven.Option.SetpointTemperature"


HC_KEY_VALUES = (("status", "BSH.Common.Status.OperationState"), ("settings", "BSH.Common.Setting.PowerState"))


class HcReported:
    """When may the first state of an appliance be shown?

    The library fills values from the appliance description before the appliance has said anything (the Siemens
    oven: power "On"), and a value that is still unknown reads as "off, inactive". A state built right after the
    bridge starts is therefore not the state of the appliance: SmartThings showed the oven as on for some seconds
    and a running appliance as ready or stopped, so "done" routines fired at every bridge start.

    The appliance has reported once the library has read all its values (it calls the connection callback only
    after that) and the power or operation state really came in. An appliance without those two values, or one
    that stays silent for `limit` polls after connecting, is shown with what there is."""

    def __init__(self, app, limit: int) -> None:
        self.connected = False      # the connection callback has said "connected" at least once
        self.real = False           # power or operation state received from the appliance itself
        self.limit = limit
        self.waited = 0
        self.has_key = False
        for group, name in HC_KEY_VALUES:
            entity = (getattr(app, group, None) or {}).get(name)
            register = getattr(entity, "register_callback", None)
            if callable(register):
                register(self._on_value)
                self.has_key = True

    async def _on_value(self, _entity) -> None:
        self.real = True

    def ready(self) -> bool:
        """True when a state may be built. Call once per poll: it counts the polls spent waiting."""
        if not self.connected:
            return False
        if self.real or not self.has_key:
            return True
        self.waited += 1
        return self.waited > self.limit


def hc_delay_left(app, op: Any) -> float | None:
    """Seconds until a delayed start begins, else None. Uses StartInRelative; when the appliance does not count
    that value down itself, the moment it was first seen is the anchor."""
    if str(op or "") != "DelayedStart":
        try:
            app.__dict__.pop("_stb_delay", None)
        except Exception:  # noqa: BLE001
            pass
        return None
    v = _hc_val(app.options, "BSH.Common.Option.StartInRelative")
    if not isinstance(v, (int, float)) or v <= 0:
        return None
    now = time.monotonic()
    seen = getattr(app, "_stb_delay", None)
    if not seen or seen[0] != v:
        seen = (v, now)
        try:
            app._stb_delay = seen
        except Exception:  # noqa: BLE001
            pass
    return max(0.0, float(v) - (now - seen[1]))


def hc_program_active(op: Any) -> bool:
    """True while a program runs, waits or is paused (operation state as the appliance reports it)."""
    return str(op or "") in ("Run", "DelayedStart", "Pause", "ActionRequired")
HC_DURATION = "BSH.Common.Option.Duration"


def homeconnect_profiles(folder: Path = HC_DIR) -> list[dict[str, Any]]:
    """Profiles from the Home Connect Profile Downloader ("Home Assistant - Home Connect Local" zips) in folder.
    Each: {haId, type, brand, model, connectionType, key, iv, xml: (description, feature mapping)}.
    The zips hold the appliance keys: they stay in this folder (same protection as config.json)."""
    import zipfile
    out = []
    if not folder.exists():
        return out
    for z in sorted(folder.glob("*.zip")):
        try:
            with zipfile.ZipFile(z) as zf:
                for n in zf.namelist():
                    if not n.endswith(".json"):
                        continue
                    info = json.loads(zf.read(n))
                    if not info.get("key") or not info.get("haId"):
                        continue
                    info["xml"] = (zf.read(info["deviceDescriptionFileName"]).decode("utf-8"),
                                   zf.read(info["featureMappingFileName"]).decode("utf-8"))
                    out.append(info)
        except Exception as ex:  # noqa: BLE001
            log.warning("[homeconnect] %s: not a usable profile (%s)", z.name, ex)
    return out


def hc_default_host(prof: dict[str, Any]) -> str:
    """mDNS name of an appliance: haId as is when it already starts with the brand, else brand-type-haId."""
    ha_id, brand = str(prof.get("haId")), str(prof.get("brand") or "")
    if brand and ha_id.upper().startswith(brand.upper() + "-"):
        return f"{ha_id}.local"
    return f"{brand}-{prof.get('type', '')}-{ha_id}.local".lower()


def homeconnect_configured(h: dict[str, Any] | None = None) -> bool:
    return any(HC_DIR.glob("*.zip")) if HC_DIR.exists() else False


def _hc_val(group: dict, name: str) -> Any:
    e = group.get(name)
    if e is None:
        return None
    try:
        return e.value
    except Exception:  # noqa: BLE001
        return None


def hc_programs(app) -> list[str]:
    """Keys of the programs this appliance offers that can be started (not "select only", like pyrolysis)."""
    out = []
    for name, prog in (getattr(app, "programs", None) or {}).items():
        key = HC_PROGRAMS.get(name)
        if not key or key in out:
            continue
        if str(getattr(prog, "execution", "selectandstart")).lower().endswith("selectonly"):
            continue
        if getattr(prog, "available", None) is False:
            continue
        out.append(key)
    return out


def _hc_prog_key(prog) -> str | None:
    try:
        return HC_PROGRAMS.get(prog.name) if prog else None
    except Exception:  # noqa: BLE001
        return None


def hc_start_options(prog, kind: str, sel: dict[str, Any]) -> dict[int, Any]:
    """Options for /ro/activeProgram: the writable options with a known value, plus (oven) the chosen temperature
    and, when set, the cooking time. Keyed by option uid, as the library sends them."""
    opts: dict[int, Any] = {}
    for o in getattr(prog, "_options", None) or []:
        name = getattr(o, "name", "")
        if kind == "oven":
            if name == HC_SETPOINT and sel.get("setpoint"):
                opts[o.uid] = int(sel["setpoint"])
            elif name == HC_DURATION and int(sel.get("duration") or 0) > 0:
                opts[o.uid] = int(sel["duration"]) * 60
            continue
        try:
            writable = str(getattr(o, "access", "")).lower() == "readwrite"
            val = o.value_shadow
        except Exception:  # noqa: BLE001
            continue
        if writable and val is not None and name != "BSH.Common.Option.StartInRelative":
            opts[o.uid] = val
    return opts


def hc_state(app, kind: str, sel: dict[str, Any] | None = None) -> dict[str, Any]:
    """Flatten a homeconnect_websocket HomeAppliance into what the Edge driver needs."""
    sel = sel or {}
    power = _hc_val(app.settings, "BSH.Common.Setting.PowerState")
    op = _hc_val(app.status, "BSH.Common.Status.OperationState")
    door = _hc_val(app.status, "BSH.Common.Status.DoorState")
    active = None
    try:
        ap = app.active_program
        active = ap.name if ap else None
    except Exception:  # noqa: BLE001
        active = None
    running = op in ("Run", "Pause", "DelayedStart", "ActionRequired")
    remaining = _hc_val(app.options, "BSH.Common.Option.RemainingProgramTime") if running else None
    progress = _hc_val(app.options, "BSH.Common.Option.ProgramProgress") if running else None
    # delayed start: the program has not begun, so the time left is the wait plus the program itself (without the
    # wait the completion time moved along with the clock until the program really started)
    wait = hc_delay_left(app, op)
    if wait is not None and isinstance(remaining, (int, float)):
        remaining = remaining + wait
    st = {
        "power": "on" if power == "On" else "off",
        "operation": HC_OPERATION.get(str(op), str(op).lower() if op else "inactive"),
        "door": str(door).lower() if door else None,                 # open closed locked
        "program": None,
        "remainingTime": int(remaining) if isinstance(remaining, (int, float)) else None,   # seconds
        "completionTime": _iso_in(float(remaining)) if isinstance(remaining, (int, float)) and running else None,
        "progress": int(progress) if isinstance(progress, (int, float)) else None,           # percent
        "remoteStartAllowed": bool(_hc_val(app.status, "BSH.Common.Status.RemoteControlStartAllowed")),
        "remoteControlActive": bool(_hc_val(app.status, "BSH.Common.Status.RemoteControlActive")),
    }
    # program: the running one, else the one selected on the appliance, else the one chosen in SmartThings
    key = HC_PROGRAMS.get(active) if active and running else None
    if not key:
        try:
            key = _hc_prog_key(app.selected_program)
        except Exception:  # noqa: BLE001
            key = None
    st["program"] = key or sel.get("program") or "none"
    st["programs"] = hc_programs(app)
    if kind == "oven":
        t = _hc_val(app.status, "Cooking.Oven.Status.CurrentCavityTemperature")
        sp = _hc_val(app.options, HC_SETPOINT)
        st["temperature"] = float(t) if isinstance(t, (int, float)) else None
        st["setpoint"] = float(sp) if isinstance(sp, (int, float)) and running else float(sel.get("setpoint") or 180)
        st["duration"] = int(sel.get("duration") or 0)    # minutes, 0 = no timer
    return st


class HomeConnect:
    """Home Connect appliances over their local websocket (library homeconnect-websocket, Python 3.13+).
    Keys and descriptions come from the Home Connect Profile Downloader zips in the homeconnect folder;
    the appliance address from config ("homeconnect": {"hosts": {haId: ip}}), homeconnect/hosts.json or the mDNS
    name (give the appliances a fixed IP in the router)."""

    POLL = 5
    FIRST_STATE_POLLS = 12      # once connected: wait at most a minute for the power or operation state

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.h = dict(cfg.get("homeconnect") or {})
        # appliance addresses: config "homeconnect.hosts", or hosts.json next to the profile zips
        hosts = dict(self.h.get("hosts") or {})
        try:
            hosts.update(json.loads((HC_DIR / "hosts.json").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        self.h["hosts"] = hosts
        self.apps: dict[str, Any] = {}
        self.kinds: dict[str, str] = {}
        self.wake: dict[str, asyncio.Event] = {}
        # program, oven temperature and cooking time chosen in SmartThings, per appliance (kept in config.json)
        self.sel: dict[str, dict[str, Any]] = {k: dict(v) for k, v in (self.h.get("selection") or {}).items()}

    def selection(self, ha_id: str) -> dict[str, Any]:
        cur = self.sel.setdefault(ha_id, {})
        for k, v in HC_DEFAULT.get(self.kinds.get(ha_id, ""), {}).items():
            cur.setdefault(k, v)
        return cur

    def _save_selection(self) -> None:
        cfg = load_config()
        cfg.setdefault("homeconnect", {})["selection"] = self.sel
        save_config(cfg)

    async def _start(self, ha_id: str, app, key: str | None) -> None:
        sel = self.selection(ha_id)
        op = _hc_val(app.status, "BSH.Common.Status.OperationState")
        if op == "Pause" and not key:
            c = app.commands.get("BSH.Common.Command.ResumeProgram")
            if c is not None:
                await c.execute(1)
                return
        if not _hc_val(app.status, "BSH.Common.Status.RemoteControlStartAllowed"):
            raise ValueError("remote start is not allowed: switch on Remote Start on the appliance first")
        if key:
            sel["program"] = key
        key = sel.get("program")
        prog = app.programs.get(HC_PROGRAM_NAME.get(key or "", "")) if key and key != "none" else None
        if prog is None:
            try:
                prog = app.selected_program
            except Exception:  # noqa: BLE001
                prog = None
        if prog is None:
            raise ValueError(f"program {key} not available on this appliance")
        opts = hc_start_options(prog, self.kinds.get(ha_id, ""), sel)
        await prog.start(opts, override_options=True)
        log.info("[homeconnect] %s start %s (%d options)", ha_id, _hc_prog_key(prog) or prog.name, len(opts))

    def _app_id(self) -> str:
        cfg = load_config()
        h = cfg.setdefault("homeconnect", {})
        if not h.get("app_id"):
            h["app_id"] = secrets.token_hex(8)
            save_config(cfg)
        return h["app_id"]

    def _command(self, ha_id: str):
        async def handler(cmd: str, value: Any) -> None:
            app = self.apps.get(ha_id)
            if app is None:
                raise ValueError("appliance not connected")
            if cmd == "refresh":
                return
            if cmd in ("on", "off"):
                e = app.settings.get("BSH.Common.Setting.PowerState")
                if e is None:
                    raise ValueError("no power setting")
                values = list((e.enum or {}).values())
                target = "On" if cmd == "on" else ("Off" if "Off" in values else "Standby")
                if cmd == "off" and hc_program_active(_hc_val(app.status, "BSH.Common.Status.OperationState")):
                    # an oven refuses Standby while it heats: stop the program first (what the app does)
                    c = app.commands.get("BSH.Common.Command.AbortProgram")
                    if c is not None:
                        try:
                            await c.execute(1)
                            await asyncio.sleep(2)
                        except Exception as ex:  # noqa: BLE001
                            log.info("[homeconnect] %s stop before off: %s", ha_id, safe_err(ex))
                await e.set_value(target)
            elif cmd == "program":
                key = str(value or "")
                if key not in HC_PROGRAM_NAME:
                    raise ValueError(f"unknown program {key}")
                self.selection(ha_id)["program"] = key
                self._save_selection()
                prog = app.programs.get(HC_PROGRAM_NAME[key])
                if prog is not None and _hc_val(app.status, "BSH.Common.Status.RemoteControlActive"):
                    try:  # also show it on the appliance; not possible on every appliance or in every state
                        await prog.select()
                    except Exception as ex:  # noqa: BLE001
                        log.debug("[homeconnect] %s select %s: %s", ha_id, key, ex)
            elif cmd == "setpoint":
                self.selection(ha_id)["setpoint"] = max(30, min(300, int(round(float(value)))))
                self._save_selection()
            elif cmd == "duration":
                self.selection(ha_id)["duration"] = max(0, min(1440, int(round(float(value)))))
                self._save_selection()
            elif cmd == "start":
                if value and str(value) not in HC_PROGRAM_NAME:
                    raise ValueError(f"unknown program {value}")
                await self._start(ha_id, app, str(value) if value else None)
                if value:
                    self._save_selection()
            elif cmd in ("stop", "pause", "resume"):
                name = {"stop": "BSH.Common.Command.AbortProgram", "pause": "BSH.Common.Command.PauseProgram",
                        "resume": "BSH.Common.Command.ResumeProgram"}[cmd]
                c = app.commands.get(name)
                if c is None:
                    raise ValueError(f"{cmd} not supported by this appliance")
                await c.execute(1)
            else:
                raise ValueError(f"unsupported command {cmd}")
            log.info("[homeconnect] %s %s %s", ha_id, cmd, "" if value is None else value)
            ev = self.wake.get(ha_id)
            if ev is not None:
                ev.set()
        return handler

    async def _run_one(self, prof: dict[str, Any], app_id: str, session) -> None:
        from homeconnect_websocket import HomeAppliance, parse_device_description
        ha_id = prof["haId"]
        kind = HC_TYPES.get(prof.get("type"), "appliance")
        self.kinds[ha_id] = kind
        wake = self.wake[ha_id] = asyncio.Event()
        dev_id = f"homeconnect-{ha_id}"
        name = f"{prof.get('brand', '').title()} {prof.get('type', 'Appliance')}".strip()
        host = (self.h.get("hosts") or {}).get(ha_id) or hc_default_host(prof)
        desc = parse_device_description(*prof["xml"])
        state = {"connected": False}

        async def on_conn(new_state) -> None:
            up = str(new_state).lower() == "connected"
            state["connected"] = up
            if up:      # the library calls this after it has read all values of the appliance
                first.connected = True
                wake.set()      # show the state now instead of at the next poll
            REG.set_online(dev_id, up)
            log.info("[homeconnect] %s (%s): %s", name, host, str(new_state).split(".")[-1].lower())

        app = HomeAppliance(desc, host, "Stoeckie Bridge", app_id, prof["key"], prof.get("iv") or None,
                            session=session, logger=log, reconect=True, connection_callback=on_conn)
        first = HcReported(app, self.FIRST_STATE_POLLS)
        # no state at all until the appliance reports (see HcReported): the driver emits nothing for an empty
        # state, while a state with only model and brand read as "off, stopped"
        info = {"model": prof.get("vib"), "brand": prof.get("brand")}
        REG.upsert(dev_id, kind, name, {}, online=False, handler=self._command(ha_id))
        while True:
            try:
                await app.connect()
                break
            except Exception as ex:  # noqa: BLE001
                log.warning("[homeconnect] %s (%s): connect failed: %s, retry in 60 s", name, host, ex)
                await asyncio.sleep(60)
        self.apps[ha_id] = app
        last = None
        while True:
            try:
                if last is None and not first.ready():
                    pass    # nothing from the appliance yet: say nothing instead of the description's values
                else:
                    if last is None and first.has_key and not first.real:
                        log.warning("[homeconnect] %s: connected, but no power or operation state received: "
                                    "showing what there is", name)
                    st = hc_state(app, kind, self.selection(ha_id))
                    if st != last:
                        REG.upsert(dev_id, kind, name, {**info, **st}, online=state["connected"])
                        last = st
                    else:
                        REG.set_online(dev_id, state["connected"])
            except Exception as ex:  # noqa: BLE001
                log.debug("[homeconnect] %s: state: %s", name, ex)
            try:  # next check after POLL seconds, or right after a command
                await asyncio.wait_for(wake.wait(), self.POLL)
                await asyncio.sleep(0.5)
            except asyncio.TimeoutError:
                pass
            wake.clear()

    async def run(self) -> None:
        profiles = homeconnect_profiles()
        if not profiles:
            return
        if sys.version_info < (3, 13):
            log.warning("[homeconnect] %d profile(s) found, but local Home Connect needs Python 3.13 or newer "
                        "(this is %d.%d): run the installer again", len(profiles), *sys.version_info[:2])
            return
        import aiohttp
        app_id = self._app_id()
        log.info("[homeconnect] %d appliance(s): %s", len(profiles),
                 ", ".join(f"{p.get('type')} {p.get('vib')} ({p.get('connectionType')})" for p in profiles))
        async with aiohttp.ClientSession() as session:
            await asyncio.gather(*(self._run_one(p, app_id, session) for p in profiles))


# ---------------------------------------------------------------- Samsung appliances (OCF over CoAP-DTLS), local

SS_DIR = DATA / "samsung"
# The client identity the factory ACL of compatible Samsung appliances grants access to (a public constant, see
# github.com/QuiteYellow/SmartThings-Local docs/certificates.md). The appliance checks only this UUID in the
# certificate subject; the key and the self-signed certificate are made here and never leave this folder.
SS_CLIENT_UUID = "ab0b0ac4-aae9-4958-a04d-8ec36fe1b2f9"
SS_PORTS = [5684] + list(range(49152, 49161))


def samsung_cert(folder: Path | None = None) -> tuple[Path, Path]:
    """Client certificate for local Samsung access (made once): RSA 2048, self-signed, UUID in OU, CN and SAN."""
    folder = folder or SS_DIR
    cert_p, key_p = folder / "client_fullchain.pem", folder / "client.key"
    if cert_p.exists() and key_p.exists():
        return cert_p, key_p
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    folder.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    u = SS_CLIENT_UUID
    name = x509.Name([x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, f"uuid:{u}"),
                      x509.NameAttribute(NameOID.COMMON_NAME, f"urn:uuid:{u}")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=True, content_commitment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                         crl_sign=False, encipher_only=False, decipher_only=False), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH, ExtendedKeyUsageOID.SERVER_AUTH]),
                           critical=False)
            .add_extension(x509.SubjectAlternativeName([
                x509.UniformResourceIdentifier(f"urn:uuid:{u}"), x509.UniformResourceIdentifier(f"uri:uuid:{u}"),
                x509.UniformResourceIdentifier(f"uuid:{u}"), x509.DNSName(u)]), critical=False)
            .sign(key, hashes.SHA256()))
    key_p.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                        serialization.NoEncryption()))
    cert_p.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_p, key_p


# Washer course codes per course table (from /st/washercourse/vs/0), from the localthings project
# (github.com/mbillow/localthings, MIT), confirmed there by reading back courses chosen on the machines.
SS_WASHER_COURSES = {
    "Table_00": {"01": "Normal", "55": "Whites", "57": "Self Clean+", "5b": "Cotton", "5c": "Extra Speed", "5d": "Super Eco Wash", "5e": "Delicates", "5f": "Baby Care", "60": "Outdoor", "61": "Dark Garment", "63": "Drum Clean", "64": "Rinse + Spin", "65": "Wool", "66": "Bedding", "67": "Synthetics", "68": "E Cotton", "6b": "Spin Only", "6c": "Denim", "70": "Heavy Duty", "71": "Bedding", "72": "Sanitize", "73": "Rinse + Spin", "74": "Active Wear", "75": "Delicates", "77": "Perm Press", "78": "Quick Wash", "91": "Self Clean", "94": "Towels", "9c": "Heavy Duty", "9d": "Rinse + Spin", "9e": "Perm Press", "9f": "Quick Wash", "a2": "Delicates", "a3": "Active Wear", "a5": "Bedding", "a9": "Sanitize", "aa": "Whites", "ab": "Eco Cold", "b1": "Self Clean+", "ba": "Drain/Spin", "d0": "Cotton", "d1": "E Cotton", "d2": "Synthetics", "d3": "Delicates", "d4": "Rinse + Spin", "d5": "Drum Clean", "d6": "Bedding", "d7": "Outdoor Care", "d8": "Wool", "da": "Super Eco Wash", "db": "Super Speed", "dc": "15' Quick Wash", "e4": "Anti Allergen"},
    "Table_02": {"01": "Normal", "02": "Extra Heavy Duty", "03": "Super Eco Wash", "04": "Quick Wash", "05": "Wool/Lingerie", "06": "Bedding", "07": "Outdoor", "08": "Rinse+Spin", "09": "Drum Clean", "0a": "Towels", "0b": "Boil Wash", "0c": "Baby Care", "0d": "Spin Only", "0e": "Cloudy Day", "0f": "Pure Wash", "10": "Spin Dry", "11": "Summer Bedding", "12": "Cottons", "13": "Black Cottons", "14": "Delicate Underwear", "15": "Activewear", "16": "Blouses", "17": "Downloaded", "18": "Soft Bubble", "19": "AI Wash", "1a": "Shirts", "1b": "Cotton", "1c": "Eco 40-60", "1d": "Super Speed", "1e": "15' Quick Wash", "1f": "Intense Cold", "20": "Hygiene Steam", "21": "Colors", "22": "Wool", "23": "Outdoor", "24": "Bedding", "25": "Synthetics", "26": "Delicates", "27": "Rinse+Spin", "28": "Drain/Spin", "29": "Drum Clean+", "2a": "Jeans", "2b": "AI Wash", "2d": "Silent Wash", "2e": "Baby Care", "2f": "Activewear", "30": "Cloudy Day", "32": "Shirts", "33": "Towels", "34": "Mixed", "35": "E Cotton", "36": "Wash+Dry", "37": "Air Wash", "38": "Cotton Dry", "39": "Synthetics Dry", "3a": "Drum Clean", "51": "Super Speed", "52": "Eco Cold", "53": "Heavy Duty", "54": "Towels", "55": "Activewear", "56": "Bedding", "57": "Delicates", "5a": "Steam Sanitize", "5b": "Small Load", "5e": "Rinse+Spin", "60": "Self Clean+", "64": "Steam Whites", "65": "Colors", "66": "Denim", "69": "AI Wash", "6a": "Wool", "6b": "Denim", "6c": "Blouses", "6d": "Delicates", "6e": "Active Wear", "6f": "Bedding", "70": "Towels", "71": "Quick Wash", "72": "Shirts", "73": "Sanitize", "74": "Drum Clean", "75": "Outdoor", "76": "Baby Care", "77": "Cottons", "78": "Rinse + Spin", "79": "Spin Only", "7c": "Whites", "7d": "Bedding/Waterproof", "7e": "Self-Clean", "7f": "Wool/Delicate", "85": "Steam Normal", "86": "Deep Wash", "87": "Download", "88": "Pet Care", "8b": "Quick Wash", "8c": "AI OptiWash", "8f": "Intense Cold", "96": "Less Microfiber", "a0": "15' Quick Wash", "b0": "Mixed Load", "58": "Wool", "5c": "Outdoor", "5d": "Power Rinse", "5f": "Spin Only", "63": "Power Steam", "67": "Steam Allergen", "68": "Steam Bulky"},
}
# Course label (above) -> key of the SmartThings capability silvervalley08660.applianceProgram (EN/NL labels in
# tools/presentation/gen_homeconnect.py). Courses without a key here are not offered in SmartThings.
SS_COURSE_KEY = {
    "Cotton": "cotton", "Cottons": "cotton", "E Cotton": "eCotton", "Eco 40-60": "eco4060",
    "Synthetics": "synthetics", "Delicates": "delicates", "Wool": "wool", "Bedding": "bedding",
    "Outdoor": "outdoor", "Outdoor Care": "outdoor", "Baby Care": "babyCare", "Anti Allergen": "antiAllergen",
    "15' Quick Wash": "quick15", "Quick Wash": "quickWash", "Super Speed": "superSpeed",
    "Super Eco Wash": "superEco", "Mixed Load": "mixed", "Mixed": "mixed", "Towels": "towels", "Denim": "denim",
    "Jeans": "denim", "Shirts": "shirts", "Active Wear": "activeWear", "Activewear": "activeWear",
    "Colors": "colors", "Whites": "whites", "AI Wash": "aiWash", "Hygiene Steam": "hygieneSteam",
    "Rinse + Spin": "rinseSpin", "Rinse+Spin": "rinseSpin", "Spin Only": "spinOnly", "Drain/Spin": "drainSpin",
    "Drum Clean": "drumClean", "Drum Clean+": "drumClean",
}
# Table_00 course BD is not in the table above; on EU washers it is Eco 40-60 (fixed 40 degrees, 3 rinses)
SS_EXTRA = {"Table_00": {"bd": "Eco 40-60"}}


def ss_course_codes(course: dict[str, Any], edit: dict[str, Any] | None = None) -> list[str]:
    """Course codes the washer offers: editCourseList when filled in, else the first byte of each record of
    supportedOptions (a 1 nibble header with the record width, then fixed width records), checked like the
    localthings project does: distinct codes that include the selected course."""
    raw = (edit or {}).get("x.com.samsung.da.editCourseList")
    if isinstance(raw, str) and "_" in raw:
        body = raw.split("_", 1)[1]
        codes = [body[i:i + 2] for i in range(0, len(body) - 1, 2)]
        if codes:
            return codes
    raw = course.get("x.com.samsung.da.supportedOptions")
    hexstr = raw[0] if isinstance(raw, list) and raw else raw
    if not isinstance(hexstr, str) or len(hexstr) < 3 or (len(hexstr) - 1) % 2:
        return []
    body = hexstr[1:]
    total = len(body) // 2
    current = ss_option(course.get(SS_OPTIONS), "Course")

    def split(k: int) -> list[str] | None:
        if k < 1 or total % k or total // k < 2:
            return None
        firsts = [body[i * k * 2:i * k * 2 + 2] for i in range(total // k)]
        if len(set(firsts)) != len(firsts):
            return None
        if current is not None and current.lower() not in {f.lower() for f in firsts}:
            return None
        return firsts

    try:
        stated = split(1 + 2 * int(hexstr[0], 16))
    except ValueError:
        stated = None
    if stated:
        return stated
    for k in range(1, total + 1):
        got = split(k)
        if got:
            return got
    return []


SS_JOB = {"none": "none", "wash": "wash", "rinse": "rinse", "spin": "spin", "finish": "finish",
          "prewash": "preWash", "weightsensing": "weightSensing", "delaywash": "delayWash", "airwash": "airWash",
          "drying": "drying", "cooling": "cooling", "wrinkleprevent": "wrinklePrevent", "aiwash": "aIWash",
          "airinse": "aIRinse", "aispin": "aISpin", "freezeprotection": "freezeProtection"}
SS_OPTIONS = "x.com.samsung.da.options"


def ss_option(options: Any, prefix: str) -> str | None:
    """'<prefix>_<value>' from an options[] array."""
    for o in options or []:
        if isinstance(o, str) and o.startswith(prefix + "_"):
            return o.split("_", 1)[1]
    return None


def ss_seconds(raw: Any) -> int | None:
    """'HH:MM:SS' or 'MM:SS' -> seconds."""
    if not isinstance(raw, str):
        return None
    try:
        parts = [int(x) for x in raw.split(":")]
    except ValueError:
        return None
    if len(parts) == 2:
        parts = [0] + parts
    if len(parts) != 3:
        return None
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def ss_course_label(code: str | None, table: str | None) -> str | None:
    if not code:
        return None
    c = code.lower()
    return ((SS_WASHER_COURSES.get(table or "") or {}).get(c) or (SS_EXTRA.get(table or "") or {}).get(c)
            or f"Course {code.upper()}")


def ss_programs(res: dict[str, Any]) -> dict[str, str]:
    """{capability key: course code} for the courses of this washer that SmartThings can show."""
    table = (res.get("/st/washercourse/vs/0") or {}).get("x.com.samsung.da.st.courseTable")
    out: dict[str, str] = {}
    for code in ss_course_codes(res.get("/course/vs/0") or {}, res.get("/wm/editcourse/vs/0")):
        key = SS_COURSE_KEY.get(ss_course_label(code, table) or "")
        if key and key not in out:
            out[key] = code
    return out


def ss_washer_state(res: dict[str, Any]) -> dict[str, Any]:
    """Flatten the washer resources (CBOR decoded, keyed by href) into what the Edge driver needs."""
    op = res.get("/operational/state/vs/0") or {}
    pw = res.get("/power/vs/0") or {}
    p0 = res.get("/power/0") or {}
    rc = res.get("/remotectrl/vs/0") or {}
    course = res.get("/course/vs/0") or {}
    table = (res.get("/st/washercourse/vs/0") or {}).get("x.com.samsung.da.st.courseTable")
    if "x.com.samsung.da.power" in pw:
        power = str(pw.get("x.com.samsung.da.power")).lower() == "on"
    elif "value" in p0:
        power = bool(p0.get("value"))
    else:
        power = bool(op)
    st = str(op.get("x.com.samsung.da.state") or "").lower()
    progress = str(op.get("x.com.samsung.da.progress") or "None")
    running = st in ("run", "running") and progress != "Finish"
    paused = st in ("pause", "paused")
    finished = progress == "Finish"
    remaining = ss_seconds(op.get("x.com.samsung.da.remainingTime")) if (running or paused) else None
    pct = op.get("x.com.samsung.da.progressPercentage")
    try:
        pct = int(pct) if (running or paused) and pct is not None else None
    except (TypeError, ValueError):
        pct = None
    code = ss_option(course.get(SS_OPTIONS), "Course")
    progs = ss_programs(res)
    key = next((k for k, c in progs.items() if code and c.lower() == code.lower()), None)
    return {
        "program": key or ("none" if not progs else None),
        "programs": list(progs),
        "power": "on" if power else "off",
        "operation": "run" if running else ("pause" if paused else ("finished" if finished else "inactive")),
        "job": "finish" if finished else (SS_JOB.get(progress.lower(), "none") if (running or paused) else "none"),
        "remainingTime": remaining,
        "completionTime": _iso_in(float(remaining)) if remaining and running else None,
        "progress": pct,
        "remoteStartAllowed": str(rc.get("x.com.samsung.da.remoteControlEnabled")).lower() == "true",
        "course": ss_course_label(code, table),
        "courseCode": code,
    }


# what a washer that does not answer any more (switched off) shows, when it was not washing
SS_OFF = {"power": "off", "remoteStartAllowed": False, "operation": "inactive", "job": "none", "remainingTime": None,
          "completionTime": None, "progress": None}


class Samsung:
    """Samsung appliances on the LAN (OCF over CoAP-DTLS, library smartthings-local). Washers for now.
    Appliances come from config ("samsung": {"appliances": [{"host": ip, "type": "washer", "name": ...}]}) or
    samsung/appliances.json; give them a fixed IP. A washer switched off sleeps its wifi: it then shows as off."""

    POLL = 15          # power, remote control
    HOT_EVERY = 4      # operational state (this washer answers slowly when asked every second)
    PING = 25          # CoAP ping, keeps the session alive
    LIVENESS = 60      # no answer at all this long: new session
    RETRY = 30         # wait before a new session after a failure
    # small resources every POLL seconds; the course resource is large (several CoAP blocks) and the firmware
    # stops answering for a while when it is read too often, so it is read at connect, every COURSE_EVERY seconds
    # and right after a command
    # The firmware drops a DTLS session that is idle for about 10 s (it then also ignores a new handshake for a
    # while), so the small operational state is read every HOT seconds, like the smartthings-local bridge demo.
    HOT = (("operational", "state", "vs", "0"),)
    RESOURCES = (("power", "vs", "0"), ("remotectrl", "vs", "0"))
    COURSE = (("course", "vs", "0"),)
    COURSE_EVERY = 300
    ONCE = (("st", "washercourse", "vs", "0"),)

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        apps = list((cfg.get("samsung") or {}).get("appliances") or [])
        try:
            apps += json.loads((SS_DIR / "appliances.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        self.appliances = [a for a in apps if isinstance(a, dict) and a.get("host") and a.get("type", "washer") != "tv"]
        self.sessions: dict[str, Any] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.programs: dict[str, dict[str, str]] = {}   # host -> {capability key: course code}
        self.wake: dict[str, asyncio.Event] = {}
        self.executors: dict[str, Any] = {}

    async def _call(self, host: str, fn, *args):
        """Run a blocking library call on this appliance's own thread: the DTLS session is made, read and written
        from one thread only."""
        ex = self.executors.get(host)
        if ex is None:
            import concurrent.futures
            ex = self.executors[host] = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="samsung")
        return await asyncio.get_running_loop().run_in_executor(ex, lambda: fn(*args))

    @staticmethod
    def dev_id(host: str) -> str:
        return "samsung-" + host.replace(".", "-")

    def _open(self, host: str):
        """Find the DTLS port and open an authenticated session (blocking, run in a thread)."""
        from smartthings_local.protocol import dtls_probe
        from smartthings_local.protocol.auth import CertificateAuth
        from smartthings_local.protocol.dtls_session import DtlsCoapSession
        cert_p, key_p = samsung_cert()
        live = dtls_probe.probe_dtls_ports(host, SS_PORTS)
        port = live.selected_port or (live.responder_ports[0] if live.responder_ports else None)
        if not port:
            raise ConnectionError("no answer (switched off?)")
        # a fixed local UDP port per appliance (like the smartthings-local bridge demo): a reconnect then comes from
        # the same peer address, so the appliance replaces the old association instead of waiting for it to expire
        local = 26849 + sorted(a["host"] for a in self.appliances).index(host) if any(
            a["host"] == host for a in self.appliances) else None
        sess = DtlsCoapSession(host, port, auth=CertificateAuth.from_files(str(cert_p), str(key_p)), local_port=local)
        sess.connect(timeout=12.0)
        sess.start_reader()
        return sess, port

    @staticmethod
    def _read(sess, paths, timeout: float = 4.0) -> dict[str, Any]:
        """GET each path; a path that times out is skipped (the firmware sometimes wedges on one resource for a
        while). Raises only when nothing answered, so one slow resource does not tear the session down."""
        import cbor2
        out: dict[str, Any] = {}
        errors = 0
        last: Exception | None = None
        for path in paths:
            try:
                code, body = sess.get(list(path), timeout=timeout)
            except Exception as ex:  # noqa: BLE001
                errors += 1
                last = ex
                log.debug("[samsung] GET /%s: %r", "/".join(path), ex)
                if "closed" in str(ex).lower():
                    raise
                continue
            if code == 0x45 and body:
                try:
                    out["/" + "/".join(path)] = cbor2.loads(body)
                except Exception:  # noqa: BLE001
                    pass
        if paths and errors == len(paths):
            raise last or ConnectionError("no answer")
        return out

    @staticmethod
    def _write(sess, path, body: dict[str, Any]) -> None:
        import cbor2
        code, _ = sess.post(list(path), cbor2.dumps(body))
        if code >> 5 != 2:
            raise ValueError(f"appliance refused ({code >> 5}.{code & 0x1F:02d}); starting, pausing and changing "
                             "the course need Smart Control switched on at the washer")

    def _command(self, host: str):
        async def handler(cmd: str, value: Any) -> None:
            sess = self.sessions.get(host)
            if cmd == "refresh":
                return
            if sess is None:
                raise ValueError("washer not reachable (switched off?)")
            op = ("operational", "state", "vs", "0")
            body = {"run": {"x.com.samsung.da.state": "Run"}, "start": {"x.com.samsung.da.state": "Run"},
                    "program": None,
                    "resume": {"x.com.samsung.da.state": "Run"}, "pause": {"x.com.samsung.da.state": "Pause"},
                    "stop": {"x.com.samsung.da.state": "Ready"}}.get(cmd)
            async with self.locks[host]:
                if cmd in ("program", "start") and value:
                    code = self.programs.get(host, {}).get(str(value))
                    if not code:
                        raise ValueError(f"program {value} not available on this washer")
                    await self._call(host, self._write, sess, ("course", "vs", "0"), {SS_OPTIONS: [f"Course_{code}"]})
                    if cmd == "program":
                        body = None
                if body is not None:
                    await self._call(host, self._write, sess, op, body)
                elif cmd == "program":
                    pass
                elif cmd in ("on", "off"):
                    try:
                        await self._call(host, self._write, sess, ("power", "vs", "0"),
                                                {"x.com.samsung.da.power": "On" if cmd == "on" else "Off"})
                    except ValueError:
                        await self._call(host, self._write, sess, ("power", "0"), {"value": cmd == "on"})
                else:
                    raise ValueError(f"unsupported command {cmd}")
            log.info("[samsung] %s %s %s", host, cmd, "" if value is None else value)
            ev = self.wake.get(host)
            if ev is not None:
                ev.set()
        return handler

    @staticmethod
    def _read_soft(sess, paths, timeout: float) -> dict[str, Any]:
        """Like _read, but never raises for timeouts: a GET the firmware does not answer is just skipped."""
        try:
            return Samsung._read(sess, paths, timeout)
        except Exception as ex:  # noqa: BLE001
            if "closed" in str(ex).lower():
                raise
            return {}

    async def _run_one(self, a: dict[str, Any]) -> None:
        """Like the smartthings-local bridge demo: the small operational state every second (2 s timeout), the
        rest at a slower pace, and a GET that times out is skipped instead of tearing the session down (the
        firmware sometimes stops answering for a few seconds, and a torn down session makes it ignore new
        handshakes for a while). Only after LIVENESS seconds without any answer is the session closed and made
        again; a CoAP ping every PING seconds keeps it alive."""
        host = str(a["host"])
        kind = str(a.get("type") or "washer")
        name = str(a.get("name") or "Samsung Washer")
        dev_id = self.dev_id(host)
        self.locks[host] = asyncio.Lock()
        wake = self.wake[host] = asyncio.Event()
        handler = self._command(host)
        # offline and without a state until the first answer: a bridge restart then does not show the washer as
        # switched off with no course for a moment
        REG.upsert(dev_id, kind, name, {}, online=False, handler=handler)
        once: dict[str, Any] = {}
        cache: dict[str, Any] = {}
        last, fails, logged = None, 0, False
        while True:
            sess = self.sessions.get(host)
            if sess is None:
                try:
                    sess, port = await self._call(host, self._open, host)
                except Exception as ex:  # noqa: BLE001
                    fails += 1
                    if fails <= 3 or fails % 120 == 0:  # the first three, then about once an hour
                        log.info("[samsung] %s (%s): %r (%d tries, next in %d s)", name, host, ex, fails, self.RETRY)
                    if fails >= 2:
                        # no answer: switched off (its wifi sleeps) or another local client holds the only session.
                        # The device shows offline. When it was not washing (or did not answer at all since the
                        # bridge started), it also shows off and without remote control (a switched off washer can not
                        # be started); when the connection drops during a wash the last state stays.
                        if not last or last.get("operation") not in ("run", "pause"):
                            last = {**(last or {}), **SS_OFF}
                            REG.upsert(dev_id, kind, name, last, online=False)
                        else:
                            REG.set_online(dev_id, False)
                    # every RETRY seconds, also when it has been off for long: a washer that is switched on shows
                    # up within half a minute (it was a minute after 10 failures; the log line every 30 failures
                    # made that look like half an hour)
                    await asyncio.sleep(self.RETRY)
                    continue
                self.sessions[host] = sess
                REG.set_online(dev_id, True)
                log.info("[samsung] %s (%s): connected on port %s", name, host, port)
                fails = 0
                now = time.monotonic()
                ok_at, warm_at, course_at, ping_at = now, 0.0, 0.0, now
                timeouts = 0
            try:
                now = time.monotonic()
                cmd = wake.is_set()
                wake.clear()
                async with self.locks[host]:
                    fresh = await self._call(host, self._read_soft, sess, self.HOT, 4.0)
                    if now - warm_at >= self.POLL or cmd:
                        fresh.update(await self._call(host, self._read_soft, sess, self.RESOURCES, 4.0))
                        warm_at = now
                    if not once:
                        once = await self._call(host, self._read_soft, sess, self.ONCE, 4.0)
                    if now - course_at >= self.COURSE_EVERY or cmd or "/course/vs/0" not in cache:
                        got = await self._call(host, self._read_soft, sess, self.COURSE, 20.0)
                        if got:
                            fresh.update(got)
                            course_at = now
                        else:
                            course_at = now - self.COURSE_EVERY + 30   # try again in 30 s
                    if now - ping_at >= self.PING:
                        ping_at = now
                        try:
                            await self._call(host, sess.ping)
                        except Exception:  # noqa: BLE001
                            pass
                if fresh:
                    ok_at = now
                    if timeouts >= 3:  # single skipped reads are normal for this firmware; only log real gaps
                        log.info("[samsung] %s: answering again after %d skipped read(s)", name, timeouts)
                    timeouts = 0
                else:
                    timeouts += 1
                    if timeouts in (3, 10, 30):
                        log.info("[samsung] %s: no answer to %d read(s) in a row", name, timeouts)
                if now - ok_at > self.LIVENESS:
                    raise ConnectionError(f"no answer for {self.LIVENESS} s")
                if fresh:
                    res = {**cache, **fresh, **once}
                    cache = res
                    if not logged:  # once, to learn this model's resources (no secrets in them)
                        logged = True
                        log.info("[samsung] %s resources: %s", name, _ss_short(res, 3000))
                    st = ss_washer_state(res)
                    self.programs[host] = ss_programs(res)
                    if st != last:
                        REG.upsert(dev_id, kind, name, st, online=True)
                        last = st
            except Exception as ex:  # noqa: BLE001
                log.info("[samsung] %s (%s): %r, new session", name, host, ex)
                try:
                    await self._call(host, sess.close)
                except Exception:  # noqa: BLE001
                    pass
                self.sessions.pop(host, None)
                await asyncio.sleep(self.RETRY)
                continue
            try:  # next read after HOT_EVERY seconds, or right after a command
                await asyncio.wait_for(wake.wait(), self.HOT_EVERY)
                await asyncio.sleep(0.5)
            except asyncio.TimeoutError:
                pass

    async def run(self) -> None:
        if not self.appliances:
            return
        try:
            import smartthings_local  # noqa: F401
        except ImportError:
            log.warning("[samsung] %d appliance(s) configured, but smartthings-local is not installed: run the "
                        "installer again", len(self.appliances))
            return
        log.info("[samsung] %d appliance(s): %s", len(self.appliances),
                 ", ".join(f"{a.get('type', 'washer')} {a['host']}" for a in self.appliances))
        await asyncio.gather(*(self._run_one(a) for a in self.appliances))


# ---------------------------------------------------------------- Samsung TV (Tizen, 2016 and later), local

TV_INPUTS = {"HDMI1": "KEY_HDMI1", "HDMI2": "KEY_HDMI2", "HDMI3": "KEY_HDMI3", "HDMI4": "KEY_HDMI4",
             "digitalTv": "KEY_DTV"}
TV_RC = "/upnp/control/RenderingControl1"


def tv_soap(action: str, args: str = "") -> tuple[dict[str, str], str]:
    """Headers and body of a UPnP RenderingControl call (volume and mute; the TV's own DMR service, port 9197)."""
    body = ('<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1"><InstanceID>0</InstanceID>'
            f'<Channel>Master</Channel>{args}</u:{action}></s:Body></s:Envelope>')
    headers = {"Content-Type": 'text/xml; charset="utf-8"',
               "SOAPACTION": f'"urn:schemas-upnp-org:service:RenderingControl:1#{action}"'}
    return headers, body


def tv_xml_value(xml: str, tag: str) -> str | None:
    i = xml.find(f"<{tag}>")
    j = xml.find(f"</{tag}>", i)
    return xml[i + len(tag) + 2:j].strip() if i >= 0 and j > i else None


def wol_packet(mac: str) -> bytes:
    raw = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    return b"\xff" * 6 + raw * 16


class SamsungTV:
    """Samsung TVs on the LAN: power state from http://tv:8001/api/v2/, volume and mute over UPnP (port 9197),
    keys (power, input, channel) over the TV's remote control websocket (wss, port 8002). The first key makes the TV
    ask "Allow" on screen; the token it then gives is kept in config.json (samsungtv.tokens). Power on from standby
    sends the power key and a wake-on-LAN packet (needs "Power on with mobile" / network standby on the TV).
    TVs come from samsung/appliances.json (type "tv", host, mac, name) or config "samsungtv": {"tvs": [...]}."""
    WS_PORT = 8002

    POLL = 5
    NAME = "Stoeckie Bridge"

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        tvs = list((cfg.get("samsungtv") or {}).get("tvs") or [])
        try:
            tvs += [a for a in json.loads((SS_DIR / "appliances.json").read_text(encoding="utf-8"))
                    if isinstance(a, dict) and a.get("type") == "tv"]
        except (OSError, ValueError):
            pass
        self.tvs = [t for t in tvs if isinstance(t, dict) and t.get("host")]
        self.tokens: dict[str, str] = dict((cfg.get("samsungtv") or {}).get("tokens") or {})
        # SHA-256 of each TV's self-signed certificate, kept from the first connection: the token only goes to
        # a TV that shows the same certificate again (another device at the TV's address does not get it)
        self.certs: dict[str, str] = dict((cfg.get("samsungtv") or {}).get("certs") or {})
        self.session = None
        self.wake: dict[str, asyncio.Event] = {}
        self.last: dict[str, dict[str, Any]] = {}
        self.pair_now: dict[str, bool] = {}

    @staticmethod
    def dev_id(host: str) -> str:
        return "samsungtv-" + host.replace(".", "-")

    def _save_token(self, host: str, token: str) -> None:
        self.tokens[host] = token
        cfg = load_config()
        cfg.setdefault("samsungtv", {}).setdefault("tokens", {})[host] = token
        save_config(cfg)
        log.info("[samsungtv] %s: paired", host)

    def _save_cert(self, host: str, fp: str | None) -> None:
        cfg = load_config()
        certs = cfg.setdefault("samsungtv", {}).setdefault("certs", {})
        if fp:
            self.certs[host] = certs[host] = fp
        else:
            self.certs.pop(host, None)
            certs.pop(host, None)
            self.tokens.pop(host, None)
            cfg["samsungtv"].setdefault("tokens", {}).pop(host, None)
        save_config(cfg)

    async def _info(self, host: str) -> dict[str, Any] | None:
        import aiohttp
        try:
            async with self.session.get(f"http://{host}:8001/api/v2/", timeout=aiohttp.ClientTimeout(total=3)) as r:
                return (await r.json(content_type=None)).get("device") or {}
        except Exception:  # noqa: BLE001
            return None

    async def _soap(self, host: str, action: str, args: str = "") -> str | None:
        import aiohttp
        headers, body = tv_soap(action, args)
        try:
            async with self.session.post(f"http://{host}:9197{TV_RC}", data=body.encode(), headers=headers,
                                         timeout=aiohttp.ClientTimeout(total=3)) as r:
                return await r.text() if r.status == 200 else None
        except Exception:  # noqa: BLE001
            return None

    async def _keys(self, host: str, keys: list[str], wait_pair: float = 30.0) -> None:
        """Send remote control keys over the websocket (pairs the first time: the TV asks "Allow")."""
        import ssl as _ssl
        import aiohttp
        name = base64.b64encode(self.NAME.encode()).decode()
        url = f"wss://{host}:{self.WS_PORT}/api/v2/channels/samsung.remote.control?name={name}"
        if self.tokens.get(host):
            url += f"&token={self.tokens[host]}"
        ctx = _ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = _ssl.CERT_NONE   # the TV has a self-signed certificate: pinned below instead
        pin = self.certs.get(host)
        ssl_arg: Any = aiohttp.Fingerprint(bytes.fromhex(pin)) if pin else ctx
        try:
            ws_cm = await self.session.ws_connect(url, ssl=ssl_arg, timeout=aiohttp.ClientWSTimeout(ws_close=5),
                                                  heartbeat=None)
        except aiohttp.ServerFingerprintMismatch:
            # the token was not sent: the check runs right after the TLS handshake, before the request
            log.warning("[samsungtv] %s: the TV shows another certificate than before (TV reset, or another device "
                        "at its address): the token is not sent; choose Allow on the TV again", host)
            self._save_cert(host, None)
            raise ValueError("TV certificate changed: choose Allow on the TV again") from None
        async with ws_cm as ws:
            if not pin:
                sslobj = ws.get_extra_info("ssl_object")
                der = sslobj.getpeercert(binary_form=True) if sslobj is not None else None
                if der:
                    self._save_cert(host, hashlib.sha256(der).hexdigest())
            deadline = time.monotonic() + wait_pair
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ValueError("the TV did not answer: accept 'Allow' on the TV screen and try again")
                msg = await ws.receive(timeout=left)
                if msg.type != aiohttp.WSMsgType.TEXT:
                    raise ValueError(f"TV closed the connection ({getattr(msg.type, 'name', msg.type)}, "
                                     f"{ws.exception() or msg.extra or ''}); Allow not chosen in time?")
                ev = json.loads(msg.data)
                if ev.get("event") == "ms.channel.connect":
                    tok = (ev.get("data") or {}).get("token")
                    if tok and tok != self.tokens.get(host):
                        self._save_token(host, str(tok))
                    break
                if ev.get("event") == "ms.channel.unauthorized":
                    raise ValueError("not allowed on the TV (Settings, General, External Device Manager, "
                                     "Device Connection Manager: allow Stoeckie Bridge)")
            for k in keys:
                await ws.send_str(json.dumps({"method": "ms.remote.control", "params": {
                    "Cmd": "Click", "DataOfCmd": k, "Option": "false", "TypeOfRemote": "SendRemoteKey"}}))
                await asyncio.sleep(0.4)

    def _wol(self, mac: str) -> None:
        pkt = wol_packet(mac)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            for _ in range(3):
                sk.sendto(pkt, ("255.255.255.255", 9))

    def _command(self, tv: dict[str, Any]):
        host = str(tv["host"])

        async def handler(cmd: str, value: Any) -> None:
            st = self.last.get(host) or {}
            on = st.get("power") == "on"
            if cmd == "refresh":
                if not self.tokens.get(host):
                    self.pair_now[host] = True
            elif cmd == "on":
                if not on:
                    if tv.get("mac"):
                        self._wol(str(tv["mac"]))
                    try:
                        await self._keys(host, ["KEY_POWER"], 10)
                    except Exception as ex:  # noqa: BLE001  (deep standby: only wake-on-LAN can wake it)
                        log.info("[samsungtv] %s on: %s", host, safe_err(ex))
            elif cmd == "off":
                if on:
                    await self._keys(host, ["KEY_POWER"])
            elif cmd == "volume":
                v = max(0, min(100, int(round(float(value)))))
                if await self._soap(host, "SetVolume", f"<DesiredVolume>{v}</DesiredVolume>") is None:
                    raise ValueError("TV did not accept the volume (switched off?)")
            elif cmd in ("volumeUp", "volumeDown"):
                await self._keys(host, ["KEY_VOLUP" if cmd == "volumeUp" else "KEY_VOLDOWN"])
            elif cmd == "mute":
                m = 1 if str(value).lower() in ("1", "true", "muted", "on") else 0
                if await self._soap(host, "SetMute", f"<DesiredMute>{m}</DesiredMute>") is None:
                    raise ValueError("TV did not accept mute (switched off?)")
            elif cmd == "input":
                key = TV_INPUTS.get(str(value))
                if not key:
                    raise ValueError(f"unknown input {value}")
                await self._keys(host, [key])
                st["input"] = str(value)
            elif cmd in ("channelUp", "channelDown"):
                await self._keys(host, ["KEY_CHUP" if cmd == "channelUp" else "KEY_CHDOWN"])
            elif cmd == "key":
                k = str(value or "").upper()
                if not k.startswith("KEY_") or not k[4:].replace("_", "").isalnum():
                    raise ValueError("key must look like KEY_HOME")
                await self._keys(host, [k])
            else:
                raise ValueError(f"unsupported command {cmd}")
            log.info("[samsungtv] %s %s %s", host, cmd, "" if value is None else value)
            ev = self.wake.get(host)
            if ev is not None:
                ev.set()
        return handler

    async def _read(self, tv: dict[str, Any]) -> dict[str, Any]:
        host = str(tv["host"])
        info = await self._info(host)
        power = "on" if info and str(info.get("PowerState", "on")).lower() == "on" else "off"
        st: dict[str, Any] = {"power": power, "model": (info or {}).get("modelName"),
                              "input": (self.last.get(host) or {}).get("input"),
                              "inputs": list(TV_INPUTS), "paired": bool(self.tokens.get(host))}
        if power == "on":
            vol = tv_xml_value(await self._soap(host, "GetVolume") or "", "CurrentVolume")
            mute = tv_xml_value(await self._soap(host, "GetMute") or "", "CurrentMute")
            st["volume"] = int(vol) if vol and vol.isdigit() else None
            st["mute"] = None if mute is None else mute == "1"
        return st

    async def _run_one(self, tv: dict[str, Any]) -> None:
        host = str(tv["host"])
        name = str(tv.get("name") or "TV")
        dev_id = self.dev_id(host)
        wake = self.wake[host] = asyncio.Event()
        REG.upsert(dev_id, "tv", name, {"power": "off", "inputs": list(TV_INPUTS)}, online=True,
                   handler=self._command(tv))
        asked_at, tries = -1e9, 0
        while True:
            try:
                st = await self._read(tv)
                if st.get("model") is None and (self.last.get(host) or {}).get("model"):
                    st["model"] = self.last[host]["model"]
                if st != self.last.get(host):
                    self.last[host] = st
                    REG.upsert(dev_id, "tv", name, st, online=True)
                now = time.monotonic()
                if (st["power"] == "on" and not self.tokens.get(host) and tries < 5
                        and (now - asked_at > 120 or self.pair_now.pop(host, False))):
                    # the TV shows "Allow" for the bridge for about 30 s; ask again every 2 minutes (at most 5
                    # times per start) or right away after Refresh on the device
                    asked_at, tries = now, tries + 1
                    log.info("[samsungtv] %s: asking the TV for access, choose Allow on the TV screen", name)
                    try:
                        await self._keys(host, [], 45)
                    except Exception as ex:  # noqa: BLE001
                        log.info("[samsungtv] %s: pairing: %s", name, safe_err(ex))
            except Exception as ex:  # noqa: BLE001
                log.info("[samsungtv] %s: %s", name, safe_err(ex))
            try:
                await asyncio.wait_for(wake.wait(), self.POLL)
                await asyncio.sleep(1)
            except asyncio.TimeoutError:
                pass
            wake.clear()

    async def run(self) -> None:
        if not self.tvs:
            return
        import aiohttp
        log.info("[samsungtv] %d TV(s): %s", len(self.tvs), ", ".join(t["host"] for t in self.tvs))
        async with aiohttp.ClientSession() as self.session:
            await asyncio.gather(*(self._run_one(t) for t in self.tvs))


# ---------------------------------------------------------------- Tuya (Smart Life), local

# Tuya WiFi devices (Smart Life / Tuya Smart app) are controlled on the LAN with tinytuya: every device has a local
# key, and its data points (DPs) are numbered per product. The Tuya IoT Platform (a cloud project with the Smart
# Life app linked) only hands out the device list, the local keys and the DP mapping, once (Fetch devices on the
# setup page). Everything after that is local: status every 30 s, commands right away.
TUYA_REGIONS = ("eu", "us", "cn", "in")
TUYA_POLL = 30          # seconds between two status reads of one device
TUYA_SCAN_SECS = 18     # how long a UDP discovery listens (devices announce themselves about every 5 s)
TUYA_RESCAN = 300       # look for a device that does not answer at most every 5 minutes
TUYA_OFFLINE_AFTER = 3  # failed reads in a row before a device shows offline
TUYA_TIMEOUT = 12.0     # seconds for one local call (connect, send, answer), also below the driver's 15 s
TUYA: dict[str, Any] = {"error": None, "fetching": False, "fetched": None, "found": 0}
# thermostat categories (wk: thermostat, wkf: radiator valve, wkcz: floor heating); other devices with a set
# temperature (qn: heater, e.g. infrared panels) become a heater with a set temperature
TUYA_THERMOSTAT_CATS = {"wk", "wkf", "wkcz"}
# function codes per role: the first code the device has wins. Tuya products use different codes for the same
# thing, so the DP number always comes from the device's own mapping, never from a fixed list.
TUYA_ROLES: dict[str, tuple[str, ...]] = {
    "switch": ("switch", "switch_1", "power", "Power"),
    "temp_set": ("temp_set", "set_temp", "TempSet", "temp_set_c"),
    "temp_current": ("temp_current", "temp_indoor", "current_temp", "TempCurrent", "temp_current_c"),
    "temp_floor": ("temp_floor", "floor_temp", "temp_current_external", "temp_sensor", "floortemp",
                   "temp_floor_current", "temp_current_floor"),
    "mode": ("mode", "Mode", "work_mode"),
    "child_lock": ("child_lock", "lock", "ChildLock", "childlock"),
    "eco": ("eco", "eco_mode", "Eco"),
    "work_state": ("work_state", "valve_state", "heating_state", "valve", "work_status"),
    "upper_temp": ("upper_temp", "temp_upper", "upper_limit", "max_temp", "temp_set_max"),
    "lower_temp": ("lower_temp", "temp_lower", "lower_limit", "min_temp", "temp_set_min"),
    "unit": ("temp_unit_convert", "c_f", "temp_unit"),
}
# Tuya mode value (lower case) -> SmartThings thermostatMode. A value that is not here is not offered.
TUYA_MODE_TO_ST = {"auto": "auto", "program": "auto", "programming": "auto", "schedule": "auto", "smart": "auto",
                   "manual": "heat", "hand": "heat", "hold": "heat", "temp_hold": "heat", "constant": "heat",
                   "comfort": "heat", "holiday": "away", "away": "away", "leave": "away", "eco": "eco",
                   "energy": "eco", "frost": "frostguard", "anti_frost": "frostguard", "antifreeze": "frostguard",
                   "freeze": "frostguard"}
TUYA_HEATING = {"heating", "heat", "warming", "open", "opened", "on", "working", "start", "true", "1"}


def tuya_cloud_configured(t: dict[str, Any]) -> bool:
    return bool(t.get("api_key") and t.get("api_secret"))


def mask(s: Any) -> str:
    """A key or id as it may be shown: the first and last two characters only."""
    s = str(s or "")
    return (s[:2] + "..." + s[-2:]) if len(s) > 8 else "..."


def tuya_functions(mapping: Any) -> dict[str, dict[str, Any]]:
    """Function code -> {"dp", "code", "type", "values"} from a tinytuya mapping ({dp: {code, type, values}}) or
    from the cloud specification ({"status": [...], "functions": [...]} with dp_id; values as JSON text)."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(mapping, dict):
        return out
    items: list[tuple[str, dict[str, Any]]] = []
    if isinstance(mapping.get("status"), list) or isinstance(mapping.get("functions"), list):
        for m in list(mapping.get("functions") or []) + list(mapping.get("status") or []):
            if isinstance(m, dict) and m.get("code") is not None and m.get("dp_id") is not None:
                items.append((str(m["dp_id"]), m))
    else:
        items = [(str(dp), m) for dp, m in mapping.items() if isinstance(m, dict) and m.get("code")]
    for dp, m in items:
        values = m.get("values")
        if isinstance(values, str):
            try:
                values = json.loads(values)
            except ValueError:
                values = {}
        code = str(m["code"])
        out.setdefault(code, {"dp": dp, "code": code, "type": str(m.get("type") or "").lower(),
                              "values": values if isinstance(values, dict) else {}})
    return out


def tuya_roles(funcs: dict[str, dict[str, Any]], override: Any = None) -> dict[str, dict[str, Any]]:
    """Role (switch, temp_set, ...) -> function, by code. Config "dps" overrides per role, as a DP number or
    {"dp", "scale", "min", "max", "step"} (for devices without a mapping from the cloud)."""
    roles: dict[str, dict[str, Any]] = {}
    for role, codes in TUYA_ROLES.items():
        for c in codes:
            if c in funcs:
                roles[role] = funcs[c]
                break
    for role, v in (override or {}).items() if isinstance(override, dict) else ():
        if role not in TUYA_ROLES:
            continue
        info = v if isinstance(v, dict) else {"dp": v}
        if info.get("dp") is None:
            continue
        base = dict(roles.get(role) or {"code": role, "type": "", "values": {}})
        vals = dict(base.get("values") or {})
        vals.update({k: info[k] for k in ("scale", "min", "max", "step", "range", "heating") if k in info})
        roles[role] = dict(base, dp=str(info["dp"]), values=vals)
    if not funcs and "switch" not in roles:
        roles["switch"] = {"dp": "1", "code": "switch", "type": "boolean", "values": {}}  # DP 1 is on/off
    return roles


def _tuya_scale(info: dict[str, Any]) -> int:
    try:
        return max(0, min(4, int((info.get("values") or {}).get("scale", 0))))
    except (TypeError, ValueError):
        return 0


def _tuya_unit_f(roles: dict[str, dict[str, Any]], dps: dict[str, Any]) -> bool:
    u = roles.get("unit")
    return bool(u) and str(dps.get(u["dp"], "")).lower() in ("f", "fahrenheit")


def tuya_decode_temp(raw: Any, info: dict[str, Any], unit_f: bool = False) -> float | None:
    """A temperature DP in °C: scale 1 means the value is in tenths (215 = 21.5 °C)."""
    if isinstance(raw, bool):
        return None
    try:
        v = float(raw) / (10 ** _tuya_scale(info))
    except (TypeError, ValueError):
        return None
    if unit_f:
        v = (v - 32) * 5 / 9
    return round(v, 1)


def tuya_setpoint_range(roles: dict[str, dict[str, Any]], dps: dict[str, Any]) -> tuple[float, float, float] | None:
    """(min, max, step) in °C of the set temperature: from the spec, narrowed by the upper and lower limits the
    device reports (those can be changed on the thermostat itself)."""
    info = roles.get("temp_set")
    if not info:
        return None
    v, s = info.get("values") or {}, _tuya_scale(info)
    unit_f = _tuya_unit_f(roles, dps)
    try:
        lo = float(v.get("min", 5 * 10 ** s)) / 10 ** s
        hi = float(v.get("max", 35 * 10 ** s)) / 10 ** s
        step = max(1, int(v.get("step", 1))) / 10 ** s
    except (TypeError, ValueError):
        lo, hi, step = 5.0, 35.0, 1.0 / 10 ** s
    if unit_f:
        lo, hi = (lo - 32) * 5 / 9, (hi - 32) * 5 / 9
    for role, pick in (("lower_temp", max), ("upper_temp", min)):
        r = roles.get(role)
        t = tuya_decode_temp(dps.get(r["dp"]), r, unit_f) if r else None
        if t is not None and lo <= t <= hi:
            if role == "lower_temp":
                lo = pick(lo, t)
            else:
                hi = pick(hi, t)
    if step < 0.5 and not unit_f:
        step = 0.5 if s else 1.0  # SmartThings shows 0.1 steps as a long slider; the device still gets its own step
    return round(lo, 1), round(hi, 1), step


def tuya_encode_temp(c: float, roles: dict[str, dict[str, Any]], dps: dict[str, Any]) -> int:
    """°C from SmartThings -> the raw set temperature: rounded to the device step, kept within min and max."""
    info = roles["temp_set"]
    v, s = info.get("values") or {}, _tuya_scale(info)
    unit_f = _tuya_unit_f(roles, dps)
    rng = tuya_setpoint_range(roles, dps)
    if rng:
        c = max(rng[0], min(rng[1], float(c)))
    val = float(c) * 9 / 5 + 32 if unit_f else float(c)
    try:
        step_raw = max(1, int(v.get("step", 1)))
    except (TypeError, ValueError):
        step_raw = 1
    raw = int(round(round(val * 10 ** s / step_raw) * step_raw))
    try:
        raw = max(int(v["min"]), raw) if "min" in v else raw
        raw = min(int(v["max"]), raw) if "max" in v else raw
    except (TypeError, ValueError):
        pass
    return raw


def tuya_mode_values(roles: dict[str, dict[str, Any]]) -> list[str]:
    info = roles.get("mode")
    if not info:
        return []
    rng = (info.get("values") or {}).get("range")
    return [str(x) for x in rng] if isinstance(rng, list) else []


def tuya_modes(roles: dict[str, dict[str, Any]]) -> dict[str, str]:
    """SmartThings thermostatMode -> Tuya mode value (the first Tuya value wins when two map to the same mode)."""
    out: dict[str, str] = {}
    for val in tuya_mode_values(roles):
        st = TUYA_MODE_TO_ST.get(val.lower())
        if st and st not in out:
            out[st] = val
    return out


def tuya_kind(d: dict[str, Any], roles: dict[str, dict[str, Any]]) -> str:
    """tuya_thermostat (a thermostat category, or a set temperature with modes) or tuya_heater (on/off, maybe a
    room temperature and a set temperature, like an infrared panel). Config "type" decides when set."""
    want = str(d.get("type") or "").lower()
    if want in ("thermostat", "heater"):
        return "tuya_" + want
    cat = str(d.get("category") or "").lower()
    if "temp_set" in roles and (cat in TUYA_THERMOSTAT_CATS or (not cat and "mode" in roles)):
        return "tuya_thermostat"
    return "tuya_heater"


def tuya_state(kind: str, roles: dict[str, dict[str, Any]], dps: dict[str, Any]) -> dict[str, Any]:
    """What the Edge driver gets for one Tuya device, from its DP values."""
    unit_f = _tuya_unit_f(roles, dps)

    def val(role):
        r = roles.get(role)
        return dps.get(r["dp"]) if r else None

    def temp(role):
        r = roles.get(role)
        return tuya_decode_temp(dps.get(r["dp"]), r, unit_f) if r and r["dp"] in dps else None

    st: dict[str, Any] = {}
    on = val("switch")
    st["power"] = "off" if on is False else "on"
    for key, role in (("temperature", "temp_current"), ("setpoint", "temp_set")):
        t = temp(role)
        if t is not None:
            st[key] = t
    rng = tuya_setpoint_range(roles, dps)
    if rng:
        st["setpointRange"], st["setpointStep"] = [rng[0], rng[1]], rng[2]
    if kind == "tuya_heater":
        st["hasSetpoint"] = "temp_set" in roles
        return st
    floor = temp("temp_floor")
    st["hasFloor"] = "temp_floor" in roles
    if floor is not None:
        st["floorTemperature"] = floor
    lock = val("child_lock")
    st["hasChildLock"] = "child_lock" in roles
    if isinstance(lock, bool):
        st["childLock"] = lock
    eco = val("eco")
    if isinstance(eco, bool):
        st["eco"] = eco
    modes = tuya_modes(roles)
    supported = (["off"] if "switch" in roles else []) + [m for m in modes]
    if "eco" in roles and "eco" not in supported:
        supported.append("eco")
    if "heat" not in supported:
        supported.insert(1 if supported[:1] == ["off"] else 0, "heat")  # no manual mode: heat means on
    st["supportedModes"] = supported
    raw = val("mode")
    st["tuyaMode"] = None if raw is None else str(raw)
    if st["power"] == "off":
        st["mode"] = "off"
    elif eco is True:
        st["mode"] = "eco"
    else:
        st["mode"] = TUYA_MODE_TO_ST.get(str(raw or "").lower(), "heat")
    ws = val("work_state")
    if ws is not None:
        # a device can name its own heating values ("heating" in the config dps override), e.g. a floor
        # thermostat that reports "heating" while the relay is on and "warming" while it waits (seen 2026-11-09)
        own = ((roles.get("work_state") or {}).get("values") or {}).get("heating")
        heating = str(ws).lower() in ({str(x).lower() for x in own} if isinstance(own, list) else TUYA_HEATING)
        st["operatingStateFrom"] = "device"
    else:
        # no valve or work state DP: an estimate from room and set temperature
        t = st.get("floorTemperature") if st.get("temperature") is None else st.get("temperature")
        heating = t is not None and st.get("setpoint") is not None and t < st["setpoint"]
        st["operatingStateFrom"] = "estimate"
    st["operatingState"] = "heating" if st["power"] == "on" and heating else "idle"
    return st


def tuya_command(cmd: str, value: Any, roles: dict[str, dict[str, Any]], dps: dict[str, Any]) -> dict[str, Any]:
    """The DP values to send for a command from SmartThings (raises ValueError for what the device can not do)."""
    def need(role):
        if role not in roles:
            raise ValueError(f"this device has no {role.replace('_', ' ')}")
        return roles[role]["dp"]

    def on_too(out):
        if "switch" in roles and dps.get(roles["switch"]["dp"]) is False:
            out[roles["switch"]["dp"]] = True
        return out

    if cmd in ("on", "off"):
        return {need("switch"): cmd == "on"}
    if cmd == "setpoint":
        try:
            c = float(value)
        except (TypeError, ValueError):
            raise ValueError("setpoint must be a number (°C)") from None
        return {need("temp_set"): tuya_encode_temp(c, roles, dps)}
    if cmd in ("child_lock", "eco"):
        on = value is True or str(value).lower() in ("1", "true", "on", "locked")
        return {need(cmd): on}
    if cmd == "mode":
        m = str(value or "")
        if m == "off":
            return {need("switch"): False}
        modes = tuya_modes(roles)
        out: dict[str, Any] = {}
        if m == "eco" and "eco" not in modes:
            out[need("eco")] = True
            return on_too(out)
        if m in modes:
            out[need("mode")] = modes[m]
        elif m != "heat":
            raise ValueError(f"mode {m} not supported by this device")
        eco = roles.get("eco")
        if eco and dps.get(eco["dp"]) is True and m != "eco":
            out[eco["dp"]] = False
        return on_too(out)
    raise ValueError(f"unsupported command {cmd}")


def tuya_devices(t: dict[str, Any]) -> list[dict[str, Any]]:
    """Devices from the cloud fetch and the manual list in config (same id: the manual fields win when set)."""
    by_id: dict[str, dict[str, Any]] = {}
    for d in list(t.get("cloud_devices") or []) + list(t.get("devices") or []):
        if not isinstance(d, dict) or not d.get("id"):
            continue
        cur = by_id.setdefault(str(d["id"]), {})
        cur.update({k: v for k, v in d.items() if v not in (None, "", "auto")})
    ips = t.get("ips") or {}
    out = []
    for dev_id, d in by_id.items():
        d["id"] = dev_id
        if not d.get("key") or d.get("sub"):  # a device behind a gateway has no local key of its own
            continue
        found = ips.get(dev_id) or {}
        d.setdefault("found_ip", found.get("ip"))
        d.setdefault("found_version", found.get("version"))
        out.append(d)
    return out


def tuya_cloud_fetch(region: str, api_key: str, api_secret: str) -> list[dict[str, Any]]:
    """One call to the Tuya IoT Platform: devices with their local keys and DP mapping (blocking)."""
    import tinytuya
    try:
        cloud = tinytuya.Cloud(apiRegion=region, apiKey=api_key, apiSecret=api_secret)
    except TypeError:
        raise ValueError("Access ID and Access Secret are required") from None
    if getattr(cloud, "error", None):
        raise ValueError("Tuya cloud refused the login: " + str((cloud.error or {}).get("Payload") or cloud.error)[:200])
    devs = cloud.getdevices(verbose=False, include_map=True)
    if isinstance(devs, dict):
        raise ValueError("Tuya cloud: " + str(devs.get("Payload") or devs.get("Error") or devs)[:200])
    keep = ("id", "name", "key", "category", "product_id", "product_name", "mapping", "sub", "mac")
    return [{k: d[k] for k in keep if k in d} for d in devs or [] if isinstance(d, dict) and d.get("id")]


class TuyaLocal:
    """Tuya WiFi devices on the LAN (tinytuya). Devices: config "tuya": {"cloud_devices": [...]} (filled by Fetch
    devices on the setup page) and/or {"devices": [{id, key, name, ip, version, dps}]} by hand; ip and version
    "auto" are found with a UDP broadcast scan and kept in "ips". One local call at a time per device, in a thread
    (tinytuya blocks). Local keys never go to the log, the setup page or SmartThings."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.t = dict(cfg.get("tuya") or {})
        self.devices = tuya_devices(self.t)
        self.locks: dict[str, asyncio.Lock] = {}
        self.conns: dict[str, Any] = {}
        self.dps: dict[str, dict[str, Any]] = {}
        self.roles: dict[str, dict[str, dict[str, Any]]] = {}
        self.kinds: dict[str, str] = {}
        self.wake: dict[str, asyncio.Event] = {}
        self.fails: dict[str, int] = {}
        self.scan_lock = asyncio.Lock()
        self.last_scan = -1e9
        self.alias: dict[str, str] = {}
        self.last_set: dict[str, float] = {}
        self.fast: dict[str, int] = {}

    def dev_id(self, tuya_id: str) -> str:
        """SmartThings key of a device. "st_key" (manual "devices" list in config) keeps the SmartThings device,
        its name, room and routines when the device got a new Tuya id (removed and paired again in the app)."""
        return "tuya-" + str(self.alias.get(tuya_id) or tuya_id)

    async def _call(self, fn, *args, timeout: float = TUYA_TIMEOUT):
        return await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(None, fn, *args), timeout)

    async def fetch_cloud(self) -> int:
        """Fetch the device list, local keys and DP mapping once and keep them in config.json."""
        t = self.t
        TUYA.update(fetching=True, error=None)
        try:
            devs = await self._call(tuya_cloud_fetch, str(t.get("region") or "eu"), str(t["api_key"]),
                                    str(t["api_secret"]), timeout=120)
        except Exception as ex:  # noqa: BLE001
            TUYA.update(fetching=False, error=safe_err(ex))
            log.warning("[tuya] fetching the devices from the Tuya cloud failed: %s", safe_err(ex))
            cfg = load_config()
            cfg.setdefault("tuya", {}).pop("fetch", None)
            save_config(cfg)
            return 0
        cfg = load_config()
        tc = cfg.setdefault("tuya", {})
        tc["cloud_devices"] = devs
        tc["fetched"] = int(time.time())
        tc.pop("fetch", None)
        save_config(cfg)
        self.t = dict(tc)
        TUYA.update(fetching=False, fetched=tc["fetched"], error=None)
        log.info("[tuya] %d device(s) fetched from the Tuya cloud: %s", len(devs),
                 ", ".join(f"{d.get('name')} ({d.get('category') or '?'})" for d in devs))
        return len(devs)

    def _scan(self, wanted: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        from tinytuya import scanner
        found = scanner.devices(verbose=False, scantime=TUYA_SCAN_SECS, color=False, poll=False, forcescan=False,
                                byID=True, discover=True, wantids=[d["id"] for d in wanted],
                                tuyadevices=[{"id": d["id"], "key": d["key"], "name": d.get("name", "")}
                                             for d in wanted])
        return {k: v for k, v in (found or {}).items() if isinstance(v, dict) and v.get("ip")}

    async def discover(self, force: bool = False) -> None:
        """UDP broadcast scan for the devices with ip or version "auto"; found addresses are kept in config."""
        async with self.scan_lock:
            if not force and time.monotonic() - self.last_scan < TUYA_RESCAN:
                return
            self.last_scan = time.monotonic()
            wanted = [d for d in self.devices if not d.get("ip") or not d.get("version")]
            if not wanted:
                return
            try:
                found = await self._call(self._scan, wanted, timeout=TUYA_SCAN_SECS + 20)
            except Exception as ex:  # noqa: BLE001
                log.warning("[tuya] scan: %s", safe_err(ex))
                return
            TUYA["found"] = len(found)
            if not found:
                log.info("[tuya] scan found none of %d device(s) (needs UDP 6666/6667/7000 from the devices: same "
                         "network, Docker with host networking)", len(wanted))
                return
            cfg = load_config()
            ips = cfg.setdefault("tuya", {}).setdefault("ips", {})
            changed = False
            for d in wanted:
                f = found.get(d["id"])
                if not f:
                    continue
                new = {"ip": str(f["ip"]), "version": str(f.get("version") or "")}
                if d.get("found_ip") != new["ip"] or str(d.get("found_version")) != new["version"]:
                    log.info("[tuya] %s at %s (protocol %s)", d.get("name") or mask(d["id"]), new["ip"],
                             new["version"] or "?")
                    self._drop(d["id"])  # connect again at the new address
                d["found_ip"], d["found_version"] = new["ip"], new["version"]
                if ips.get(d["id"]) != new:
                    ips[d["id"]] = new
                    changed = True
            if changed:
                save_config(cfg)

    @staticmethod
    def address(d: dict[str, Any]) -> tuple[str | None, str | None]:
        return (d.get("ip") or d.get("found_ip") or None), str(d.get("version") or d.get("found_version") or "") or None

    def _device(self, d: dict[str, Any]):
        """The tinytuya device, kept open between calls (persistent socket); made again after an error."""
        dev = self.conns.get(d["id"])
        if dev is None:
            import tinytuya
            ip, ver = self.address(d)
            if not ip:
                raise ConnectionError("address not found yet (scan)")
            dev = tinytuya.Device(d["id"], address=ip, local_key=d["key"], version=float(ver or 3.3), persist=True,
                                  connection_timeout=5, connection_retry_limit=2, connection_retry_delay=1)
            self.conns[d["id"]] = dev
        return dev

    def _drop(self, tuya_id: str) -> None:
        dev = self.conns.pop(tuya_id, None)
        if dev is not None:
            try:
                dev.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _check(resp: Any) -> dict[str, Any]:
        """tinytuya returns errors as {"Error", "Err"} instead of raising."""
        if isinstance(resp, dict) and resp.get("Error"):
            code = str(resp.get("Err") or "")
            hint = " (wrong local key or protocol version?)" if code in ("914", "904") else ""
            raise ConnectionError(f"{resp['Error']} {code}".strip() + hint)
        return resp if isinstance(resp, dict) else {}

    def _status(self, d: dict[str, Any]) -> dict[str, Any]:
        return self._check(self._device(d).status())

    def _set(self, d: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
        dev = self._device(d)
        if len(values) == 1:
            dp, v = next(iter(values.items()))
            return self._check(dev.set_value(dp, v))
        return self._check(dev.set_multiple_values(values))

    def _update(self, d: dict[str, Any], resp: dict[str, Any]) -> None:
        tid = d["id"]
        new = resp.get("dps")
        if isinstance(new, dict):
            self.dps.setdefault(tid, {}).update({str(k): v for k, v in new.items()})
        # raw data points and their codes for the setup page, to check or fix the mapping (no keys in here)
        m = d.get("mapping") if isinstance(d.get("mapping"), dict) else {}
        TUYA.setdefault("raw", {})[self.dev_id(tid)] = ", ".join(
            f"{k}{'=' + str((m.get(k) or {}).get('code')) if isinstance(m.get(k), dict) and m[k].get('code') else ''}: {v}"
            for k, v in sorted((self.dps.get(tid) or {}).items(), key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 999))
        st = tuya_state(self.kinds[tid], self.roles[tid], self.dps.get(tid) or {})
        REG.upsert(self.dev_id(tid), self.kinds[tid], str(d.get("name") or "Tuya"), st, online=True)

    async def read(self, d: dict[str, Any]) -> None:
        tid = d["id"]
        async with self.locks[tid]:
            try:
                resp = await self._call(self._status, d)
            except BaseException:
                self._drop(tid)
                raise
            self._update(d, resp)

    def _command(self, d: dict[str, Any]):
        tid = d["id"]

        async def handler(cmd: str, value: Any) -> None:
            if cmd == "refresh":
                self.wake[tid].set()
                return
            values = tuya_command(cmd, value, self.roles[tid], self.dps.get(tid) or {})
            if not values:  # already so (e.g. heat on a device that is on and has no modes)
                return
            async with self.locks[tid]:
                # a panel ignores a command that comes within a second of the one before (seen 22-12-2026)
                await asyncio.sleep(max(0.0, self.last_set.get(tid, -1e9) + 1.5 - time.monotonic()))
                self.last_set[tid] = time.monotonic()
                try:
                    resp = await self._call(self._set, d, values)
                except BaseException:
                    self._drop(tid)
                    raise
                # the answer has the changed DPs; show them now, the next status read confirms the rest
                if not isinstance(resp.get("dps"), dict):
                    resp = {"dps": values}
                self._update(d, resp)
            log.info("[tuya] %s %s %s", d.get("name") or mask(tid), cmd, "" if value is None else value)
            self.fast[tid] = 3   # the first answers can still hold the old values: read a few times
            self.wake[tid].set()
        return handler

    def _info(self, d: dict[str, Any]) -> str:
        ip, ver = self.address(d)
        roles = self.roles.get(d["id"]) or {}
        codes = ", ".join(f"{r} {roles[r]['code']} (DP {roles[r]['dp']})" for r in TUYA_ROLES if r in roles)
        return (f"{ip or 'address not found yet'}, protocol {ver or '?'}, category {d.get('category') or '?'}; "
                f"{codes or 'no data points known'}")

    def add(self, d: dict[str, Any]) -> str:
        """Register a device: its data points by function code, its kind and its command handler."""
        tid = d["id"]
        if d.get("st_key"):
            self.alias[tid] = str(d["st_key"])
        self.roles[tid] = tuya_roles(tuya_functions(d.get("mapping")), d.get("dps"))
        kind = self.kinds[tid] = tuya_kind(d, self.roles[tid])
        self.locks[tid] = asyncio.Lock()
        self.wake[tid] = asyncio.Event()
        REG.upsert(self.dev_id(tid), kind, str(d.get("name") or "Tuya " + mask(tid)), {}, online=False,
                   handler=self._command(d))
        return tid

    async def poll_once(self, d: dict[str, Any]) -> float:
        """One status read. Offline after TUYA_OFFLINE_AFTER failures in a row; returns the seconds until the
        next read (30 s with a few seconds jitter, longer after failures)."""
        tid = d["id"]
        dev_id = self.dev_id(tid)
        name = str(d.get("name") or "Tuya " + mask(tid))
        if not self.address(d)[0]:
            await self.discover()
        try:
            await self.read(d)
            if self.fails.get(tid):
                log.info("[tuya] %s: answering again", name)
            self.fails[tid] = 0
        except Exception as ex:  # noqa: BLE001
            n = self.fails[tid] = self.fails.get(tid, 0) + 1
            log.info("[tuya] %s: %s (%d in a row)", name, safe_err(ex) or type(ex).__name__, n)
            if n >= TUYA_OFFLINE_AFTER and dev_id in REG.devices:
                REG.devices[dev_id]["online"] = False
            if n >= 2 and not d.get("ip"):
                await self.discover()  # the router may have given it another address
        REG.info[dev_id] = self._info(d)
        n = self.fails.get(tid, 0)
        return TUYA_POLL + random.uniform(-3, 3) if not n else min(300, TUYA_POLL * 2 ** min(n - 1, 4))

    async def _run_one(self, d: dict[str, Any]) -> None:
        tid = self.add(d)
        wake = self.wake[tid]
        await asyncio.sleep(random.uniform(0, 5))  # not all devices at the same moment
        while True:
            wait = await self.poll_once(d)
            if self.fast.get(tid, 0) > 0:
                self.fast[tid] -= 1
                wait = min(wait, 3)
            try:
                await asyncio.wait_for(wake.wait(), wait)
                await asyncio.sleep(1)
            except asyncio.TimeoutError:
                pass
            wake.clear()

    async def run(self) -> None:
        logging.getLogger("tinytuya").setLevel(logging.WARNING)  # its debug lines can carry the local key
        if tuya_cloud_configured(self.t) and (self.t.get("fetch") or not self.t.get("cloud_devices")):
            await self.fetch_cloud()
            self.devices = tuya_devices(self.t)
        if not self.devices:
            if tuya_cloud_configured(self.t) or self.t.get("devices"):
                log.info("[tuya] no devices with a local key (fetch devices on the setup page)")
            return
        log.info("[tuya] %d device(s): %s", len(self.devices),
                 ", ".join(f"{d.get('name') or mask(d['id'])} ({d.get('category') or '?'})" for d in self.devices))
        if any(not d.get("ip") or not d.get("version") for d in self.devices):
            await self.discover(force=True)
        await asyncio.gather(*(self._run_one(d) for d in self.devices))


def _ss_short(v: Any, n: int = 600) -> str:
    t = json.dumps(v, default=lambda o: o.hex() if isinstance(o, (bytes, bytearray)) else str(o))
    return t if len(t) <= n else t[:n] + "..."


def samsung_probe(host: str) -> int:
    """Read-only check whether a Samsung appliance accepts a local session: finds the DTLS port, does one
    handshake with the client certificate and reads a few state resources (never /oic/sec/*)."""
    import cbor2
    from smartthings_local.protocol import dtls_probe, ocf_discovery
    from smartthings_local.protocol.auth import CertificateAuth
    from smartthings_local.protocol.dtls_session import DtlsCoapSession
    cert_p, key_p = samsung_cert()
    print(f"[samsung] {host}: client certificate {cert_p}")
    ports: list[int] = []
    try:
        disc = ocf_discovery.discover_ocf_secure_ports(host)
        print(f"[samsung] OCF directory (udp 5683): {disc!r}")
        ports = [int(x) for x in (getattr(disc, "ports", None) or []) if isinstance(x, int)]
    except Exception as ex:  # noqa: BLE001
        print(f"[samsung] OCF directory: {ex!r}")
    live = dtls_probe.probe_dtls_ports(host, ports + [p for p in SS_PORTS if p not in ports])
    print(f"[samsung] DTLS probe: outcome={live.outcome} selected={live.selected_port} "
          f"responders={live.responder_ports}")
    port = live.selected_port or (live.responder_ports[0] if live.responder_ports else None)
    if not port:
        print("[samsung] no DTLS server found (appliance off, asleep or not on this network)")
        return 1
    try:
        diag = dtls_probe.diagnose_dtls_handshake(host, port, cert_path=str(cert_p), key_path=str(key_p))
        print(f"[samsung] handshake: {diag!r}")
    except Exception as ex:  # noqa: BLE001
        print(f"[samsung] handshake diagnostic: {ex!r}")
    sess = DtlsCoapSession(host, port, auth=CertificateAuth.from_files(str(cert_p), str(key_p)))
    ok = 0
    try:
        sess.connect(timeout=12.0)
        sess.start_reader()
        for path in (["oic", "d"], ["operational", "state", "vs", "0"], ["power", "vs", "0"], ["power", "0"],
                     ["remotectrl", "vs", "0"], ["course", "vs", "0"], ["st", "washercourse", "vs", "0"],
                     ["washer", "vs", "0"], ["kidslock", "vs", "0"]):
            try:
                code, body = sess.get(path)
                try:
                    val = cbor2.loads(body) if body else None
                except Exception:  # noqa: BLE001
                    val = body
                print(f"[samsung] GET /{'/'.join(path)}: {code} {_ss_short(val)}")
                if str(code) in ("2.05", "69") or getattr(code, "name", "") == "CONTENT":
                    ok += 1
            except Exception as ex:  # noqa: BLE001
                print(f"[samsung] GET /{'/'.join(path)}: {ex!r}")
    except Exception as ex:  # noqa: BLE001
        print(f"[samsung] session: {ex!r}")
    finally:
        try:
            sess.close()
        except Exception:  # noqa: BLE001
            pass
    print(f"[samsung] result: {ok} resource(s) read")
    return 0 if ok else 2


# ---------------------------------------------------------------- HTTPS for the setup page (self-signed)

def _local_ips() -> list[str]:
    ips = {"127.0.0.1"}
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))  # no packet is sent; picks the LAN interface
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        ips.update(a for a in socket.gethostbyname_ex(socket.gethostname())[2] if not a.startswith("169.254."))
    except OSError:
        pass
    return sorted(ips)


def setup_tls(data_dir: Path):
    """SSL context for the setup page with a self-signed certificate (made once, kept in the data folder).
    Returns (context, SHA-256 fingerprint) or (None, error)."""
    import ssl
    cert, key = data_dir / "setup-cert.pem", data_dir / "setup-key.pem"
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        if not (cert.exists() and key.exists()):
            k = ec.generate_private_key(ec.SECP256R1())
            name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Stoeckie Bridge " + socket.gethostname())])
            alt = [x509.DNSName("localhost")] + [x509.IPAddress(ipaddress.ip_address(i)) for i in _local_ips()]
            now = dt.datetime.now(dt.timezone.utc)
            c = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(k.public_key())
                 .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
                 .not_valid_after(now + dt.timedelta(days=3650))
                 .add_extension(x509.SubjectAlternativeName(alt), critical=False)
                 .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                 .sign(k, hashes.SHA256()))
            key.write_bytes(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()))
            cert.write_bytes(c.public_bytes(serialization.Encoding.PEM))
            log.info("[https] new self-signed certificate for %s", ", ".join(_local_ips()))
        c = x509.load_pem_x509_certificate(cert.read_bytes())
        fp = c.fingerprint(hashes.SHA256()).hex(":").upper()
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(cert), str(key))
        return ctx, fp
    except Exception as ex:  # noqa: BLE001
        return None, str(ex)


# ---------------------------------------------------------------- LAN HTTP API

SETUP_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Stoeckie Bridge setup</title>{refresh}
<style>
:root{--bg:#f2f2f6;--card:#fff;--text:#1c1c1e;--sub:#6e6e73;--line:#e3e3e8;--accent:#3e6ae1;--warn:#e5484d;--field:#f2f2f6}
@media (prefers-color-scheme:dark){:root{--bg:#000;--card:#1c1c1e;--text:#f2f2f2;--sub:#9a9aa0;--line:#2c2c2e;
--accent:#4f7cff;--warn:#ff6b6b;--field:#2c2c2e}}
*{box-sizing:border-box}body{font:16px system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);
color:var(--text);max-width:680px;margin:0 auto;padding:20px 16px 48px}
a{color:var(--accent);text-decoration:none}h1{font-size:26px;margin:8px 4px 4px}h1 small{font-size:15px;color:var(--sub);
font-weight:400}.intro{color:var(--sub);font-size:14px;margin:0 4px 18px}
h2.g{font-size:14px;font-weight:600;color:var(--sub);text-transform:uppercase;letter-spacing:.04em;margin:30px 8px 8px}
.card{background:var(--card);border-radius:22px;padding:18px 20px;margin:0 0 12px}
.card h3{font-size:19px;margin:0 0 4px}.list{background:var(--card);border-radius:22px;padding:4px 20px;margin:0 0 8px}
.item{display:flex;align-items:center;gap:12px;padding:13px 0;border-bottom:1px solid var(--line);color:var(--text)}
.item:last-child{border-bottom:0}.item .t{flex:1}.item b{display:block;font-weight:600}
.item .t span{display:block;color:var(--sub);font-size:14px;margin-top:2px}.item.bad .t span{color:var(--warn);font-weight:600}
.item .go{color:var(--sub);font-size:22px;line-height:1}.item:hover b,.item:active b{color:var(--accent)}
.st{color:var(--sub);font-size:14px;line-height:1.5;padding:0 0 12px;margin:0 0 12px;border-bottom:1px solid var(--line)}
.st.bad{color:var(--warn)}.card p{font-size:14px;line-height:1.5}
label{display:block;margin:14px 0 6px;font-size:14px;font-weight:600}
input,textarea,select{width:100%;padding:12px 14px;border:0;border-radius:14px;background:var(--field);color:var(--text);
font:15px system-ui,sans-serif}textarea{height:90px}
button{margin-top:16px;padding:12px 22px;font-size:16px;font-weight:600;border:0;border-radius:999px;background:var(--accent);
color:#fff}.step{border:1px solid var(--line);border-radius:16px;padding:14px 16px;margin:12px 0}.step.active{border:2px solid var(--accent)}
.step.off{opacity:.55}.step.done summary b::after{content:"  \\2713 done (tap to change)";color:var(--accent);font-weight:400}
summary{cursor:pointer}.hint{color:var(--sub);font-size:13px}
a.btn{display:inline-block;margin-top:8px;padding:12px 22px;font-weight:600;border-radius:999px;background:var(--accent);
color:#fff}.sect{font-size:22px;margin:44px 4px -10px}form+form{margin-top:6px;padding-top:6px;border-top:1px solid var(--line)}.top{font-size:13px;margin:14px 0 0}
.part{display:none}.part:target,.part:has(:target){display:block}.parts>h2{display:none}
details:not([open])>:not(summary){display:none}.back{font-size:13px;margin:0 0 12px}
body:has(.part:target) .ov,body:has(.part :target) .ov{display:none}
</style></head><body>
<h1 id="top">Stoeckie Bridge <small>{version}</small></h1>
<div class="ov"><p class="intro">Everything you enter here is stored only locally, in config.json on this computer. Tap a part to open its status and settings.</p>
{status}</div>
<div class="parts">
<h2 class="g">Connections</h2>
<div class="card part" id="hub"><h3>SmartThings hub</h3>
{st_hub}
<p>Until a hub is paired the bridge does not serve your devices on the LAN. After pairing it only accepts signed
requests from the paired hub. Press Pair; within a minute your hub shows up here with its IP address. Check that it
is your hub (SmartThings app, hub details, or your router) and press Allow (driver Stoeckie Bridge 2026-11-02b or
newer).</p>
{pair_requests}
<form method="post"><input type="hidden" name="section" value="api_pair">
<button type="submit">Pair (open for 5 minutes)</button></form>
<form method="post"><input type="hidden" name="section" value="api_new_token">
<button type="submit">New token (pair all hubs again)</button></form>
<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
<h2 class="g">Climate</h2>
<div class="card part" id="fglair"><h3>Fujitsu air conditioners (FGLair)</h3>
{st_fglair}
<p>Email and password of the FGLair app.</p>
<form method="post"><input type="hidden" name="section" value="fglair">
<label>Email</label><input name="username" type="email" autocomplete="username" autocapitalize="none" required>
<label>Password</label><input name="password" type="password" autocomplete="current-password" required>
<label>Region</label><select name="region"><option value="eu">Europe</option><option value="default">Other (Americas, Asia)</option>
<option value="cn">China</option></select>
<button type="submit">Save FGLair and connect</button></form>
<form method="post"><input type="hidden" name="section" value="fglair_settings">
<label>Update the air conditioners every (seconds, 30 to 600)</label>
<input name="poll_seconds" type="number" min="30" max="600" value="{fglair_poll}" required>
<button type="submit">Save setting</button></form>
<p>Also available per air conditioner in the SmartThings app (Settings).</p>
<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
<div class="card part" id="tuya"><h3>Tuya / Smart Life thermostats and heaters (local, optional)</h3>
{st_tuya}
<p>Thermostats and heaters from the Smart Life (or Tuya Smart) app, controlled on the LAN. On <b>iot.tuya.com</b>
create a cloud project (data center of your app account, e.g. Central Europe), link your Smart Life app account
with its QR code (Devices, Link App Account) and copy the Access ID and Access Secret from the project overview.
The bridge asks the Tuya cloud once for your devices, their local keys and data points; after that everything is
local. Keys stay in config.json and are never shown here.</p>
<p>{tuya_saved}</p>
<form method="post"><input type="hidden" name="section" value="tuya">
<label>Access ID</label><input name="api_key" type="text" autocomplete="username" autocapitalize="none" required>
<label>Access Secret</label><input name="api_secret" type="password" autocomplete="current-password" required>
<label>Region (data center)</label><select name="region"><option value="eu"{tuya_r_eu}>Europe</option>
<option value="us"{tuya_r_us}>Americas</option><option value="cn"{tuya_r_cn}>China</option>
<option value="in"{tuya_r_in}>India</option></select>
<button type="submit">Save Tuya and fetch devices</button></form>
<form method="post"><input type="hidden" name="section" value="tuya_fetch">
<button type="submit">Fetch devices again (new device, new key after a reset)</button></form>
<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
{heatplan_card}{weatherboost_card}<h2 class="g">Home</h2>
<div class="card part" id="velux"><h3>VELUX ACTIVE departure mode (optional)</h3>
{st_velux}
<p>To lock and unlock (departure mode: all windows and blinds blocked) from SmartThings.
The windows themselves keep running locally over HomeKit. Email and password of the VELUX ACTIVE app.</p>
<form method="post"><input type="hidden" name="section" value="velux">
<label>Email</label><input name="username" type="email" autocomplete="username" autocapitalize="none" required>
<label>Password</label><input name="password" type="password" autocomplete="current-password" required>
<button type="submit">Save VELUX and connect</button></form>
<p>Unlocking must be signed with a key from the gateway. Once: enter the IP of the VELUX gateway,
click Pair gateway, wait until the light on the gateway blinks and then press the button on the gateway within 3 minutes.</p>
<form method="post"><input type="hidden" name="section" value="velux_pair">
<label>IP of the VELUX gateway</label><input name="gateway_ip" value="{velux_ip}" required>
<button type="submit">Pair gateway</button></form>
<form method="post"><input type="hidden" name="section" value="velux_settings">
<label>Update departure mode and rain sensor every (seconds, 30 to 600)</label>
<input name="poll_seconds" type="number" min="30" max="600" value="{velux_poll}" required>
<button type="submit">Save setting</button></form>
<p>Also available on VELUX departure mode in the SmartThings app (Settings).</p><p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
<div class="card part" id="rain"><h3>Rain radar (optional)</h3>
{st_rain}
<p>Rain now and in the next 2 hours around your home, with a radius. Buienradar in the Netherlands and Belgium,
Open-Meteo everywhere else. Also available on the Buienradar device in SmartThings
(switch it on with the setting Buienradar on the Stoeckie Bridge device). The last change wins.</p>
<form method="post"><input type="hidden" name="section" value="buienradar">
<label>Postcode (NL)</label><input name="postcode" value="{rain_pc}" placeholder="1234AB">
<label>House number (NL)</label><input name="housenumber" value="{rain_nr}" placeholder="12">
<label>Or address (any country: street number, city, country)</label><input name="address" value="{rain_addr}" placeholder="Rue de la Loi 16, Brussels, Belgium">
<label>Or latitude, longitude</label><input name="location" value="{rain_loc}" placeholder="52.37, 4.89">
<label>Source</label><select name="provider"><option value="auto"{rain_p_auto}>Automatic (Buienradar in NL/BE, otherwise Open-Meteo)</option>
<option value="buienradar"{rain_p_buienradar}>Buienradar (NL/BE, radar, 5 minutes)</option>
<option value="openmeteo"{rain_p_openmeteo}>Open-Meteo (worldwide, 15 minutes)</option></select>
<label>Radius in meters (0 = only this address, max 25000)</label><input name="radius_m" type="number" min="0" max="25000" value="{rain_radius}">
<label>Rain from (mm/h)</label><input name="threshold" value="{rain_thr}">
<button type="submit">Save rain radar</button></form>
<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
{home_cards}<h2 class="g">Appliances</h2>
<div class="card part" id="aeg"><h3>AEG / Electrolux dryer</h3>
{st_aeg}
<p>On <b>developer.electrolux.one</b> (sign in with your AEG / Electrolux account) create an API key and generate
an access token and a refresh token.</p>
<form method="post"><input type="hidden" name="section" value="aeg">
<label for="aeg_api_key">API key</label><input id="aeg_api_key" name="api_key" type="password" autocomplete="current-password" required>
<label for="access_token">Access token</label><textarea id="access_token" name="access_token" autocomplete="off" required></textarea>
<label for="refresh_token">Refresh token</label><textarea id="refresh_token" name="refresh_token" autocomplete="off" required></textarea>
<p class="hint">Password manager: the API key is the password; for the two tokens make custom fields named access_token and refresh_token.</p>
<button type="submit">Save AEG and connect</button></form>
<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
<div class="card part" id="homeconnect"><h3>Home Connect dishwasher and oven (local, optional)</h3>
{st_homeconnect}
<p>Set up with the profile files of the Home Connect Profile Downloader in the folder homeconnect next to the bridge (see the README); nothing to enter here.</p>
<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
<div class="card part" id="samsung"><h3>Samsung washer (local, experimental)</h3>
{st_samsung}
<p>Set up in config.json (see the README); nothing to enter here.</p>
<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
<div class="card part" id="irobot"><h3>iRobot favorites (optional)</h3>
{st_irobot}
<p>Email and password of the iRobot app. The bridge only reads the names and rooms of your favorites,
twice a day, for the Roomba driver on the hub. The robot itself is controlled locally.</p>
<form method="post"><input type="hidden" name="section" value="irobot">
<label>Email</label><input name="username" type="email" autocomplete="username" autocapitalize="none" required>
<label>Password</label><input name="password" type="password" autocomplete="current-password" required>
<label>Country (2 letters)</label><input name="country" value="NL" maxlength="2" required>
<button type="submit">Save iRobot and connect</button></form>
<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
<h2 class="g">Voice</h2>
<div class="card part" id="echo"><h3>Amazon Echo (optional, unofficial)</h3>
{st_echo}
<p>Let SmartThings routines make an Echo speak, announce, set its volume or run anything you can say to Alexa
("play Radio 538"). Amazon has no official API for this: the bridge uses the Alexa website, like Alexa Media Player
in Home Assistant, and it can stop working when Amazon changes it. Afterwards only a login token is kept.</p>
<p><b>The login has two steps.</b></p>
<div class="step{echo_s1}"><details{echo_s1_open}><summary><b>Step 1 of 2: your Amazon account</b></summary>
<form method="post"><input type="hidden" name="section" value="echo">
<label>Amazon email</label><input name="email" type="email" autocomplete="username" autocapitalize="none" required>
<label>Password (optional: leave empty to type it at Amazon in step 2; not kept)</label><input name="password" type="password" autocomplete="current-password">
<label>Authenticator app key (recommended)</label><input name="otp_secret" autocomplete="off">
<p class="hint">You need Amazon 2-step verification with a code: a passkey does not work through the bridge (it only
works on amazon.com itself). Best is an authenticator app: add one at Amazon (Login &amp; security, 2-Step
Verification, Add new app, Can't scan the barcode) and paste that key here, the bridge then fills in the code itself.
A code by SMS may work too, but did not always arrive in tests.</p>
<label>Amazon site of your Alexa account</label><select name="url">{echo_domains}</select>
<button type="submit">Continue to step 2</button></form></details></div>
<div class="step{echo_s2}" id="echo2"><b>Step 2 of 2: log in at Amazon</b>
{echo_link}</div>
<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
<h2 class="g">Network</h2>
<div class="card part" id="unifi"><h3>UniFi firewall switches (local, optional)</h3>
{st_unifi}
<p>A switch in SmartThings for a firewall policy of your UniFi console, for example to let devices that are normally
kept off the internet reach it for a while (to use their own app). On = a block policy paused (an allow policy:
enabled). After the set minutes the bridge puts the policy back by itself. Only on your own network: the bridge talks
to the console directly.</p>
<p>Make the API key in UniFi Network: <b>Settings, Control Plane, Integrations, Create API Key</b> (keep the
description short). The key has the rights of the user who makes it: use a local user with only the Network
application, no access from the cloud. {unifi_saved}</p>
<form method="post"><input type="hidden" name="section" value="unifi">
<label>Console address (IP)</label><input name="host" value="{unifi_host}" placeholder="192.168.1.1" required>
<label>API key</label><input name="api_key" type="password" autocomplete="current-password" required>
<label>Site (empty = default)</label><input name="site" value="{unifi_site}">
<button type="submit">Save UniFi and connect</button></form>
{unifi_switches}
<form method="post"><input type="hidden" name="section" value="unifi_add">
<label>Add a switch for the policy</label><select name="id">{unifi_options}</select>
<label>Back to normal after (minutes, 0 = never)</label><input name="minutes" type="number" min="0" max="1440" value="60" required>
<label>Name in SmartThings (empty = UniFi + the policy name)</label><input name="name" maxlength="50">
<button type="submit">Add switch</button></form>
<form method="post"><input type="hidden" name="section" value="unifi_trust">
<p class="hint">The console certificate is pinned when the key is saved. Renewed it yourself? Trust it again.</p>
<button type="submit">Trust the console certificate again</button></form>
<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
<div class="card part" id="protect"><h3>UniFi Protect alarms (local, optional)</h3>
{st_protect}
<p>Alarms you make in UniFi Protect (<b>Alarm Manager</b>) come in on one device in SmartThings: <b>Protect Alarms</b>,
with a button per kind: known vehicle, known face, glass break, smoke or CO, siren, burglar, other sound, water leak,
door or window, sensor, detection (line, zone), site, other. Each alarm pushes its button; make one routine per
button you want. Person, vehicle and animal per camera are already in the Protect driver: no alarm needed for those.</p>
<p>In Protect, add the action <b>Webhook</b> (Custom Webhook) to the alarm, method POST, address
<b>{protect_base}</b>, Authentication <b>Bearer</b> with this secret:</p>
<p class="hint">{protect_secret}</p>
<p class="hint">Or without Authentication, the address with the secret in it: {protect_url}</p>
<p>All alarms can use the same address. The device appears in SmartThings within about 10 seconds.</p>
<form method="post"><input type="hidden" name="section" value="protect">
<button type="submit">{protect_button}</button></form>
<p class="hint">A new secret replaces the old one: change it in every alarm in Protect.</p>
<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
<div class="card part" id="hass"><h3>Home Assistant (local, for Claude)</h3>
{st_hass}
<p>Lets Claude set up Home Assistant for you (integrations, Zigbee and Z-Wave). In Home Assistant: your profile,
tab <b>Security</b>, <b>Long-lived access tokens</b>, <b>Create token</b> (name: Claude). Paste it here.</p>
<form method="post"><input type="hidden" name="section" value="hass">
<label>Address</label><input name="url" value="{hass_url}" placeholder="http://192.168.2.13" required>
<label>Long-lived access token</label><input name="token" type="password" autocomplete="off" required>
<button type="submit">Save</button></form>
<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
<div class="card part" id="proxmox"><h3>Proxmox notifications</h3>
{st_proxmox}
<p>Proxmox (Datacenter, Notifications, target <b>stoeckie-bridge</b>) sends its notifications here. They show on the
device <b>Proxmox Alerts</b> in SmartThings (button Error, Warning, Info), and the full text is below. Set up by
Claude with the admin tool pve_notify.</p>
{proxmox_list}
<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
<h2 class="g">Car</h2>
<div class="card part" id="skoda"><h3>Škoda</h3>
{st_skoda}
<p>In the MyŠkoda app (8.16 or newer) create an API key: <b>Settings, Smart Home, API keys</b>, and choose your car.
The VIN (17 characters) is shown in the app with the car and on the registration document.</p>
<form method="post"><input type="hidden" name="section" value="skoda">
<label for="skoda_vin">VIN</label><input id="skoda_vin" name="vin" type="text" autocomplete="username" autocapitalize="characters" maxlength="17" minlength="17" required>
<label for="skoda_api_key">API key</label><input id="skoda_api_key" name="api_key" type="password" autocomplete="current-password" required>
<button type="submit">Save Škoda and connect</button></form>
<form method="post"><input type="hidden" name="section" value="skoda_settings">
<label>Update the car every (minutes, at least 5; Škoda allows 20 requests per hour)</label>
<input name="poll_minutes" type="number" min="5" max="60" value="{skoda_poll}" required>
<label>Temperature for climate on (°C)</label><input name="climate_temp" value="{skoda_temp}" required>
<button type="submit">Save settings</button></form>
<p>These settings are also available with the car in the SmartThings app (Settings).</p>
<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>
</div>
</body></html>"""
SETUP_ANCHORS = {"api": "hub", "buienradar": "rain", "electrolux": "aeg", "": "aeg"}


def setup_anchor(section: str) -> str:
    """'#part' of the card a form belongs to, so the page opens that part again after saving."""
    first = section.split("_")[0]
    part = SETUP_ANCHORS.get(first, first)
    return "#" + part if any(part in ids for _, ids in SETUP_GROUPS) else ""


SETUP_GROUPS = [("Connections", ["hub", "winnet", "claude"]), ("Climate", ["fglair", "tuya", "heatplan", "weatherboost"]),
                ("Home", ["velux", "rain", "history", "newdevices"]),
                ("Appliances", ["aeg", "homeconnect", "samsung", "irobot"]), ("Voice", ["echo"]),
                ("Network", ["unifi", "protect", "hass", "proxmox"]), ("Car", ["skoda"])]
SETUP_CSS = SETUP_HTML.split("<style>", 1)[1].split("</style>", 1)[0] + (
    ".kv{display:flex;justify-content:space-between;gap:12px;padding:11px 0;border-bottom:1px solid var(--line);font-size:15px}"
    ".kv:last-child{border-bottom:0}.kv span{color:var(--sub)}.card.warn{border:2px solid var(--warn)}"
    "pre{white-space:pre-wrap;font-size:12px;background:var(--field);padding:10px;border-radius:12px}"
    "button.sec{background:var(--field);color:var(--text)}button:disabled{opacity:.5}")



def make_app(bridge_id: str, on_setup=None, https_port: int | None = None) -> web.Application:
    app = web.Application(middlewares=[])

    def local_only(req) -> bool:
        """Setup page: only from this pc (or STBRIDGE_SETUP_ALLOW), only addressed by IP or localhost (blocks
        DNS rebinding) and never posted from another site (blocks cross-site requests from a browser)."""
        try:
            ip = ipaddress.ip_address(req.remote or "")
        except ValueError:
            return False
        if not setup_source_allowed(ip):
            return False
        host = (req.host or "").rsplit(":", 1)[0].strip("[]").lower()
        if host != "localhost":
            try:
                ipaddress.ip_address(host)
            except ValueError:
                return False
        origin = req.headers.get("Origin")
        if origin and origin != "null":
            from urllib.parse import urlsplit
            if urlsplit(origin).netloc.lower() != (req.host or "").lower():
                return False
        elif origin == "null":
            return False
        return True

    def lan_api_refusal(req) -> web.Response | None:
        """The LAN API is only for the hub: a private address, addressed by IP (no DNS rebinding), never from a
        web page (browsers send Origin) and only JSON (a cross-site form or text/plain post is refused)."""
        try:
            ip = ipaddress.ip_address(req.remote or "")
        except ValueError:
            ip = None
        if ip is None or not (ip.is_private or ip.is_loopback or ip.is_link_local):
            return web.json_response({"error": "forbidden"}, status=403)
        host = (req.host or "").rsplit(":", 1)[0].strip("[]").lower()
        if host != "localhost":
            try:
                ipaddress.ip_address(host)
            except ValueError:
                return web.json_response({"error": "address the bridge by IP"}, status=403)
        if "Origin" in req.headers or req.headers.get("Sec-Fetch-Site") not in (None, "none", "same-origin"):
            return web.json_response({"error": "no browser requests"}, status=403)
        if req.method == "POST" and req.content_type != "application/json":
            return web.json_response({"error": "JSON only"}, status=415)
        return None

    @web.middleware
    async def guard(req, handler):
        if req.path.startswith("/stbridge/"):
            refusal = lan_api_refusal(req)
            if refusal is not None:
                return refusal
            cfg = load_config()
            token = cfg.get("api_token") if api_paired(cfg) else None
            sig = req.headers.get("X-Stbridge-Sig")
            if token and sig:
                body = await req.read()
                why = check_request_sig(token, req.method, req.raw_path, req.headers.get("X-Stbridge-Time", ""),
                                        sig, body)
                if why:
                    log.warning("[api] refused %s %s from %s: %s", req.method, req.path, req.remote, why)
                    return web.json_response({"error": why}, status=401)
                PAIRING["last_ip"] = req.remote
                resp = await handler(req)
                if isinstance(resp, web.Response) and isinstance(resp.body, (bytes, bytearray)):
                    resp.headers["X-Stbridge-Sig"] = sign(token, sig.lower().encode() + b"\n" + bytes(resp.body))
                return resp
            # open even after pairing: discovery info, the pairing call itself, and the read-only iRobot favorites
            # that the Roomba driver (another driver, no token) fetches
            open_paths = req.path in ("/stbridge/info", "/stbridge/pair") or (
                req.method == "GET" and req.path.startswith("/stbridge/irobot/"))
            if not open_paths:
                # also before pairing: an unpaired bridge no longer serves devices or commands to the whole LAN
                return web.json_response({"error": "pairing required: press Pair on the bridge setup page and "
                                                   "Allow your hub"}, status=401)
        resp = await handler(req)
        if req.path.startswith("/setup/echo-auth"):  # Amazon's own login page (relayed): its scripts must run
            resp.headers["Cache-Control"] = "no-store"
        elif req.path.startswith("/setup"):
            resp.headers["Cache-Control"] = "no-store"
            resp.headers["X-Frame-Options"] = "DENY"
            resp.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'"
        return resp

    def status_sections() -> list[tuple[str, str, str, list[str]]]:
        """Per part of the page: (anchor, title, one-line summary, detail lines)."""
        cfg = load_config()
        mem = memory_mb()
        out: list[tuple[str, str, str, list[str]]] = []

        # SmartThings hub
        lines = []
        if PAIRING["until"] > time.time():
            summary = f"pairing open ({int(PAIRING['until'] - time.time())} s left)"
            lines.append("Pairing is open: wait until your hub shows up below and press Allow.")
        elif api_paired(cfg):
            seen = PAIRING.get("last_ip") or cfg.get("api_paired_ip")
            summary = "paired" + (f" ({seen})" if seen else "")
            lines.append("The LAN API only accepts signed requests from this hub.")
        else:
            summary = "NOT PAIRED: your devices do not reach SmartThings"
            lines.append("The LAN API is closed until you pair. Press Pair below and Allow your hub.")
        if mem:
            lines.append(f"Memory: {mem[0]:.0f} MB (highest {mem[1]:.0f} MB since the start)")
        if SETUP_LAN_KEY:
            lines.append(f"Setup key for a phone or another device on your network: {setup_key()}")
        out.append(("hub", "SmartThings hub", summary, lines))

        # Fujitsu
        f = cfg.get("fglair") or {}
        acs = [d for d in REG.devices.values() if d["type"] == "aircon"]
        lines = []
        if not fglair_configured(f):
            summary = "not set up"
        elif acs:
            summary = f"connected, {len(acs)} air conditioner(s)"
            lines += [f"{d['name']}: {d['state'].get('mode')}, {d['state'].get('setpoint')} °C" for d in acs]
        else:
            summary = "set up, no air conditioner found yet (see bridge.log)"
        for d in acs:  # details per unit (also for the demo unit)
            if REG.info.get(d["id"]):
                lines.append(f"{d['name']}: {REG.info[d['id']]}")
            g = REG.diag.get(d["id"])
            if g:
                lines.append(f"{d['name']} in SmartThings: driver {g.get('build', '?')}, profile {g.get('profile', '?')}, "
                             f"set temperature in {g.get('unit', '?')} (setting {g.get('unitSetting', '?')}), "
                             f"horizontal airflow {g.get('horizontal', '?')}")
            if REG.commands.get(d["id"]):
                lines.append(f"{d['name']} last commands from SmartThings: " + "; ".join(REG.commands[d["id"]]))
        out.append(("fglair", "Fujitsu air conditioners (FGLair)", summary, lines))

        # Tuya
        t = cfg.get("tuya") or {}
        tds = [d for d in REG.devices.values() if d["type"] in ("tuya_thermostat", "tuya_heater")]
        lines = []
        if TUYA.get("fetching"):
            lines.append("Fetching the devices from the Tuya cloud...")
        elif TUYA.get("error"):
            lines.append("Tuya cloud: " + str(TUYA["error"]))
        if tuya_cloud_configured(t) or t.get("devices") or tds:
            fetched = t.get("fetched")
            lines.append(f"{len(t.get('cloud_devices') or [])} device(s) from the cloud"
                         + (time.strftime(" (fetched %Y-%m-%d %H:%M)", time.localtime(fetched)) if fetched else "")
                         + f", {len(t.get('devices') or [])} by hand in config.json")
            on = sum(1 for d in tds if d.get("online"))
            summary = f"{on} of {len(tds)} device(s) online" if tds else "set up, no device yet"
        else:
            summary = "not set up"
        for d in tds:
            s_ = d["state"]
            temp = s_.get("temperature")
            lines.append(f"{d['name']}: {'online' if d.get('online') else 'offline'}, {s_.get('power', '?')}"
                         + (f", {temp} °C" if temp is not None else "")
                         + (f", set {s_['setpoint']} °C" if s_.get("setpoint") is not None else "")
                         + (f", {s_['mode']}" if s_.get("mode") else "")
                         + (f"; {REG.info[d['id']]}" if REG.info.get(d["id"]) else ""))
            if REG.commands.get(d["id"]):
                lines.append(f"{d['name']} last commands from SmartThings: " + "; ".join(REG.commands[d["id"]]))
            if (TUYA.get("raw") or {}).get(d["id"]):
                lines.append(f"{d['name']} data points: {TUYA['raw'][d['id']]}")
        out.append(("tuya", "Tuya / Smart Life thermostats and heaters (local)", summary, lines))

        # AEG
        e = cfg.get("electrolux") or {}
        devs = [d for d in REG.devices.values() if d["type"] == "dryer"]
        if not aeg_configured(e):
            summary, lines = "not set up", []
        elif devs:
            summary = "connected"
            lines = [f"{d['name']}: {d['state'].get('applianceState')}" for d in devs]
        else:
            summary, lines = "set up, no dryer found yet (see bridge.log)", []
        out.append(("aeg", "AEG / Electrolux dryer", summary, lines))

        # Home Connect and Samsung (set up with files, see README)
        hcs = [d for d in REG.devices.values() if d["id"].startswith("homeconnect-")]
        if hcs:
            summary = f"{sum(1 for d in hcs if d.get('online'))} of {len(hcs)} connected"
            lines = [f"{d['name']}: {'connected' if d.get('online') else 'not connected'}, "
                     f"{d['state'].get('operation', '?')}" for d in hcs]
        elif homeconnect_configured():
            summary, lines = "profiles found, starting", ["Needs Python 3.13 or newer, see bridge.log."]
        else:
            summary, lines = "not set up", []
        out.append(("homeconnect", "Home Connect dishwasher and oven (local)", summary, lines))
        sss = [d for d in REG.devices.values() if d["id"].startswith("samsung-")]
        summary = (f"{sum(1 for d in sss if d.get('online'))} of {len(sss)} online" if sss else "not set up")
        lines = [f"{d['name']}: {'online' if d.get('online') else 'offline'}" for d in sss]
        out.append(("samsung", "Samsung washer (local, experimental)", summary, lines))

        # Škoda
        k = cfg.get("skoda") or {}
        cars = [d for d in REG.devices.values() if d["type"] == "car"]
        if not skoda_configured(k):
            summary, lines = "not set up", []
        elif cars:
            summary = "connected"
            lines = [f"{d['name']}: {d['state'].get('battery')}%, key valid until {d['state'].get('keyExpires') or '?'}"
                     for d in cars]
        else:
            summary, lines = "set up, no data yet (see bridge.log)", []
        out.append(("skoda", "Škoda car", summary, lines))

        # VELUX
        v = cfg.get("velux") or {}
        lines = []
        if not velux_configured(v):
            summary = "not set up"
        else:
            locks = [d for d in REG.devices.values() if d["type"] == "velux_lock"]
            if VELUX.get("error"):
                summary = "error"
                lines.append(str(VELUX["error"]))
            elif locks:
                st = locks[0]["state"]
                summary = "locked (departure mode)" if st.get("locked") else "unlocked"
                if not st.get("canUnlock"):
                    lines.append("Unlocking needs Pair gateway first.")
            else:
                summary = "set up, connecting"
            pstate = VELUX_PAIR.get("state")
            lines += {"press": ["Press the button on the gateway NOW (light blinks). Then reload this page."],
                      "waiting": ["Starting to pair the gateway..."],
                      "done": ["Gateway paired: unlocking works."],
                      "failed": ["Pairing failed: " + str(VELUX_PAIR.get("error"))]}.get(pstate, [])
        out.append(("velux", "VELUX ACTIVE departure mode", summary, lines))

        # UniFi firewall switches
        uf = cfg.get("unifi") or {}
        sws = [d for d in REG.devices.values() if d["type"] == "net_switch"]
        if not unifi_configured(uf):
            summary, lines = "not set up", []
        elif UNIFI.get("error"):
            summary, lines = "error", [str(UNIFI["error"])]
        elif UNIFI.get("updated"):
            summary = f"connected, {len(sws)} switch(es)"
            lines = [f"{d['name']}: {d['state'].get('switch', '?')}"
                     + (f" until {d['state']['until'][11:16]}" if d["state"].get("until") else "") for d in sws]
        else:
            summary, lines = "set up, connecting", []
        out.append(("unifi", "UniFi firewall switches", summary, lines))

        # UniFi Protect alarms
        pr = cfg.get("protect") or {}
        if not pr.get("token"):
            summary, lines = "not set up", []
        else:
            summary = f"webhook on, {PROTECT['count']} alarm(s) since the bridge started"
            lines = ([f"Last: {PROTECT['last']}"] if PROTECT["last"] else ["No alarm received since the bridge started"])
        out.append(("protect", "UniFi Protect alarms", summary, lines))

        # Home Assistant (for Claude)
        hs = cfg.get("hass") or {}
        out.append(("hass", "Home Assistant", "set up" if hs.get("token") else "not set up",
                    [f"Address: {hs.get('url')}"] if hs.get("url") else []))

        # Proxmox notifications
        items = pve_note_items()
        out.append(("proxmox", "Proxmox notifications",
                    (f"{len(items)} saved" if items else "none yet") if (cfg.get("pve_notify") or {}).get("token")
                    else "not set up",
                    [f"Last: {items[-1]['time']} {items[-1]['severity']} {items[-1]['title']}"] if items else []))

        # Rain radar
        b = cfg.get("buienradar") or {}
        if buienradar_enabled(b):
            rd = REG.devices.get("buienradar")
            summary = rd["state"].get("summary", "") if rd else "fetching"
            lines = [f"{b.get('place') or 'no location'}, radius {b.get('radius_m', 0)} m"]
        else:
            summary, lines = "off", []
        out.append(("rain", "Rain radar", summary, lines))

        # Amazon Echo
        a = cfg.get("echo") or {}
        lines = []
        if ECHO_LOGIN.get("error"):
            lines.append("Last login attempt: " + str(ECHO_LOGIN["error"]))
        if not echo_configured(a):
            summary = "not set up"
        elif ECHO.get("error"):
            summary = "error"
            lines.append(str(ECHO["error"]))
        elif ECHO.get("updated"):
            summary = f"connected, {ECHO['devices']} device(s)"
            lines += [d["name"] for d in REG.devices.values() if d["type"] == "echo"]
        else:
            summary = "logged in, fetching devices"
        if echo_configured(a):
            lines.append(f"Logged in on {a.get('url', 'amazon.de')}. Log in again only when the bridge reports that "
                         "the login expired.")
        out.append(("echo", "Amazon Echo", summary, lines))

        # iRobot
        r = cfg.get("irobot") or {}
        lines = []
        if not irobot_configured(r):
            summary = "not set up"
        elif IROBOT.get("error"):
            summary = "error"
            lines.append(str(IROBOT["error"]))
        elif IROBOT.get("updated"):
            summary = "connected"
            lines = [f"{v_.get('name') or k_}: {len(v_['favorites'])} favorite(s)" for k_, v_ in IROBOT["robots"].items()]
        else:
            summary = "set up, fetching"
        out.append(("irobot", "iRobot favorites", summary, lines))
        # Heat plan (only when config.json has one)
        hp = heatplan_cfg(cfg)
        if hp:
            st = heatplan_state()
            src = heatplan_cal_source(cfg.get("heat_plan") or {})
            lines = [f"{hp['device']}: " + ", ".join(f"{k} {v:g}" if v is not None else k for k, v in hp["options"].items())
                     + f", from {hp['from'] // 60:02d}:{hp['from'] % 60:02d} until {hp['until'] // 60:02d}:{hp['until'] % 60:02d}"]
            if st.get("pick") and st.get("ends"):
                lines.append(f"{st['pick']}: thermostat from " + time.strftime("%a %H:%M", time.localtime(st.get("starts") or 0))
                             + " until " + time.strftime("%a %H:%M", time.localtime(st["ends"]))
                             + (" (calendar)" if st.get("by") == "calendar" else " (picked by hand)"))
            if st.get("applied") is not None:
                lines.append(f"Setpoint now set by the plan: {st['applied']:g}")
            if src:
                lines.append("Calendar: " + ("EteSync" if src["kind"] == "etesync" else "link")
                             + (", last read failed: " + str(HEATPLAN_CAL["error"]) if HEATPLAN_CAL.get("error") else ""))
            else:
                lines.append("Calendar: none")
            summary = ("error" if src and HEATPLAN_CAL.get("error") else str(st.get("pick") or hp["none"]))
            out.append(("heatplan", hp["name"], summary, lines))

        # Weather boost
        wb = wb_cfg(cfg)
        if wb:
            st_ = wb_state()
            lines = [f"{wb['device']}: " + ", ".join(f"+{a:g} below {b:g} C" for b, a in wb["steps"])
                     + f", from {wb['from'] // 60:02d}:{wb['from'] % 60:02d} until {wb['until'] // 60:02d}:{wb['until'] % 60:02d}"]
            if WB_FORECAST.get("tmin") is not None:
                lines.append(f"Coldest forecast for the coming window: {WB_FORECAST['tmin']:g} C")
            if WB_FORECAST.get("error"):
                lines.append("Forecast failed: " + str(WB_FORECAST["error"]))
            summary = (f"+{st_['add']:g} now" if st_.get("applied") is not None else "no boost now")
            out.append(("weatherboost", "Weather boost", summary, lines))
        else:
            out.append(("weatherboost", "Weather boost", "off", []))

        # Local history
        if claude_cfg(cfg).get("history"):
            try:
                hb = history_open().brief()
                summary = f"on, {hb['size_mb']} MB of {history_max_bytes(cfg) / 1024 ** 3:g} GB"
                lines = [f"From {hb['oldest']} to {hb['newest']}" if hb["oldest"] else "No events yet"]
            except Exception as ex:  # noqa: BLE001
                summary, lines = "error", [str(ex)[:120]]
        else:
            summary, lines = "off", []
        out.append(("history", "Local history", summary, lines))

        # New device watch
        if claude_cfg(cfg).get("notify_new_devices"):
            try:
                known = json.loads(NEW_DEVICES_FILE.read_text(encoding="utf-8"))
                summary = f"on, {len(known)} device(s) known"
            except (OSError, ValueError):
                summary = "on, first check still to come"
            lines = ["A new device gives a notification in the Alexa app" if ECHO_NOW is not None
                     else "Amazon Echo is not connected: a new device is only written in the bridge log"]
        else:
            summary, lines = "off", []
        out.append(("newdevices", "New device notification", summary, lines))
        out.append(("claude", "Claude on web and phone", claude_setup_summary(cfg)[0], []))
        if os.name == "nt" or NETPROFILE["public"] is not None:
            summary, lines = netprofile_summary()
            out.append(("winnet", "Windows network", summary, lines))
        return out

    def status_html(sections) -> tuple[str, dict[str, str]]:
        """Overview (a list like the SmartThings app, each part with its status below it), and the status block per part."""
        items: dict[str, str] = {}
        blocks = {}
        for anchor, title, summary, lines in sections:
            bad = summary.startswith(("NOT", "error", "Bridge update waiting")) or summary == "error"
            href = {"claude": "/setup/claude", "winnet": "#hub"}.get(anchor, "#" + anchor)
            items[anchor] = (f'<a class="item{" bad" if bad else ""}" href="{href}"><span class="t"><b>{html.escape(title)}</b>'
                             f'<span>{html.escape(summary[:1].upper() + summary[1:])}</span></span>'
                             '<span class="go" aria-hidden="true">&#x203A;</span></a>')
            body = "<br>".join(html.escape(x) for x in [summary[:1].upper() + summary[1:]] + lines)
            blocks[anchor] = f'<div class="st{" bad" if bad else ""}">{body}</div>'
        out = []
        placed = set()
        for group, ids in SETUP_GROUPS:
            got = [items[a] for a in ids if a in items]
            placed.update(ids)
            if got:
                out.append(f'<h2 class="g">{group}</h2><div class="list">' + "".join(got) + "</div>")
        rest = [v for a, v in items.items() if a not in placed]
        if rest:
            out.append('<h2 class="g">Other</h2><div class="list">' + "".join(rest) + "</div>")
        return "".join(out), blocks

    def plain_from_lan(req) -> bool:
        """Setup page over plain http from another address than this computer: credentials would cross the LAN
        unencrypted. This includes the Docker gateway (on Docker Desktop that is also the whole LAN). Without https
        (certificate could not be made) only this computer can open the setup page."""
        try:
            loop = ipaddress.ip_address(req.remote or "").is_loopback
        except ValueError:
            loop = False
        return not req.secure and not loop

    def key_ok(req) -> bool:
        try:
            ip = ipaddress.ip_address(req.remote or "")
        except ValueError:
            return False
        if not setup_needs_key(ip):
            return True
        return hmac.compare_digest(req.cookies.get("stbridge_setup", ""), setup_cookie_value())

    def no_https(_req) -> web.Response:
        return web.Response(status=403, text="https is not available on this bridge (see bridge.log), so the setup "
                            "page only opens in a browser on this computer (http://localhost:8787/setup)")

    def key_page(bad: bool = False) -> web.Response:
        return web.Response(content_type="text/html", headers={"Cache-Control": "no-store"}, text=(
            '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Stoeckie Bridge setup key</title>'
            '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
            '<body style="font:15px system-ui,sans-serif;max-width:640px;margin:32px auto;padding:0 16px">'
            '<h2>Setup key</h2>' + ('<p><b>Wrong key.</b></p>' if bad else '') +
            '<p>The bridge runs in a container and cannot tell this browser apart from other computers on your LAN. '
            'Enter the setup key: it is in the bridge log (<code>docker logs stoeckie-bridge</code>) and in '
            '<code>data/setup-key.txt</code>.</p><form method="post"><input type="hidden" name="section" '
            'value="setup_key"><input name="key" autocomplete="off" required style="width:100%;padding:8px">'
            '<button type="submit" style="margin-top:14px;padding:10px 18px">Open setup</button></form></body></html>'))

    def echo_link() -> str:
        if ECHO_LOGIN.get("proxy") is None or ECHO_LOGIN.get("done"):
            return ('<p class="hint">Available after step 1. You then log in on Amazon\'s own page (relayed by the '
                    'bridge) and come back here by yourself.</p>')
        return ('<p class="hint">Amazon\'s own login page opens, relayed by the bridge. Log in there; afterwards you '
                'come back here by yourself and the status above says connected.</p>'
                '<a class="btn" href="' + html.escape(str(ECHO_LOGIN["url"])) + '">Log in at Amazon</a>')

    def protect_url(req, part: str = "url") -> str:
        cfg = load_config()
        tok = (cfg.get("protect") or {}).get("token")
        if not tok:
            return "Turn it on below to get the address."
        base = f"http://{req.url.host or '<bridge IP>'}:{int(cfg.get('port', 8787))}/protect/alarm"
        return html.escape({"base": base, "secret": tok}.get(part, f"{base}/{tok}"))

    async def protect_hook(req):
        """Webhook of a UniFi Protect alarm: POST with Protect's JSON (or GET .../<name>); the secret in the
        Authorization header (Bearer) or in the path."""
        tok = (load_config().get("protect") or {}).get("token") or ""
        given = req.match_info.get("token", "")
        if not given:
            auth = req.headers.get("Authorization", "")
            given = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        if not tok or not given or not hmac.compare_digest(given.encode(), tok.encode()):
            PROTECT["wrong"] += 1
            if PROTECT["wrong"] in (1, 10, 100, 1000):
                log.warning("[protect] webhook with a wrong or old secret from %s (%d times)", req.remote,
                            PROTECT["wrong"])
            return web.Response(status=404)
        body = None
        if req.method == "POST":
            raw = await req.content.read(65536)
            try:
                body = json.loads(raw or b"null")
            except ValueError:
                body = None
        protect_fire(body, req.match_info.get("name"))
        return web.Response(status=204)

    async def proxmox_notify_hook(req):
        """Webhook of a Proxmox VE notification target: POST JSON {title, message, severity}, Bearer secret."""
        tok = (load_config().get("pve_notify") or {}).get("token") or ""
        auth = req.headers.get("Authorization", "")
        given = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        if not tok or not given or not hmac.compare_digest(given.encode(), tok.encode()):
            PVENOTE["wrong"] += 1
            if PVENOTE["wrong"] in (1, 10, 100, 1000):
                log.warning("[proxmox] notification with a wrong or old secret from %s (%d times)", req.remote,
                            PVENOTE["wrong"])
            return web.Response(status=404)
        raw = await req.content.read(65536)
        try:
            body = json.loads(raw or b"null")
        except ValueError:
            body = {"title": raw[:90].decode("utf-8", "replace")}
        pve_note_fire(body)
        return web.Response(status=204)

    async def setup_get(req):
        if not local_only(req):
            return web.Response(status=403, text="setup only from this computer (localhost) or an address in STBRIDGE_SETUP_ALLOW")
        if plain_from_lan(req):
            if https_port is None:
                return no_https(req)
            host = (req.host or "").rsplit(":", 1)[0]
            raise web.HTTPFound(f"https://{host}:{https_port}/setup")
        if not key_ok(req):
            return key_page()
        k = load_config().get("skoda") or {}
        rb = load_config().get("buienradar") or {}
        tu = load_config().get("tuya") or {}
        tuya_region = str(tu.get("region") or "eu")
        # only a masked Access ID: the secret and the local keys never go into the page
        tuya_saved = (f"Saved: Access ID {mask(tu.get('api_key'))}, region {tuya_region}. Enter both again to change "
                      "them." if tuya_cloud_configured(tu) else "Not set up yet.")
        echo_url = str((load_config().get("echo") or {}).get("url") or "amazon.de")
        pairing_open = PAIRING["until"] > time.time()
        reqs = "".join(
            '<form method="post"><input type="hidden" name="section" value="api_allow">'
            f'<input type="hidden" name="ip" value="{html.escape(ip)}"><button type="submit">Allow hub '
            f'{html.escape(ip)}</button></form>' for ip in (PAIRING["asked"] if pairing_open else {}))
        if pairing_open and PAIRING["allowed"]:
            reqs += f"<p>Allowed {html.escape(PAIRING['allowed'])}: the hub picks up the token at its next poll.</p>"
        elif pairing_open and not reqs:
            reqs = "<p>Waiting for the hub to ask (it asks at every poll).</p>"
        overview, blocks = status_html(status_sections())
        page = SETUP_HTML
        for anchor, block in blocks.items():
            page = page.replace("{st_" + anchor + "}", block)
        page = (page.replace("{version}", "version " + VERSION).replace("{status}", overview)
                .replace("{refresh}", '<meta http-equiv="refresh" content="10">' if pairing_open else "")
                .replace("{pair_requests}", reqs)
                .replace("{skoda_poll}", html.escape(str(k.get("poll_minutes", 10))))
                .replace("{skoda_temp}", html.escape(str(k.get("climate_temp", 21))))
                .replace("{fglair_poll}", html.escape(str((load_config().get("fglair") or {}).get("poll_seconds", 60))))
                .replace("{velux_poll}", html.escape(str((load_config().get("velux") or {}).get("poll_seconds", 60))))
                .replace("{rain_pc}", html.escape(str(rb.get("postcode") or "")))
                .replace("{rain_nr}", html.escape(str(rb.get("housenumber") or "")))
                .replace("{rain_loc}", html.escape(str(rb.get("location") or "")))
                .replace("{rain_addr}", html.escape(str(rb.get("address") or "")))
                .replace("{rain_p_auto}", " selected" if rb.get("provider", "auto") == "auto" else "")
                .replace("{rain_p_buienradar}", " selected" if rb.get("provider") == "buienradar" else "")
                .replace("{rain_p_openmeteo}", " selected" if rb.get("provider") == "openmeteo" else "")
                .replace("{rain_radius}", html.escape(str(rb.get("radius_m", int(float(rb.get("radius_km") or 0) * 1000)))))
                .replace("{rain_thr}", html.escape(str(rb.get("threshold", RAIN_THRESHOLD))))
                .replace("{heatplan_card}", heatplan_card(blocks.get("heatplan", "")))
                .replace("{weatherboost_card}", wb_card(blocks.get("weatherboost", "")))
                .replace("{home_cards}", history_card(blocks.get("history", "")) + newdevices_card(blocks.get("newdevices", "")))
                .replace("<h3>", '<p class="back"><a href="#top">&#x2039; Overview</a></p><h3>')
                .replace("{velux_ip}", html.escape(str((load_config().get("velux") or {}).get("gateway_ip", ""))))
                .replace("{tuya_saved}", html.escape(tuya_saved))
                .replace("{echo_domains}", "".join(
                    f'<option value="{d}"{" selected" if d == echo_url else ""}>{d}</option>' for d in ECHO_DOMAINS))
                .replace("{echo_link}", echo_link())
                .replace("{protect_url}", protect_url(req))
                .replace("{protect_base}", protect_url(req, "base"))
                .replace("{hass_url}", html.escape(str((load_config().get("hass") or {}).get("url") or "http://192.168.2.13")))
                .replace("{protect_secret}", protect_url(req, "secret"))
                .replace("{proxmox_list}", pve_note_html())
                .replace("{protect_button}", "Make a new secret" if (load_config().get("protect") or {}).get("token")
                         else "Turn on and make the address")
                .replace("{echo_s1}", " done" if ECHO_LOGIN.get("proxy") is not None and not ECHO_LOGIN.get("done") else "")
                .replace("{echo_s1_open}", "" if ECHO_LOGIN.get("proxy") is not None and not ECHO_LOGIN.get("done")
                         else " open")
                .replace("{echo_s2}", " active" if ECHO_LOGIN.get("proxy") is not None and not ECHO_LOGIN.get("done")
                         else " off"))
        uf = load_config().get("unifi") or {}
        chosen = {x.get("id"): x for x in uf.get("switches") or [] if isinstance(x, dict)}
        names = {p_["id"]: p_ for p_ in UNIFI["policies"]}
        rows = "".join(
            '<form method="post" class="row"><input type="hidden" name="section" value="unifi_remove">'
            f'<input type="hidden" name="id" value="{html.escape(str(pid))}"><span>'
            f'{html.escape(str(x.get("name") or "UniFi " + str((names.get(pid) or {}).get("name") or pid)))}: '
            f'{"pause" if (names.get(pid) or {}).get("blocking", True) else "enable"}, back after '
            f'{unifi_minutes(x.get("minutes"))} min</span> <button type="submit">Remove</button></form>'
            for pid, x in chosen.items())
        opts = "".join(f'<option value="{html.escape(str(p_["id"]))}">{html.escape(str(p_["name"]))}'
                       f'{" (block)" if p_["blocking"] else ""}</option>'
                       for p_ in UNIFI["policies"] if p_["id"] not in chosen)
        page = (page.replace("{unifi_host}", html.escape(str(uf.get("host") or "")))
                .replace("{unifi_site}", html.escape(str(uf.get("site") or "")))
                .replace("{unifi_saved}", html.escape(f"Saved: key {mask(uf.get('api_key'))}. Enter it again to change it."
                                                      if uf.get("api_key") else "Not set up yet."))
                .replace("{unifi_switches}", rows)
                .replace("{unifi_options}", opts or '<option value="">(connect first: the policies show here)</option>'))
        for r in TUYA_REGIONS:
            page = page.replace("{tuya_r_" + r + "}", " selected" if tuya_region == r else "")
        return web.Response(text=page, content_type="text/html")

    async def setup_post(req):
        if not local_only(req):
            return web.Response(status=403, text="setup only from this computer (localhost) or an address in STBRIDGE_SETUP_ALLOW")
        if plain_from_lan(req):
            return no_https(req) if https_port is None else web.Response(status=403, text="use https for the setup page")
        form = await req.post()
        section = str(form.get("section", "aeg"))
        if section == "setup_key":
            if hmac.compare_digest(str(form.get("key", "")).strip(), setup_key()):
                resp = web.Response(status=302, headers={"Location": "/setup"})
                resp.set_cookie("stbridge_setup", setup_cookie_value(), httponly=True, secure=True,
                                samesite="Strict", max_age=365 * 86400, path="/setup")
                log.info("[setup] setup key accepted from %s", req.remote)
                return resp
            await asyncio.sleep(2)
            return key_page(bad=True)
        if not key_ok(req):
            return key_page()
        cfg = load_config()
        if section == "skoda":
            k = cfg.setdefault("skoda", {})
            k["api_key"] = "".join(str(form.get("api_key", "")).split())
            k["vin"] = "".join(str(form.get("vin", "")).split()).upper()
            save_config(cfg)
            log.info("[setup] Škoda key saved")
        elif section == "skoda_settings":
            k = cfg.setdefault("skoda", {})
            k.update(skoda_settings(form.get("poll_minutes"), form.get("climate_temp"), k))
            save_config(cfg)
            log.info("[setup] Škoda settings: every %s min, climate %s C", k["poll_minutes"], k["climate_temp"])
            section = "skoda"
        elif section == "irobot":
            r = cfg.setdefault("irobot", {})
            r["username"] = str(form.get("username", "")).strip()
            r["password"] = str(form.get("password", ""))
            r["country"] = str(form.get("country", "NL")).strip().upper()[:2] or "NL"
            save_config(cfg)
            log.info("[setup] iRobot login saved")
        elif section == "echo":
            a = cfg.setdefault("echo", {})
            a["email"] = str(form.get("email", "")).strip()
            url = str(form.get("url", "amazon.de"))
            a["url"] = url if url in ECHO_DOMAINS else "amazon.de"
            otp = "".join(str(form.get("otp_secret", "")).split())
            if otp:
                a["otp_secret"] = otp
            save_config(cfg)
            login_cfg = dict(a, password=str(form.get("password", "")), oauth={})
            try:
                from alexapy import AlexaProxy
                login = echo_login_obj(login_cfg)
                base = f"https://{req.host}/setup/echo-auth"
                proxy = AlexaProxy(login, base)
                done = f"https://{req.host}/setup/echo-done"
                ECHO_LOGIN.update(login=login, proxy=proxy, done=False, error=None,
                                  url=str(proxy.access_url().with_query({"config_flow_id": "stbridge",
                                                                         "callback_url": done})))
                login._session.cookie_jar.clear()  # noqa: SLF001
                login.proxy_url = ECHO_LOGIN["url"]
                log.info("[setup] Amazon Echo login started")
            except Exception as ex:  # noqa: BLE001
                ECHO_LOGIN.update(proxy=None, error=safe_err(ex)[:200])
                log.warning("[setup] Amazon Echo login could not start: %s", safe_err(ex))
            raise web.HTTPFound("/setup#echo2")
        elif section in ("fglair_settings", "velux_settings"):
            name = section.split("_")[0]
            sec = poll_seconds(form.get("poll_seconds"), 60)
            save_poll_seconds(name, sec)
            log.info("[setup] %s: every %s s", name, sec)
            # the running source picks it up at its next update; restart it so it applies now
            section = name
        elif section == "newdevices":
            cfg.setdefault("claude", {})["notify_new_devices"] = bool(form.get("enabled"))
            save_config(cfg)
            log.info("[setup] new device notification %s", "on" if form.get("enabled") else "off")
        elif section == "history":
            c = cfg.setdefault("claude", {})
            c["history"] = bool(form.get("enabled"))
            try:
                c["history_max_gb"] = max(1, min(500, int(float(str(form.get("max_gb") or 10)))))
            except ValueError:
                c["history_max_gb"] = 10
            save_config(cfg)
            log.info("[setup] local history %s, limit %s GB", "on" if c["history"] else "off", c["history_max_gb"])
        elif section == "weatherboost":
            if form.get("off"):
                cfg.pop("weather_boost", None)
            else:
                dev = str(form.get("device", "")).strip()[:80]
                frm, until = str(form.get("from", "")).strip()[:5], str(form.get("until", "")).strip()[:5]
                if not dev or not re.fullmatch(r"\d{1,2}:\d{2}", frm) or not re.fullmatch(r"\d{1,2}:\d{2}", until):
                    return web.Response(status=400, text="enter the thermostat and both times (hh:mm)")
                steps = []
                for i in range(3):
                    b, a = str(form.get(f"below_{i}", "")).strip().replace(",", "."), str(form.get(f"add_{i}", "")).strip().replace(",", ".")
                    if not b and not a:
                        continue
                    try:
                        steps.append({"below": max(-30.0, min(15.0, float(b))), "add": max(0.0, min(3.0, float(a)))})
                    except ValueError:
                        return web.Response(status=400, text="below and add are numbers (degrees)")
                if not steps:
                    return web.Response(status=400, text="enter at least one step (below and add)")
                cfg["weather_boost"] = {"device": dev, "from": frm, "until": until, "steps": steps}
            save_config(cfg)
            WB_FORECAST.update(fetched=0.0)
            log.info("[setup] weather boost %s", "off" if form.get("off") else "saved")
        elif section == "heatplan_plan":
            hp = heatplan_cfg(cfg)
            if not hp:
                return web.Response(status=400, text="there is no heat_plan in config.json")
            h = cfg["heat_plan"]
            dev = str(form.get("device", "")).strip()[:80]
            frm, until = str(form.get("from", "")).strip()[:5], str(form.get("until", "")).strip()[:5]
            if not dev or not re.fullmatch(r"\d{1,2}:\d{2}", frm) or not re.fullmatch(r"\d{1,2}:\d{2}", until):
                return web.Response(status=400, text="enter the thermostat and both times (hh:mm)")
            opts: dict[str, float | None] = {}
            for i, opt in enumerate(hp["options"]):
                v = str(form.get(f"sp_{i}", "")).strip().replace(",", ".")
                try:
                    opts[opt] = max(5.0, min(30.0, float(v))) if v else None
                except ValueError:
                    return web.Response(status=400, text=f"the temperature for {opt} is not a number")
            try:
                lead = max(0.0, min(24.0, float(str(form.get("lead_hours", hp["lead"])).replace(",", "."))))
            except ValueError:
                return web.Response(status=400, text="the hours before an appointment are not a number")
            h.update({"device": dev, "from": frm, "until": until, "options": opts, "lead_hours": lead})
            save_config(cfg)
            log.info("[setup] heat plan saved")
        elif section == "heatplan_words":
            hp = heatplan_cfg(cfg)
            if not hp:
                return web.Response(status=400, text="there is no heat_plan in config.json")
            words: dict[str, list[str]] = {}
            for i, opt in enumerate(hp["options"]):
                got = list(dict.fromkeys(w.strip().lower()[:40] for w in str(form.get(f"w_{i}", "")).split(",") if w.strip()))[:20]
                if got:
                    words[opt] = got
            cfg["heat_plan"]["calendar_words"] = words
            save_config(cfg)
            HEATPLAN_CAL.update(fetched=0.0)
            log.info("[setup] heat plan calendar words saved")
        elif section == "heatplan_calendar":
            h = cfg.get("heat_plan")
            if not isinstance(h, dict):
                return web.Response(status=400, text="there is no heat_plan in config.json")
            h.pop("calendar_url", None)
            kind = str(form.get("kind", "ics"))
            if form.get("clear"):
                h.pop("calendar", None)
                note = "removed"
            elif kind == "etesync":
                server = str(form.get("server", "")).strip() or "https://api.etebase.com"
                if "://" not in server:
                    server = "https://" + server
                user, pw = str(form.get("username", "")).strip(), str(form.get("password", ""))
                if not re.fullmatch(r"https?://[A-Za-z0-9.\-\[\]:]+(/\S*)?", server):
                    return web.Response(status=400, text="EteSync: the server address is not a web address (https://...)")
                if not user or not pw:
                    return web.Response(status=400, text="EteSync: fill in " + " and ".join(
                        x for x, v in (("the user name", user), ("the password", pw)) if not v)
                        + " in the EteSync form (the lower one)")
                try:
                    session = await asyncio.to_thread(etesync_login, server, user, pw)
                except Exception as ex:  # noqa: BLE001
                    return web.Response(status=400, text="EteSync login failed: " + str(ex)[:200])
                h["calendar"] = {"kind": "etesync", "server": server, "session": session,
                                 "name": str(form.get("name", "")).strip()[:80]}
                note = "EteSync login saved"
            else:
                url = str(form.get("url", "")).strip()
                old = h.get("calendar") if isinstance(h.get("calendar"), dict) and h["calendar"].get("kind") == "ics" else {}
                if url and not heatplan_cal_url_ok(url):
                    return web.Response(status=400, text="the link has to start with https:// (or webcal://)")
                if not url and not old.get("url"):
                    return web.Response(status=400, text="enter the calendar link")
                new = {"kind": "ics", "url": ("https://" + url.split("://", 1)[1]) if url else old["url"]}
                user = str(form.get("username", "")).strip()
                if user:
                    new["username"] = user
                    new["password"] = str(form.get("password", "")) or old.get("password", "")
                h["calendar"] = new
                note = "link saved"
            save_config(cfg)
            HEATPLAN_CAL.update(fetched=0.0, error=None, windows=[])
            log.info("[setup] heat plan calendar: %s", note)
        elif section == "buienradar":
            b = cfg.setdefault("buienradar", {})
            v = {k: form.get(k, "") for k in ("postcode", "housenumber", "address", "location", "radius_m", "threshold",
                                              "provider")}
            new = buienradar_settings(v, b)
            if not (new.get("location") or (new.get("postcode") and new.get("housenumber")) or new.get("address")):
                return web.Response(status=400, text="enter a postcode and house number, an address, or latitude, longitude")
            b.update(new)
            b["enabled"] = True
            b.pop("radius_km", None)
            save_config(cfg)
            log.info("[setup] Buienradar settings saved, radius %s m", b.get("radius_m"))
        elif section == "velux":
            v = cfg.setdefault("velux", {})
            v["username"] = str(form.get("username", "")).strip()
            v["password"] = str(form.get("password", ""))
            v.pop("tokens", None)
            save_config(cfg)
            VELUX["error"] = None
            log.info("[setup] VELUX login saved")
        elif section == "api_pair":
            api_token(cfg)
            PAIRING.update(until=time.time() + PAIR_WINDOW, asked={}, allowed=None)
            log.info("[setup] pairing with SmartThings open for %d s", PAIR_WINDOW)
            raise web.HTTPFound("/setup#hub")
        elif section == "api_allow":
            ip = str(form.get("ip", ""))
            if PAIRING["until"] > time.time() and ip in PAIRING["asked"]:
                PAIRING["allowed"] = ip
                log.info("[setup] pairing allowed for hub %s", ip)
            raise web.HTTPFound("/setup#hub")
        elif section == "api_new_token":
            if cfg.get("api_token"):
                cfg["api_token_prev"] = cfg["api_token"]
            cfg["api_token"] = secrets.token_hex(32)
            cfg["api_paired"] = True
            save_config(cfg)
            PAIRING.update(until=time.time() + PAIR_WINDOW, asked={}, allowed=None)
            log.info("[setup] new API token, pairing open for %d s", PAIR_WINDOW)
            raise web.HTTPFound("/setup#hub")
        elif section == "velux_pair":
            ip = str(form.get("gateway_ip", "")).strip()
            try:
                ipaddress.ip_address(ip)
            except ValueError:
                return web.Response(status=400, text="not a valid IP address")
            src = VELUX.get("source")
            if src is None or src.session is None:
                return web.Response(status=409, text="Set up the VELUX login first (and wait until it is connected).")
            if VELUX_PAIR.get("state") not in ("waiting", "press"):
                asyncio.get_running_loop().create_task(src.pair(ip))
            await asyncio.sleep(3)
            raise web.HTTPFound("/setup#velux")
        elif section in ("tuya", "tuya_fetch"):
            t = cfg.setdefault("tuya", {})
            if section == "tuya":
                key = "".join(str(form.get("api_key", "")).split())
                secret = "".join(str(form.get("api_secret", "")).split())
                region = str(form.get("region", "eu"))
                if not (re.fullmatch(r"[A-Za-z0-9]{8,64}", key) and re.fullmatch(r"[A-Za-z0-9]{8,64}", secret)
                        and region in TUYA_REGIONS):
                    return web.Response(status=400, text="Access ID and Access Secret are letters and digits "
                                                         "(copy them from the cloud project on iot.tuya.com)")
                t.update(api_key=key, api_secret=secret, region=region)
            elif not tuya_cloud_configured(t):
                return web.Response(status=409, text="Save the Tuya Access ID and Access Secret first.")
            t["fetch"] = True
            save_config(cfg)
            TUYA["error"] = None
            log.info("[setup] Tuya %s", "login saved" if section == "tuya" else "fetch devices")
            section = "tuya"
        elif section in ("unifi", "unifi_trust"):
            u = cfg.setdefault("unifi", {})
            if section == "unifi":
                host = str(form.get("host", "")).strip()
                key = "".join(str(form.get("api_key", "")).split())
                try:
                    ipaddress.ip_address(host)
                except ValueError:
                    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
                        return web.Response(status=400, text="console address: an IP address or host name")
                if not re.fullmatch(r"[A-Za-z0-9_\-]{16,128}", key):
                    return web.Response(status=400, text="API key: copy it from UniFi Network (Integrations)")
                u.update(host=host, api_key=key, site=str(form.get("site", "")).strip()[:64])
            if not u.get("host"):
                return web.Response(status=409, text="Save the console address and API key first.")
            try:
                u["pin"] = await asyncio.get_running_loop().run_in_executor(None, unifi_fetch_pin, u["host"])
            except OSError as ex:
                return web.Response(status=502, text=f"console not reachable: {safe_err(ex)}")
            save_config(cfg)
            UNIFI.update(error=None, policies=[])
            log.info("[setup] UniFi %s (certificate %s...)", "key saved" if section == "unifi" else
                     "certificate trusted again", u["pin"][:12])
            section = "unifi"
        elif section in ("unifi_add", "unifi_remove"):
            u = cfg.setdefault("unifi", {})
            pid = str(form.get("id", "")).strip()
            if not re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", pid):
                return web.Response(status=400, text="choose a policy")
            lst = [x for x in u.get("switches") or [] if isinstance(x, dict) and x.get("id") != pid]
            if section == "unifi_add":
                if pid not in {str(p_["id"]) for p_ in UNIFI["policies"]}:
                    log.warning("[setup] UniFi policy %s not in the list of %d policies", pid, len(UNIFI["policies"]))
                    return web.Response(status=400, text="unknown policy (connect first)")
                lst.append({"id": pid, "minutes": unifi_minutes(form.get("minutes")),
                            "name": str(form.get("name", "")).strip()[:50]})
            else:
                (u.get("until") or {}).pop(pid, None)
            u["switches"] = lst
            save_config(cfg)
            log.info("[setup] UniFi switch %s", "added" if section == "unifi_add" else "removed")
            section = "unifi"
        elif section == "hass":
            hs = cfg.setdefault("hass", {})
            url = str(form.get("url", "")).strip().rstrip("/")
            tok = str(form.get("token", "")).strip()
            if re.fullmatch(r"https?://[A-Za-z0-9.\-]+(:\d+)?", url) and tok:
                hs["url"], hs["token"] = url, tok
                save_config(cfg)
                log.info("[setup] Home Assistant token saved")
        elif section == "protect":
            pr = cfg.setdefault("protect", {})
            pr["token"] = secrets.token_urlsafe(24)
            save_config(cfg)
            PROTECT["wrong"] = 0
            log.info("[setup] UniFi Protect webhook secret made")
        elif section == "fglair":
            f = cfg.setdefault("fglair", {})
            f["username"] = str(form.get("username", "")).strip()
            f["password"] = str(form.get("password", ""))
            f["region"] = str(form.get("region", "eu"))
            save_config(cfg)
            log.info("[setup] FGLair login saved")
        else:
            e = cfg.setdefault("electrolux", {})
            for k in ("api_key", "access_token", "refresh_token"):
                e[k] = "".join(str(form.get(k, "")).split())
            save_config(cfg)
            log.info("[setup] AEG credentials saved")
        if on_setup:
            on_setup(section)
        await asyncio.sleep(4)
        raise web.HTTPFound("/setup" + setup_anchor(str(form.get("section", ""))))

    async def info(_req):
        return web.json_response({"service": "stoeckie-bridge", "id": bridge_id, "version": VERSION,
                                  "name": socket.gethostname(), "paired": api_paired()})

    async def pair(req):
        """Hand the token to a hub, only while "Pair" on the setup page is open (5 minutes, one hub) and only to the
        address that was allowed on the setup page. Until then the hub gets {"waiting": ...} and asks again."""
        if time.time() > PAIRING["until"]:
            return web.json_response({"error": "pairing closed: press Pair on the bridge setup page"},
                                     status=403)
        ip = str(req.remote or "")
        if PAIRING["allowed"] != ip:
            if ip not in PAIRING["asked"]:
                if len(PAIRING["asked"]) >= 8:
                    return web.json_response({"error": "too many pairing requests"}, status=429)
                log.info("[api] %s asks to pair: press Allow on the setup page if this is your hub", ip)
            PAIRING["asked"][ip] = time.time()
            return web.json_response({"waiting": "press Allow for " + ip + " on the bridge setup page", "ip": ip})
        cfg = load_config()
        tok = api_token(cfg)
        cfg["api_paired"] = True
        cfg["api_paired_ip"] = ip
        save_config(cfg)
        PAIRING.update(until=0.0, asked={}, allowed=None, last_ip=ip)
        log.info("[api] hub %s paired", ip)
        # a hub that already has a (previous) token only accepts the new one with this proof, so a device on the
        # LAN that pretends to be the bridge cannot slip it a token of its own
        proof = sign(cfg.get("api_token_prev") or tok, tok.encode())
        return web.json_response({"token": tok, "id": bridge_id, "proof": proof})

    async def srp(req):
        """HomeKit pair-setup helper for a paired hub. The request must be signed (checked by guard) and is
        encrypted with a key derived from the shared token, so the HomeKit code never crosses the LAN in the clear."""
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
        cfg = load_config()
        if not api_paired(cfg) or not req.headers.get("X-Stbridge-Sig"):
            return web.json_response({"error": "pairing required"}, status=401)
        if time.time() - _SRP_LAST["t"] < 5:
            return web.json_response({"error": "busy, try again in a few seconds"}, status=429)
        _SRP_LAST["t"] = time.time()
        tok = cfg["api_token"]
        try:
            body = await req.json()
            plain = ChaCha20Poly1305(srp_box_key(tok, "request")).decrypt(
                bytes.fromhex(body["nonce"]), bytes.fromhex(body["box"]), None)
            d = json.loads(plain)
            salt, b_pub, pin = bytes.fromhex(d["salt"]), bytes.fromhex(d["B"]), str(d["pin"])
            if not (0 < len(salt) <= 64 and 0 < len(b_pub) <= 384) or len(pin) != 10 or \
                    not (pin[:3] + pin[4:6] + pin[7:]).isdigit() or pin[3] != "-" or pin[6] != "-":
                raise ValueError("bad input")
            t0 = time.time()
            big_a, proof, key = await asyncio.get_running_loop().run_in_executor(
                None, srp_homekit_client, salt, b_pub, pin)
        except Exception as err:  # noqa: BLE001
            log.warning("[api] SRP helper refused a request from %s: %s", req.remote, type(err).__name__)
            return web.json_response({"error": "bad request"}, status=400)
        log.info("[api] SRP step for a HomeKit pairing computed for %s in %.2f s", req.remote, time.time() - t0)
        nonce = secrets.token_bytes(12)
        out = json.dumps({"A": big_a.hex(), "M1": proof.hex(), "K": key.hex()}).encode()
        box = ChaCha20Poly1305(srp_box_key(tok, "response")).encrypt(nonce, out, None)
        return web.json_response({"nonce": nonce.hex(), "box": box.hex()})

    async def devices(_req):
        # "diag": false tells the driver the bridge has no diagnostics for an air conditioner yet (e.g. after a
        # bridge restart), so it sends them again
        out = [dict(d, diag=d["id"] in REG.diag) if d.get("type") == "aircon" else d for d in REG.devices.values()]
        return web.json_response({"devices": out, "time": int(time.time())})

    async def irobot(req):
        blid = req.match_info["blid"]
        if req.query.get("refresh") and IROBOT.get("refresh"):
            IROBOT["refresh"].set()
        robot = IROBOT["robots"].get(blid)
        if robot is None:
            return web.json_response({"error": "unknown robot or iRobot not set up", "updated": IROBOT["updated"]},
                                     status=404)
        return web.json_response({"name": robot["name"], "favorites": robot["favorites"],
                                  "updated": IROBOT["updated"]})

    async def buienradar_set(req):
        """Switch the rain radar on/off from the SmartThings bridge device ({"enabled": true}); optional settings."""
        try:
            body = await req.json()
        except Exception:  # noqa: BLE001
            body = {}
        cfg = load_config()
        b = cfg.setdefault("buienradar", {})
        changed = False
        if "enabled" in body and bool(body["enabled"]) != bool(b.get("enabled")):
            b["enabled"] = bool(body["enabled"])
            changed = True
        settings = {k: body[k] for k in ("postcode", "housenumber", "address", "location", "radius_m", "threshold",
                                         "provider", "humid_hours") if k in body}
        if settings:
            new = buienradar_settings(settings, b)
            if any(b.get(k) != new.get(k) for k in new):
                b.update(new)
                b.pop("radius_km", None)
                changed = True
        if changed:
            if not b.get("enabled"):
                b.pop("lat", None)  # off means off, also when a location was set before
                b.pop("lon", None)
            save_config(cfg)
            log.info("[buienradar] %s from SmartThings", "on" if b.get("enabled") else "off")
            if on_setup:
                on_setup("buienradar")
            if not b.get("enabled"):
                REG.devices.pop("buienradar", None)
        return web.json_response({"ok": True, "enabled": bool(b.get("enabled"))})

    async def command(req):
        dev_id = req.match_info["dev_id"]
        handler = REG.handlers.get(dev_id)
        if not handler:
            return web.json_response({"error": "unknown device"}, status=404)
        try:
            body = await req.json()
        except Exception:  # noqa: BLE001
            body = {}
        cmd = str(body.get("cmd", ""))
        if cmd == "diag":  # the driver tells what it shows (driver build, profile, unit); only for the setup page
            if isinstance(body.get("value"), dict):
                new = {k: str(v)[:60] for k, v in list(body["value"].items())[:8]}
                if REG.diag.get(dev_id) != new:  # one line per change, so the log shows which driver build runs
                    log.info("[api] %s: driver build %s, profile %s, unit %s", dev_id, new.get("build", "?"),
                             new.get("profile", "?"), new.get("unit", "?"))
                REG.diag[dev_id] = new
            return web.json_response({"ok": True})
        if cmd != "refresh":
            # settings carry an address or postcode: not in the log or on the setup page
            shown = None if cmd == "settings" or body.get("value") is None else body.get("value")
            # texts for an Echo (spoken, notification, music, routine) can be personal: only their length
            if dev_id.startswith("echo-") and cmd in ECHO_TEXT_CMDS and shown is not None:
                shown = f"({len(str(shown))} chars)"
            REG.note_command(dev_id, cmd, shown)
            log.info("[api] %s: %s %s", dev_id, cmd, "" if shown is None else shown)
        try:
            await handler(cmd, body.get("value"))
        except Exception as ex:  # noqa: BLE001
            log.error("command %s on %s failed: %s", cmd, dev_id, safe_err(ex))
            return web.json_response({"error": safe_err(ex)}, status=500)
        return web.json_response({"ok": True, "device": REG.devices.get(dev_id)})

    app.middlewares.append(guard)
    app.router.add_get("/setup", setup_get)

    async def claude_setup(req):
        if not local_only(req):
            return web.Response(status=403, text="setup only from this computer or an allowed address")
        if plain_from_lan(req):
            return no_https(req) if https_port is None else web.Response(status=403, text="use https for the setup page")
        if not key_ok(req):
            return key_page()
        if req.method == "POST":
            go = await claude_setup_post(await req.post(), load_config())
            raise web.HTTPFound(go or "/setup/claude")
        return web.Response(content_type="text/html", text=claude_setup_html(load_config()),
                            headers={"Cache-Control": "no-store"})

    app.router.add_route("*", "/setup/claude", claude_setup)
    app.router.add_post("/setup", setup_post)
    async def root(_req):
        raise web.HTTPFound("/setup")

    app.router.add_get("/", root)
    async def echo_auth(req):
        if not local_only(req) or plain_from_lan(req) or not key_ok(req):
            return web.Response(status=403, text="setup only")
        proxy = ECHO_LOGIN.get("proxy")
        if proxy is None or ECHO_LOGIN.get("done"):
            raise web.HTTPFound("/setup#echo")
        return await proxy.all_handler(req)

    async def echo_done(req):
        if not local_only(req) or plain_from_lan(req) or not key_ok(req):
            return web.Response(status=403, text="setup only")
        login = ECHO_LOGIN.get("login")
        try:
            if login is None or not await login.test_loggedin():
                raise RuntimeError("Amazon did not confirm the login, try again")
            await login.finalize_login()
            echo_save_tokens(login)
            ECHO_LOGIN.update(done=True, error=None, proxy=None)
            log.info("[setup] Amazon Echo login done")
            if on_setup:
                on_setup("echo")
            await asyncio.sleep(4)
        except Exception as ex:  # noqa: BLE001
            ECHO_LOGIN.update(error=safe_err(ex)[:200])
            log.warning("[setup] Amazon Echo login failed: %s", safe_err(ex))
        raise web.HTTPFound("/setup#echo")

    app.router.add_route("*", "/setup/echo-auth{tail:.*}", echo_auth)
    app.router.add_get("/setup/echo-done", echo_done)
    app.router.add_get("/stbridge/info", info)
    app.router.add_post("/stbridge/pair", pair)
    app.router.add_post("/stbridge/srp", srp)
    app.router.add_get("/stbridge/devices", devices)
    app.router.add_post("/stbridge/devices/{dev_id}/command", command)
    app.router.add_get("/stbridge/irobot/{blid}", irobot)
    app.router.add_post("/stbridge/buienradar", buienradar_set)
    app.router.add_route("*", "/protect/alarm", protect_hook)
    app.router.add_route("POST", "/proxmox/notify", proxmox_notify_hook)
    app.router.add_route("*", "/protect/alarm/{token}", protect_hook)
    app.router.add_route("*", "/protect/alarm/{token}/{name}", protect_hook)
    return app


async def demo_devices() -> None:
    """Fake devices for testing the Edge driver without real hardware (--demo)."""
    pos = {"v": 0}

    async def win(cmd, value):
        pos["v"] = {"open": 100, "close": 0}.get(cmd, int(value or 0) if cmd == "level" else pos["v"])
        REG.upsert("demo-window", "window", "Demo roof window", {"position": pos["v"], "target": pos["v"],
                                                             "positionState": "stopped"})

    async def dry(cmd, value):
        pass

    ac = {"power": "on", "mode": "heat", "setpoint": 21.0, "temperature": 19.5, "outdoorTemperature": 8.0,
          "fan": "auto", "swing": "off", "supportedModes": ["auto", "cool", "dry", "fan", "heat"],
          "supportedFans": ["quiet", "low", "medium", "high", "auto"],
          "supportedSwings": ["off", "vertical"], "setpointRange": [16.0, 30.0], "model": "DEMO",
          "minHeat": False, "vDir": 2, "vDirCount": 4, "hDir": 3, "hDirCount": 5}
    ac["supportedModes"].append("minheat")

    async def aircon(cmd, value):
        if cmd == "on":
            ac["power"] = "on"
            ac["mode"] = ac.get("last_mode", "heat")
        elif cmd == "off":
            ac["last_mode"], ac["power"], ac["mode"] = ac["mode"], "off", "off"
        elif cmd == "mode":
            ac["power"], ac["mode"] = "on", str(value)
            ac["minHeat"] = ac["mode"] == "minheat"
        elif cmd == "setpoint":
            ac["setpoint"] = float(value)
        elif cmd in ("fan", "swing"):
            ac[cmd] = str(value)
        elif cmd == "vdir" and ac["vDirCount"] and 1 <= int(value) <= ac["vDirCount"]:
            ac["vDir"], ac["swing"] = int(value), "off"
        elif cmd == "hdir" and ac["hDirCount"] and 1 <= int(value) <= ac["hDirCount"]:
            ac["hDir"], ac["swing"] = int(value), "off"
        elif cmd == "minheat":
            ac["minHeat"] = str(value).lower() in ("on", "1", "true")
            ac["power"], ac["mode"] = "on", "minheat" if ac["minHeat"] else "heat"
        if cmd == "off":
            ac["minHeat"] = False
        REG.upsert("demo-aircon", "aircon", "Demo air conditioner", ac, True, aircon)

    await win("refresh", None)
    REG.handlers["demo-window"] = win
    await aircon("refresh", None)
    car = {"battery": 64, "electricRange": 38, "totalRange": 610, "charging": "READY_FOR_CHARGING",
           "chargePowerKw": 0, "plug": "CONNECTED", "atHome": True, "doors": "CLOSED", "windows": "CLOSED",
           "locked": "YES", "climate": "OFF", "odometer": 41234, "targetSoc": 100}

    async def demo_car(cmd, value):
        if cmd == "on":
            car.update(charging="CHARGING", chargePowerKw=3.6)
        elif cmd == "off":
            car.update(charging="READY_FOR_CHARGING", chargePowerKw=0)
        elif cmd == "climate_on":
            car["climate"] = "ON"
        elif cmd == "climate_off":
            car["climate"] = "OFF"
        REG.upsert("demo-car", "car", "Demo car", car, True, demo_car)

    await demo_car("refresh", None)
    echo = {"volume": 30, "said": [], "dnd": "off", "playback": "stopped", "nowPlaying": "", "bluetooth": "none",
            "nextAlarm": "07:00", "timer": "none", "lastCommand": "what time is it",
            "lastCommandTime": "2026-11-11T07:00:00Z", "temperature": 20.5, "motion": "inactive"}

    async def demo_echo(cmd, value):
        if cmd == "volume":
            echo["volume"] = int(value)
        elif cmd in ("speak", "announce", "command"):
            echo["said"] = echo["said"][-4:] + [cmd + ":" + str(value)]
            if cmd == "command":
                echo["lastCommand"] = str(value)[:250]
                echo["lastCommandTime"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        elif cmd == "dnd":
            echo["dnd"] = "on" if str(value).lower() in ("on", "true", "1") else "off"
        elif cmd == "music":
            echo["playback"], echo["nowPlaying"] = "playing", echo_music(value)[1]
        elif cmd in ("play", "pause", "stop"):
            echo["playback"] = {"play": "playing", "pause": "paused"}.get(cmd, "stopped")
        elif cmd == "bluetooth":
            echo["bluetooth"] = "none" if str(value).lower() in ("", "off", "none") else str(value)
        REG.upsert("demo-echo", "echo", "Demo Echo", dict(echo), True, demo_echo)

    await demo_echo("refresh", None)
    velux = {"locked": True, "canUnlock": True}
    REG.upsert("demo-rain", "rain", "Demo rain sensor", {"raining": False}, True, dry)

    async def demo_velux(cmd, value):
        if cmd in ("lock", "unlock"):
            velux["locked"] = cmd == "lock"
        REG.upsert("demo-velux", "velux_lock", "Demo VELUX departure mode", velux, True, demo_velux)

    await demo_velux("refresh", None)
    netsw = {"switch": "off", "minutes": 60, "until": None}

    async def demo_netswitch(cmd, value):
        if cmd in ("on", "off"):
            netsw["switch"] = cmd
        REG.upsert("demo-netswitch", "net_switch", "Demo UniFi switch", netsw, True, demo_netswitch)

    await demo_netswitch("refresh", None)
    choice = {"mode": "No choice", "modes": ["No choice", "Away", "Home", "Fire"]}

    async def demo_choice(cmd, value):
        if cmd == "mode" and value in choice["modes"]:
            choice["mode"] = value
        REG.upsert("demo-choice", "choice", "Demo heat plan", choice, True, demo_choice)
        protect_register()

    await demo_choice("refresh", None)
    rain = rain_summary([0.0] * 4 + [0.5, 1.2, 0.8] + [0.0] * 17)
    rain.update(dewPointNow=7.4, dewPointMax=11.2, humidHours=48)
    REG.upsert("demo-rainradar", "rainradar", "Demo rain radar", rain, True, dry)
    dish = {"power": "on", "operation": "run", "door": "closed", "program": "eco50", "remainingTime": 3600,
            "completionTime": _iso_in(3600), "progress": 40, "remoteStartAllowed": False,
            "remoteControlActive": True, "programs": ["eco50", "auto2", "quick45", "machineCare"]}
    oven = {"power": "on", "operation": "run", "door": "closed", "program": "hotAir", "remainingTime": 1200,
            "completionTime": _iso_in(1200), "progress": 20, "remoteStartAllowed": False,
            "remoteControlActive": True, "temperature": 165.0, "setpoint": 180.0, "duration": 0,
            "programs": ["hotAir", "topBottom", "pizza", "micro600"]}

    async def demo_hc(dev, st, cmd, value):
        if cmd in ("on", "off"):
            st["power"] = cmd
        elif cmd == "stop":
            st.update(operation="inactive", remainingTime=None, completionTime=None, progress=None)
        elif cmd in ("pause", "resume"):
            st["operation"] = "pause" if cmd == "pause" else "run"
        elif cmd == "program" and value in st.get("programs", []):
            st["program"] = value
        elif cmd == "setpoint":
            st["setpoint"] = float(value)
        elif cmd == "duration":
            st["duration"] = int(value)
        elif cmd == "start":
            if value in st.get("programs", []):
                st["program"] = value
            st["operation"] = "run"
        REG.upsert(dev, dev.split("-")[1], "Demo " + dev.split("-")[1], st, True,
                   lambda c, v, d=dev, s_=st: demo_hc(d, s_, c, v))

    washer = {"power": "on", "operation": "run", "job": "wash", "remainingTime": 2400,
              "completionTime": _iso_in(2400), "progress": 35, "remoteStartAllowed": True, "course": "Cotton",
              "courseCode": "d0", "program": "cotton", "programs": ["cotton", "eco4060", "quick15", "wool"]}

    async def demo_washer(cmd, value):
        if cmd in ("on", "off"):
            washer["power"] = cmd
        elif cmd in ("run", "start", "resume"):
            washer["operation"] = "run"
        elif cmd == "pause":
            washer["operation"] = "pause"
        if cmd in ("program", "start") and value in washer["programs"]:
            washer["program"] = value
        elif cmd == "stop":
            washer.update(operation="inactive", job="none", remainingTime=None, completionTime=None, progress=None)
        REG.upsert("demo-washer", "washer", "Demo washer", washer, True, demo_washer)

    await demo_washer("refresh", None)
    # Tuya: the real mapping, state and command code on a floor heating thermostat and an infrared panel
    tuya_demo = {
        "demo-tuya-thermostat": ("tuya_thermostat", "Demo floor heating", {
            "1": {"code": "switch", "type": "Boolean", "values": {}},
            "2": {"code": "temp_set", "type": "Integer", "values": {"min": 50, "max": 350, "scale": 1, "step": 5}},
            "3": {"code": "temp_current", "type": "Integer", "values": {"min": -100, "max": 500, "scale": 1}},
            "4": {"code": "mode", "type": "Enum", "values": {"range": ["auto", "manual", "holiday"]}},
            "5": {"code": "eco", "type": "Boolean", "values": {}},
            "6": {"code": "child_lock", "type": "Boolean", "values": {}},
            "36": {"code": "valve_state", "type": "Enum", "values": {"range": ["open", "close"]}},
            "102": {"code": "temp_floor", "type": "Integer", "values": {"min": 0, "max": 990, "scale": 1}}},
            {"1": True, "2": 215, "3": 198, "4": "manual", "5": False, "6": False, "36": "open", "102": 243}),
        "demo-tuya-heater": ("tuya_heater", "Demo infrared panel", {
            "1": {"code": "switch", "type": "Boolean", "values": {}},
            "2": {"code": "temp_set", "type": "Integer", "values": {"min": 5, "max": 40, "scale": 0, "step": 1}},
            "3": {"code": "temp_current", "type": "Integer", "values": {"min": -20, "max": 60, "scale": 0}}},
            {"1": False, "2": 20, "3": 18}),
    }

    async def demo_tuya(dev, cmd, value):
        kind, name, mapping, dps = tuya_demo[dev]
        roles = tuya_roles(tuya_functions(mapping))
        if cmd != "refresh":
            dps.update(tuya_command(cmd, value, roles, dps))
        REG.upsert(dev, kind, name, tuya_state(kind, roles, dps), True, lambda c, v, d=dev: demo_tuya(d, c, v))

    for dev in tuya_demo:
        await demo_tuya(dev, "refresh", None)
    await demo_hc("demo-dishwasher", dish, "refresh", None)
    await demo_hc("demo-oven", oven, "refresh", None)
    t0 = time.time()
    while True:
        el = int(time.time() - t0) % 180
        reported = {"applianceState": "RUNNING" if el < 120 else "END_OF_CYCLE",
                    "cyclePhase": "DRY" if el < 90 else ("COOL" if el < 120 else "UNAVAILABLE"),
                    "timeToEnd": max(0, 120 - el), "userSelections": {"programUID": "COTTON_PR_COTTONSECO"},
                    "doorState": "CLOSED", "remoteControl": "ENABLED"}
        REG.upsert("demo-dryer", "dryer", "Demo dryer", dryer_state(reported, "connected"), True, dry)
        await asyncio.sleep(5)


def seed_from_env(cfg: dict[str, Any]) -> None:
    """First start in Docker: take credentials from env vars. Afterwards config.json (with refreshed tokens) wins."""
    e = cfg.get("electrolux") or {}
    env = {k: os.environ.get("ELECTROLUX_" + k.upper()) for k in ("api_key", "access_token", "refresh_token")}
    if all(env.values()) and not aeg_configured(e):
        cfg.setdefault("electrolux", {}).update(env)
        save_config(cfg)
        log.info("[setup] AEG credentials taken from environment")
    f = cfg.get("fglair") or {}
    user, pw = os.environ.get("FGLAIR_USERNAME"), os.environ.get("FGLAIR_PASSWORD")
    if user and pw and not fglair_configured(f):
        cfg.setdefault("fglair", {}).update({"username": user, "password": pw,
                                             "region": os.environ.get("FGLAIR_REGION", "eu")})
        save_config(cfg)
        log.info("[setup] FGLair login taken from environment")


# ---------------------------------------------------------------- Claude (web and phone): MCP server
#
# Claude on claude.ai (web, phone apps) reaches the bridge through a public https address (Tailscale Funnel on
# this pc forwards it to 127.0.0.1:<claude.port>; nothing listens on the LAN for this). Three locks:
# * only Anthropic's published outbound addresses may use the MCP and token endpoints (claude.allowed_ips);
# * OAuth 2.1 with PKCE: connecting the connector in Claude opens a sign-in page here that asks the password set
#   on the setup page (stored as a PBKDF2 hash); Claude gets a 1 h access token and a rotating refresh token;
# * the SmartThings side uses an own OAuth app with a rotating refresh token in config.json (claude.st).
# Tokens are stored only as SHA-256 hashes (claude-tokens.json next to config.json). Nothing Claude asks or the
# answers are logged, only the tool name.

CLAUDE_DEFAULT_PORT = 8789
ANTHROPIC_NETS = ("160.79.104.0/21", "153.61.208.0/20")  # platform.claude.com/docs/en/api/ip-addresses
CLAUDE_REDIRECT_HOSTS = ("claude.ai", "claude.com")
CLAUDE_TOKENS = DATA / "claude-tokens.json"
ST_API = "https://api.smartthings.com/v1"
ST_OAUTH = "https://api.smartthings.com/oauth"
# A SmartThings CLI login (own profile, made once on a pc with the CLI) also works: public client with PKCE, the
# bridge keeps refreshing it. Used when the account may not create OAuth apps (403 on /apps).
ST_CLI_CLIENT = "d18cf96e-c626-4433-bf51-ddbb10c5d1ed"
ST_CLI_REFRESH = "https://auth-global.api.smartthings.com/oauth/token"
ST_SCOPES = ("r:devices:* x:devices:* r:locations:* x:locations:* r:scenes:* x:scenes:* r:rules:* x:rules:*")
CLAUDE_STATE: dict[str, Any] = {"codes": {}, "fails": [], "st_states": {}, "ip_warned": False}


def claude_cfg(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    return (cfg if cfg is not None else load_config()).get("claude") or {}


def claude_hash_password(pw: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, 300_000)
    return "pbkdf2$300000$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def claude_check_password(pw: str, stored: str) -> bool:
    try:
        _, n, salt, dk = stored.split("$")
        got = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), base64.b64decode(salt), int(n))
        return hmac.compare_digest(got, base64.b64decode(dk))
    except Exception:  # noqa: BLE001
        return False


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def claude_tokens() -> dict[str, Any]:
    try:
        return json.loads(CLAUDE_TOKENS.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"clients": {}, "access": {}, "refresh": {}}


def claude_save_tokens(t: dict[str, Any]) -> None:
    now = time.time()
    for k in ("access", "refresh"):
        t[k] = {h: v for h, v in t.get(k, {}).items() if v.get("exp", 0) > now}
    tmp = CLAUDE_TOKENS.with_suffix(".tmp")
    tmp.write_text(json.dumps(t, indent=1), encoding="utf-8")
    tmp.replace(CLAUDE_TOKENS)


def claude_redirect_ok(uri: str) -> bool:
    from urllib.parse import urlsplit
    u = urlsplit(uri or "")
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in CLAUDE_REDIRECT_HOSTS)


def claude_trusted_proxies() -> list[Any]:
    """Reverse proxies whose X-Forwarded-For is believed, besides loopback (Tailscale Funnel on this pc): e.g. the
    Caddy in the DMZ, STBRIDGE_TRUSTED_PROXIES="192.168.20.10"."""
    out = []
    for n in os.environ.get("STBRIDGE_TRUSTED_PROXIES", "").split(","):
        try:
            if n.strip():
                out.append(ipaddress.ip_network(n.strip(), strict=False))
        except ValueError:
            log.warning("[claude] STBRIDGE_TRUSTED_PROXIES: not an address: %s", n.strip())
    return out


def claude_client_ip(req) -> str:
    """The address of the caller. Behind Tailscale Funnel the request comes from this pc (loopback), behind a
    reverse proxy in STBRIDGE_TRUSTED_PROXIES from that proxy; the real address is then in X-Forwarded-For."""
    remote = req.remote or ""
    try:
        rip = ipaddress.ip_address(remote)
        loop = rip.is_loopback or any(rip in n for n in claude_trusted_proxies())
    except ValueError:
        loop = False
    if loop:
        xff = req.headers.get("X-Forwarded-For", "")
        if xff:
            return xff.split(",")[0].strip()
        return ""
    return remote


def claude_ip_allowed(req, cfg: dict[str, Any]) -> bool:
    c = claude_cfg(cfg)
    if c.get("ip_filter", True) is False:
        return True
    ip_s = claude_client_ip(req)
    if not ip_s:
        # no forwarded address (the tunnel did not add one): OAuth still protects every call
        if not CLAUDE_STATE["ip_warned"]:
            CLAUDE_STATE["ip_warned"] = True
            log.warning("[claude] the tunnel gives no caller address, address filter not applied")
        return True
    try:
        ip = ipaddress.ip_address(ip_s)
    except ValueError:
        return False
    nets = list(ANTHROPIC_NETS) + list(c.get("allowed_ips") or [])
    return any(ip in ipaddress.ip_network(n, strict=False) for n in nets)


def claude_public_url(req, cfg: dict[str, Any]) -> str:
    u = str(claude_cfg(cfg).get("public_url") or "").rstrip("/")
    if u:
        return u
    return f"https://{req.host}"


# ---------- SmartThings with the bridge's own OAuth app

class STCloud:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.cache: dict[str, Any] = {"t": 0}

    @staticmethod
    def configured(cfg: dict[str, Any] | None = None) -> bool:
        s = claude_cfg(cfg).get("st") or {}
        return bool(s.get("client_id") and s.get("refresh_token"))

    async def _token(self, session, force: bool = False) -> str:
        async with self.lock:
            cfg = load_config()
            s = (cfg.get("claude") or {}).get("st") or {}
            if not s.get("client_id"):
                raise RuntimeError("SmartThings is not connected yet (bridge setup page, Claude part)")
            if not force and s.get("access_token") and float(s.get("expires", 0)) > time.time() + 300:
                return s["access_token"]
            if not s.get("refresh_token"):
                raise RuntimeError("SmartThings is not connected yet (bridge setup page, Claude part)")
            cli = not s.get("client_secret")
            auth = None if cli else aiohttp.BasicAuth(s["client_id"], s["client_secret"])
            async with session.post(ST_CLI_REFRESH if cli else ST_OAUTH + "/token", auth=auth, data={
                    "grant_type": "refresh_token", "client_id": s["client_id"], "refresh_token": s["refresh_token"]}) as r:
                j = await r.json(content_type=None)
                if r.status != 200 or "access_token" not in j:
                    log.warning("[claude] SmartThings token refresh failed: HTTP %s %s", r.status,
                                str(j.get("error") if isinstance(j, dict) else "")[:80])
                    raise RuntimeError("SmartThings login expired: connect SmartThings again on the bridge setup page")
            cfg = load_config()
            s = cfg.setdefault("claude", {}).setdefault("st", {})
            s["access_token"] = j["access_token"]
            s["expires"] = time.time() + float(j.get("expires_in", 86400))
            if j.get("refresh_token"):
                s["refresh_token"] = j["refresh_token"]
            save_config(cfg)
            log.info("[claude] SmartThings token refreshed")
            return s["access_token"]

    async def call(self, method: str, path: str, body: Any = None, retry: bool = True) -> Any:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            tok = await self._token(session)
            url = path if path.startswith("http") else ST_API + path
            async with session.request(method, url, json=body, headers={"Authorization": "Bearer " + tok,
                                                                          "Accept": "application/json"}) as r:
                if r.status == 401 and retry:
                    await self._token(session, force=True)
                    return await self.call(method, path, body, False)
                txt = await r.text()
                try:
                    j = json.loads(txt) if txt else None
                except ValueError:
                    j = txt
                if r.status >= 400:
                    err = j.get("error") if isinstance(j, dict) else j
                    raise RuntimeError(f"SmartThings {method} {path.split('?')[0]}: HTTP {r.status} {str(err)[:300]}")
                return j

    async def all(self, path: str) -> list[Any]:
        items, nxt = [], path
        for _ in range(20):
            if not nxt:
                break
            j = await self.call("GET", nxt)
            items += (j or {}).get("items") or []
            nxt = (((j or {}).get("_links") or {}).get("next") or {}).get("href")
        return items

    async def load(self, force: bool = False) -> dict[str, Any]:
        c = self.cache
        if not force and c.get("loc") and time.time() - c["t"] < 120:
            return c
        locs = await self.all("/locations")
        if not locs:
            raise RuntimeError("no SmartThings location")
        want = str(claude_cfg().get("location") or "").lower()
        c["loc"] = next((x for x in locs if want and (x["locationId"] == want or x["name"].lower() == want)), locs[0])
        lid = c["loc"]["locationId"]
        c["rooms"] = await self.all(f"/locations/{lid}/rooms")
        c["devices"] = await self.all(f"/devices?locationId={lid}")
        c["t"] = time.time()
        return c


ST_CLOUD = STCloud()


def _norm(s: Any) -> str:
    import unicodedata
    s = unicodedata.normalize("NFD", str(s or "").lower())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def _label(d: dict) -> str:
    return d.get("label") or d.get("name") or ""


def _caps(d: dict) -> list[str]:
    out: list[str] = []
    for c in d.get("components") or []:
        for x in c.get("capabilities") or []:
            if x.get("id") not in out:
                out.append(x.get("id"))
    return out


def _room(c: dict, rid: Any) -> str:
    return next((r.get("name") for r in c.get("rooms") or [] if r.get("roomId") == rid), "")


def _brief(c: dict, d: dict) -> dict:
    return {"name": _label(d), "id": d.get("deviceId"), "room": _room(c, d.get("roomId")),
            "type": (d.get("ocf") or {}).get("ocfDeviceType") or d.get("deviceTypeName") or d.get("type"),
            "capabilities": _caps(d)}


def st_flat_status(s: dict) -> dict:
    out: dict[str, Any] = {}
    for comp, cs in (s.get("components") or {}).items():
        for cap, attrs in (cs or {}).items():
            for a, v in (attrs or {}).items():
                if not isinstance(v, dict) or v.get("value") is None:
                    continue
                if re.match(r"^(supported|available)", a) or len(json.dumps(v["value"])) > 300:
                    continue
                key = ("" if comp == "main" else comp + ".") + cap + "." + a
                out[key] = f"{v['value']} {v['unit']}" if v.get("unit") else v["value"]
    return out


def st_find_device(c: dict, q: str) -> dict:
    if not q:
        raise ValueError("device is required")
    devs = c.get("devices") or []
    for d in devs:
        if d.get("deviceId") == q:
            return d
    n = _norm(q)
    hits = [d for d in devs if _norm(_label(d)) == n]
    if not hits:
        hits = [d for d in devs if n in _norm(_label(d))]
    if not hits:
        words = n.split()
        hits = [d for d in devs if all(w in _norm(_label(d) + " " + _room(c, d.get("roomId"))) for w in words)]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ValueError(f'No device matches "{q}". Use list_devices.')
    raise ValueError(f'"{q}" matches {len(hits)} devices: ' + "; ".join(
        f"{_label(d)} ({_room(c, d.get('roomId'))}, {d.get('deviceId')})" for d in hits[:15]) +
        ". Use the exact name or the id.")


def st_lock_check(cmd: str, capability: str) -> None:
    mode = str(claude_cfg().get("locks") or "full").lower()
    if capability != "lock" or mode == "full" or (mode == "lock" and cmd == "lock"):
        return
    raise ValueError(f"Locks are {'lock only' if mode == 'lock' else 'read only'} for Claude (bridge setting).")


GET_MANY_KEYS = ("switch.switch", "switchLevel.level", "temperatureMeasurement.temperature", "lock.lock",
                 "contactSensor.contact", "motionSensor.motion", "powerMeter.power", "battery.battery",
                 "windowShade.windowShade", "thermostatMode.thermostatMode", "thermostatHeatingSetpoint.heatingSetpoint",
                 "airConditionerMode.airConditionerMode", "presenceSensor.presence",
                 "relativeHumidityMeasurement.humidity", "mediaPlayback.playbackStatus")


def series_compact(events: list[dict], bucket: int, want: str = "") -> dict[str, Any]:
    """History events (any order) per attribute. Numbers: "MM-DD HH:MM=avg" per bucket (UTC), min and max of the
    whole period. Other values: the changes, oldest first (at most 300)."""
    by: dict[str, list[tuple[float, Any]]] = {}
    for e in events:
        key = f"{e.get('component') or 'main'}.{e.get('attribute')}" if (e.get("component") or "main") != "main" \
            else str(e.get("attribute"))
        if want and want not in key.lower() and want not in str(e.get("capability") or "").lower():
            continue
        by.setdefault(key, []).append(((e.get("epoch") or 0) / 1000, e.get("value")))
    out: dict[str, Any] = {}
    for key, rows in by.items():
        rows.sort(key=lambda r: r[0])
        nums = [(t, v) for t, v in rows if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if len(nums) == len(rows) and rows:
            b: dict[int, list[float]] = {}
            for t, v in nums:
                b.setdefault(int(t // bucket), []).append(float(v))
            pts = [time.strftime("%m-%d %H:%M", time.gmtime(k * bucket)) + "=" + f"{sum(v) / len(v):.1f}".rstrip("0").rstrip(".")
                   for k, v in sorted(b.items())]
            vals = [v for _, v in nums]
            out[key] = {"n": len(nums), "min": min(vals), "max": max(vals), "avg_per_bucket_utc": " ".join(pts)}
        else:
            ch = [time.strftime("%m-%d %H:%M", time.gmtime(t)) + "=" + str(v)[:40] for t, v in rows]
            out[key] = {"n": len(rows), "changes_utc": ch[-300:]}
    return out


async def st_tool(name: str, a: dict) -> Any:
    st = ST_CLOUD
    if name == "list_rooms":
        c = await st.load(True)
        return {"location": c["loc"]["name"], "rooms": [
            {"name": r.get("name"), "id": r.get("roomId"),
             "devices": sum(1 for d in c["devices"] if d.get("roomId") == r.get("roomId"))} for r in c["rooms"]]}
    if name == "list_devices":
        c = await st.load(True)
        ds = c["devices"]
        if a.get("room"):
            ds = [d for d in ds if _norm(a["room"]) in _norm(_room(c, d.get("roomId")))]
        if a.get("name"):
            ds = [d for d in ds if _norm(a["name"]) in _norm(_label(d))]
        if a.get("capability"):
            ds = [d for d in ds if a["capability"] in _caps(d)]
        return {"count": len(ds), "devices": [_brief(c, d) for d in ds]}
    if name == "get_status":
        c = await st.load()
        d = st_find_device(c, a.get("device", ""))
        s, h = await asyncio.gather(st.call("GET", f"/devices/{d['deviceId']}/status"),
                                    st.call("GET", f"/devices/{d['deviceId']}/health"), return_exceptions=True)
        if isinstance(s, Exception):
            raise s
        return {**_brief(c, d), "health": None if isinstance(h, Exception) else (h or {}).get("state"),
                "status": st_flat_status(s)}
    if name == "get_many":
        r = await st_tool("list_devices", a)
        if r["count"] > 80:
            raise ValueError(f"{r['count']} devices; narrow it down with room, name or capability")

        async def one(d):
            try:
                s = st_flat_status({"components": {"main": await st.call("GET", f"/devices/{d['id']}/components/main/status")}})
                return {"name": d["name"], "room": d["room"],
                        **{k.split(".")[1]: s[k] for k in GET_MANY_KEYS if k in s}}
            except Exception as ex:  # noqa: BLE001
                return {"name": d["name"], "room": d["room"], "error": str(ex)[:120]}
        out = []
        for i in range(0, len(r["devices"]), 10):
            out += await asyncio.gather(*(one(d) for d in r["devices"][i:i + 10]))
        return out
    if name == "send_command":
        c = await st.load()
        d = st_find_device(c, a.get("device", ""))
        cap, cmd = str(a.get("capability", "")), str(a.get("command", ""))
        if not cap or not cmd:
            raise ValueError("capability and command are required")
        st_lock_check(cmd, cap)
        body = {"commands": [{"component": a.get("component") or "main", "capability": cap, "command": cmd,
                              "arguments": a.get("args") or []}]}
        r = await st.call("POST", f"/devices/{d['deviceId']}/commands", body)
        log.info("[claude] command %s %s to %s", cap, cmd, _label(d))
        return {"device": _label(d), "room": _room(c, d.get("roomId")), "sent": body["commands"][0],
                "result": (((r or {}).get("results") or [{}])[0]).get("status", "ACCEPTED")}
    if name in ("list_scenes", "run_scene"):
        c = await st.load()
        scenes = await st.all(f"/scenes?locationId={c['loc']['locationId']}")
        if name == "list_scenes":
            return [{"name": x.get("sceneName"), "id": x.get("sceneId")} for x in scenes]
        q = str(a.get("scene", ""))
        hits = [x for x in scenes if x.get("sceneId") == q or _norm(x.get("sceneName")) == _norm(q)] or \
               [x for x in scenes if _norm(q) and _norm(q) in _norm(x.get("sceneName"))]
        if len(hits) != 1:
            raise ValueError(("Several scenes match: " + "; ".join(x.get("sceneName") for x in hits)) if hits
                             else f'No scene matches "{q}"')
        await st.call("POST", f"/scenes/{hits[0]['sceneId']}/execute")
        log.info("[claude] scene %s", hits[0].get("sceneName"))
        return {"ran": hits[0].get("sceneName")}
    if name in ("get_mode", "set_mode"):
        c = await st.load()
        lid = c["loc"]["locationId"]
        modes = (await st.call("GET", f"/locations/{lid}/modes") or {}).get("items") or []
        if name == "get_mode":
            cur = await st.call("GET", f"/locations/{lid}/modes/current") or {}
            return {"current": cur.get("label") or cur.get("name"), "modes": [m.get("label") or m.get("name") for m in modes]}
        m = next((m for m in modes if _norm(m.get("label") or m.get("name")) == _norm(a.get("mode"))), None)
        if not m:
            raise ValueError("Unknown mode. Modes: " + ", ".join(m.get("label") or m.get("name") for m in modes))
        await st.call("PUT", f"/locations/{lid}/modes/current", {"modeId": m["id"]})
        log.info("[claude] mode %s", m.get("label") or m.get("name"))
        return {"mode": m.get("label") or m.get("name")}
    if name == "device_history":
        c = await st.load()
        d = st_find_device(c, a.get("device", ""))
        n = max(1, min(100, int(a.get("limit") or 20)))
        j = await st.call("GET", f"/history/devices?locationId={c['loc']['locationId']}&deviceId={d['deviceId']}&limit={n}")
        return {"device": _label(d), "events": [{"time": e.get("time"), "attribute": f"{e.get('capability')}.{e.get('attribute')}",
                                                 "value": e.get("value"), "unit": e.get("unit")}
                                                for e in ((j or {}).get("items") or [])[:n]]}
    if name == "device_series":
        # compact history of one device: from the local store when claude.history is on (as far back as it goes),
        # otherwise the 7 days SmartThings keeps. Numbers as one value per bucket, other attributes as changes.
        c = await st.load()
        d = st_find_device(c, a.get("device", ""))
        local = bool(claude_cfg().get("history")) and HISTORY_FILE.exists()
        hours = max(1, min(87600 if local else 168, int(a.get("hours") or 48)))
        bucket = max(5, min(10080, int(a.get("bucket") or 60))) * 60
        want = str(a.get("attribute") or "").lower()
        since = (time.time() - hours * 3600) * 1000
        events: list[dict] = []
        if local:
            events = await asyncio.to_thread(history_open().events, d["deviceId"], int(since))
        else:
            url = f"/history/devices?locationId={c['loc']['locationId']}&deviceId={d['deviceId']}&limit=200"
            for _ in range(60):
                j = await st.call("GET", url) or {}
                items = j.get("items") or []
                events += [e for e in items if (e.get("epoch") or 0) >= since]
                url = ((j.get("_links") or {}).get("next") or {}).get("href")
                if not url or not items or (items[-1].get("epoch") or 0) < since:
                    break
        return {"device": _label(d), "hours": hours, "source": "local history" if local else "SmartThings (7 days)",
                "events": len(events), "series": series_compact(events, bucket, want)}
    if name == "hot_water":
        if not (claude_cfg().get("history") and HISTORY_FILE.exists()):
            raise ValueError("the local history is off")
        c = await st.load()
        hours = max(1.0, min(24 * 90.0, float(a.get("hours") or 48)))
        since = int((time.time() - hours * 3600) * 1000)
        h = history_open()
        probe = st_find_device(c, a.get("device") or "Climate Boiler Hot Water Out")

        async def ev(label: str) -> list[dict]:
            try:
                return await asyncio.to_thread(h.events, st_find_device(c, label)["deviceId"], since - 3600000)
            except Exception:  # noqa: BLE001
                return []
        pe = await asyncio.to_thread(h.events, probe["deviceId"], since - 3600000)
        pts = [(e["epoch"], e["value"]) for e in pe
               if e["attribute"] == "temperature" and isinstance(e["value"], (int, float))]
        light: list = []  # the "Light Bathroom" lamps are in the bedroom bathroom (bath, washbasin): no shower info
        voice = [e["epoch"] for e in await ev("Echo Bathroom") if e["attribute"] == "lastCommandTime"]
        draws = [d for d in hot_water_events(pts, light, voice) if d["start_ms"] >= since]

        def loc(ms: int | None) -> str | None:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000)) if ms else None
        days: dict[str, dict[str, Any]] = {}
        for d in draws:
            day = days.setdefault((loc(d["start_ms"]) or "")[:10],
                                  {"showers": 0, "shower_minutes": [0.0, 0.0], "shower_minutes_est": 0.0, "taps": 0})
            if d["kind"] == "shower":
                day["showers"] += 1
                day["shower_minutes_est"] += d["minutes_est"] if d["minutes_est"] is not None else d["minutes"][0]
                day["shower_minutes"][0] += d["minutes"][0]
                day["shower_minutes"][1] += d["minutes"][1] or d["minutes"][0]
            else:
                day["taps"] += 1
        for day in days.values():
            day["shower_minutes"] = [round(x) for x in day["shower_minutes"]]
            day["shower_minutes_est"] = round(day["shower_minutes_est"], 1)
        return {"device": _label(probe), "hours": hours, "per_day": days,
                # context (DS 5-12): the "Light Bathroom" lamps are in the bathroom of the master bedroom (bath and
                # washbasin), Echo Bathroom is in the shower room
                "draws": [{"start": loc(d["start_ms"]), "kind": d["kind"], "minutes": d["minutes"],
                           "minutes_est": d["minutes_est"], "peak": d["peak"],
                           "from": d["from"], "ongoing": d["ongoing"],
                           "voice_echo_shower_room": d["bathroom_voice"]} for d in draws],
                "note": ("minutes is a range: from the last flat report to the first falling one; minutes_est follows the "
                         "cooling line back to the last flat value (about half a minute exact)")}
    if name == "history_status":
        if not claude_cfg().get("history"):
            return {"history": "off (claude.history in config.json)"}
        return {"history": "on", "max_gb": round(history_max_bytes() / 1024 ** 3, 2),
                **await asyncio.to_thread(history_open().stats)}
    if name == "alexa_requests":
        return await alexa_requests_tool(a)
    if name == "delete_routine":
        # only with the exact id and the exact current name, so a slip in one of the two deletes nothing
        c = await st.load()
        lid = c["loc"]["locationId"]
        base = "https://client.smartthings.com/rules"
        # rules made through the public API (list_routines) are not on the app's address: that answers 403 for them
        rule = next((x for x in await st.all(f"/rules?locationId={lid}") if x.get("id") == a["id"]), None)
        if rule:
            base = "/rules"
        else:
            rule = await st.call("GET", f"{base}/{a['id']}?locationId={lid}")
        if not rule or rule.get("name") != a.get("name"):
            raise ValueError("id and name do not match one routine; nothing deleted")
        await st.call("DELETE", f"{base}/{a['id']}?locationId={lid}")
        log.info("[claude] routine deleted %s", rule["name"])
        return {"deleted": rule["name"], "id": a["id"]}
    if name == "set_routines_status":
        # turn many app routines on or off at once, without changing them (move to Home Assistant, 20-12)
        c = await st.load()
        lid = c["loc"]["locationId"]
        base = "https://client.smartthings.com/rules"
        status = a.get("status")
        if status not in ("Enabled", "Disabled"):
            raise ValueError("status must be Enabled or Disabled")
        ids = a.get("ids") or []
        if not isinstance(ids, list) or not ids or len(ids) > 200:
            raise ValueError("ids must be a list of 1..200 routine ids")

        def strip_ids(x):
            if isinstance(x, dict):
                return {k: strip_ids(v) for k, v in x.items() if k != "id"}
            if isinstance(x, list):
                return [strip_ids(v) for v in x]
            return x

        out = []
        for rid in ids:
            try:
                rule = await st.call("GET", f"{base}/{rid}?locationId={lid}")
                if not rule or not rule.get("actions"):
                    out.append({"id": rid, "error": "not found"})
                    continue
                if rule.get("status") == status:
                    out.append({"id": rid, "name": rule.get("name"), "status": status, "changed": False})
                    continue
                body = {"name": rule["name"], "actions": strip_ids(rule["actions"]), "status": status}
                for k in ("timeZoneId", "sequence", "meta"):
                    if k in rule:
                        body[k] = rule[k]
                r = await st.call("PUT", f"{base}/{rid}?locationId={lid}", body)
                out.append({"id": rid, "name": (r or {}).get("name"), "status": (r or {}).get("status"), "changed": True})
            except Exception as e:  # noqa: BLE001 - report per routine, go on with the rest
                out.append({"id": rid, "error": str(e)[:200]})
        log.info("[claude] %d routines set to %s", sum(1 for x in out if x.get("changed")), status)
        return out
    if name in ("list_app_routines", "get_routine", "update_routine", "create_routine"):
        # the routines made in the SmartThings app live on client.smartthings.com (the public /rules only shows
        # rules made through the API by the same client)
        c = await st.load()
        lid = c["loc"]["locationId"]
        base = "https://client.smartthings.com/rules"
        if name == "list_app_routines":
            j = await st.call("GET", f"{base}?locationId={lid}&max=500")
            items = (j or {}).get("items") or []
            q = _norm(a.get("name"))
            return [{"name": x.get("name"), "id": x.get("id"), "status": x.get("status")}
                    for x in items if not q or q in _norm(x.get("name"))]
        if name == "get_routine":
            return await st.call("GET", f"{base}/{a['id']}?locationId={lid}")
        rule = a.get("rule")
        if isinstance(rule, str):
            rule = json.loads(rule)
        if not isinstance(rule, dict) or not rule.get("name") or not isinstance(rule.get("actions"), list):
            raise ValueError("rule must be an object with name and actions")
        body = {"name": rule["name"], "actions": rule["actions"]}
        # meta too: without it a hidden rule (meta.hidden) becomes a visible routine in the app
        for k in ("timeZoneId", "sequence", "meta"):
            if k in rule:
                body[k] = rule[k]
        # status Enabled/Disabled: turn an app routine off without deleting it (move to Home Assistant, 20-12)
        if rule.get("status") in ("Enabled", "Disabled"):
            body["status"] = rule["status"]
        if name == "update_routine":
            r = await st.call("PUT", f"{base}/{a['id']}?locationId={lid}", body)
        else:
            r = await st.call("POST", f"{base}?locationId={lid}", body)
        log.info("[claude] routine %s %s", "updated" if name == "update_routine" else "created", body["name"])
        return {"id": (r or {}).get("id"), "name": (r or {}).get("name"), "status": (r or {}).get("status")}
    if name == "auto_signal_values":
        c = await st.load()
        lid = c["loc"]["locationId"]
        base = "https://client.smartthings.com/rules"
        q = _norm(a.get("name") or "zz Auto: wijziging")
        items = ((await st.call("GET", f"{base}?locationId={lid}&max=500")) or {}).get("items") or []
        res = []
        for x in items:
            if q not in _norm(x.get("name")):
                continue
            rule = await st.call("GET", f"{base}/{x['id']}?locationId={lid}")
            acts, n = auto_signal_values(rule.get("actions"))
            row = {"name": rule.get("name"), "id": x["id"], "parts": len(rule.get("actions") or []),
                   "parts_after": len(acts), "changed": n}
            meta = rule.get("meta")
            if isinstance(a.get("hidden"), bool) and bool((meta or {}).get("hidden")) != a["hidden"]:
                meta = {**(meta or {}), "hidden": a["hidden"]}
                row["hidden"] = a["hidden"]
                n = n or -1   # only the hidden flag changes
            if n and a.get("apply"):
                body = {"name": rule["name"], "actions": acts}
                for k in ("timeZoneId", "sequence"):
                    if k in rule:
                        body[k] = rule[k]
                if meta is not None:
                    body["meta"] = meta
                try:
                    await st.call("PUT", f"{base}/{x['id']}?locationId={lid}", body)
                    row["applied"] = True
                    log.info("[claude] routine %s: %d level signal(s) now send their value", rule["name"], n)
                except Exception as e:
                    row["error"] = str(e)[:300]
            res.append(row)
        return {"apply": bool(a.get("apply")), "rules": res}
    if name in ("list_routines", "run_routine"):
        c = await st.load()
        lid = c["loc"]["locationId"]
        rules = await st.all(f"/rules?locationId={lid}")
        if name == "list_routines":
            return [{"name": x.get("name"), "id": x.get("id"), "status": x.get("status")} for x in rules]
        x = next((y for y in rules if y.get("id") == a.get("routine") or _norm(y.get("name")) == _norm(a.get("routine"))), None)
        if not x:
            raise ValueError(f'No routine named "{a.get("routine")}"')
        await st.call("POST", f"/rules/execute/{x['id']}?locationId={lid}")
        log.info("[claude] routine %s", x.get("name"))
        return {"ran": x.get("name")}
    raise ValueError("unknown tool " + name)


_OBJ = {"type": "object", "properties": {}}
CLAUDE_TOOLS = [
    {"name": "list_rooms", "description": "List the rooms of the SmartThings home with the number of devices in each.",
     "inputSchema": _OBJ, "annotations": {"readOnlyHint": True}},
    {"name": "list_devices", "description": "List SmartThings devices (name, id, room, type, capabilities). Optional "
     "filters: room, text in the name, capability id (switch, lock, temperatureMeasurement, thermostatHeatingSetpoint, ...).",
     "inputSchema": {"type": "object", "properties": {"room": {"type": "string"}, "name": {"type": "string"},
                                                      "capability": {"type": "string"}}},
     "annotations": {"readOnlyHint": True}},
    {"name": "get_status", "description": "Current state of one device (by name or id): every attribute with its "
     "value (switch.switch, temperatureMeasurement.temperature, lock.lock, battery.battery, ...) and online state.",
     "inputSchema": {"type": "object", "properties": {"device": {"type": "string"}}, "required": ["device"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "get_many", "description": "Main values of many devices at once (switch, level, temperature, lock, "
     "contact, motion, power, battery, shade, thermostat). Filter by room, capability or name. For questions like "
     "'which lights are on' or 'is everything locked'.",
     "inputSchema": {"type": "object", "properties": {"room": {"type": "string"}, "capability": {"type": "string"},
                                                      "name": {"type": "string"}}},
     "annotations": {"readOnlyHint": True}},
    {"name": "send_command", "description": "Send a command to a device (by name or id). Examples: capability "
     "'switch' command 'on'/'off'; 'switchLevel' 'setLevel' args [50]; 'windowShade' 'open'/'close'/'pause'; "
     "'windowShadeLevel' 'setShadeLevel' args [30]; 'thermostatHeatingSetpoint' 'setHeatingSetpoint' args [20]; "
     "'lock' 'lock'/'unlock'; 'colorTemperature' 'setColorTemperature' args [2700]. Use get_status first to see the "
     "capabilities of the device.",
     "inputSchema": {"type": "object", "properties": {"device": {"type": "string"}, "capability": {"type": "string"},
                                                      "command": {"type": "string"}, "args": {"type": "array", "items": {}},
                                                      "component": {"type": "string", "description": "default main"}},
                     "required": ["device", "capability", "command"]}},
    {"name": "list_scenes", "description": "List the scenes (manual routines) of the home.", "inputSchema": _OBJ,
     "annotations": {"readOnlyHint": True}},
    {"name": "run_scene", "description": "Run a scene by name or id.",
     "inputSchema": {"type": "object", "properties": {"scene": {"type": "string"}}, "required": ["scene"]}},
    {"name": "get_mode", "description": "Current location mode (Home, Away, Night, ...) and the modes available.",
     "inputSchema": _OBJ, "annotations": {"readOnlyHint": True}},
    {"name": "set_mode", "description": "Set the location mode by name.",
     "inputSchema": {"type": "object", "properties": {"mode": {"type": "string"}}, "required": ["mode"]}},
    {"name": "device_series", "description": "History of one device, compact: every numeric attribute as the average "
     "per bucket (bucket in minutes, default 60; times UTC) with min and max, other attributes as the list of changes. "
     "hours = how far back (default 48; at most 168 from SmartThings, 10 years when the local history is on); "
     "attribute = only attributes or capabilities with this text in the name (e.g. temperature, setpoint, switch).",
     "inputSchema": {"type": "object", "properties": {"device": {"type": "string"}, "hours": {"type": "number"},
                     "bucket": {"type": "number"}, "attribute": {"type": "string"}}, "required": ["device"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "hot_water", "description": "Hot water use from the local history of a probe on the pipe out of the "
     "boiler (default device 'Climate Boiler Hot Water Out'): every draw with start (local time), how long the water "
     "flowed (a range: the probe may be silent on a plateau), peak temperature, shower or tap, and whether "
     "Echo Bathroom (in the shower room) heard a voice command; plus showers per day. hours = how far back "
     "(default 48).", "inputSchema": {"type": "object", "properties": {"hours": {"type": "number"},
                                                                      "device": {"type": "string"}}},
     "annotations": {"readOnlyHint": True}},
    {"name": "history_status", "description": "The local history store: on or off, number of events and devices, "
     "oldest and newest event, size, the busiest attributes of the last 24 hours, the number of Echo requests (Alexa "
     "skill, oldest and newest) and the number of Echo voice events kept (7 days).",
     "inputSchema": {"type": "object", "properties": {}}, "annotations": {"readOnlyHint": True}},
    {"name": "alexa_requests", "description": "Requests to the private Alexa skill (shopping lists), as kept in the "
     "local history (without limit): newest first, time in UTC and Europe/Amsterdam, intent, item and list (what was "
     "heard, the match code and the matched value), what Alexa said, pending question, error. hours = how far back "
     "(default 72; 0 or 'all' = everything); text = only requests with this text in the item, list, what was said or "
     "the intent; limit default 100, at most 1000.",
     "inputSchema": {"type": "object", "properties": {"hours": {"type": ["number", "string"]}, "text": {"type": "string"},
                                                      "limit": {"type": "number"}}},
     "annotations": {"readOnlyHint": True}},
    {"name": "device_history", "description": "Recent events of one device, newest first (default 20, at most 100).",
     "inputSchema": {"type": "object", "properties": {"device": {"type": "string"}, "limit": {"type": "number"}},
                     "required": ["device"]}, "annotations": {"readOnlyHint": True}},
    {"name": "list_routines", "description": "List the routines of the home (name, id, status).", "inputSchema": _OBJ,
     "annotations": {"readOnlyHint": True}},
    {"name": "list_app_routines", "description": "List all routines made in the SmartThings app (name, id, status). "
     "Optional filter: text in the name.", "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}},
     "annotations": {"readOnlyHint": True}},
    {"name": "get_routine", "description": "Full definition (Rules API JSON: name, actions with if, conditions, "
     "commands) of one routine by id.", "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}},
                                                         "required": ["id"]}, "annotations": {"readOnlyHint": True}},
    {"name": "set_routines_status", "description": "Admin: turn SmartThings app routines on or off (status Enabled "
     "or Disabled) without changing them. ids = list of routine ids. Only for routines the owner asked about.",
     "inputSchema": {"type": "object", "properties": {"ids": {"type": "array", "items": {"type": "string"}},
                                                      "status": {"type": "string", "enum": ["Enabled", "Disabled"]}},
                     "required": ["ids", "status"]}},
    {"name": "update_routine", "description": "Replace a routine by id with a new definition (object with name and "
     "actions in the Rules API format, as returned by get_routine). Always read it with get_routine first and keep "
     "everything that should not change (also meta: a hidden rule has meta.hidden = true). Optional rule.status "
     "Enabled or Disabled turns an app routine on or off without deleting it.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "rule": {"type": "object"}},
                     "required": ["id", "rule"]}},
    {"name": "create_routine", "description": "Create a new routine (object with name and actions in the Rules API "
     "format). Conditions can use remains (for example mode stays Away for 12 hours).",
     "inputSchema": {"type": "object", "properties": {"rule": {"type": "object"}}, "required": ["rule"]}},
    {"name": "auto_signal_values", "description": "Auto Mode: make the hidden change rules (name contains "
     "'zz Auto: wijziging', or the text in name) send the value with every level signal, so the Auto Mode driver "
     "(2026-12-02a or later) can ignore measuring errors: 'level:<lamp>' gets the lamp's level, 'shade:<shade>' is "
     "split into a part for the position (with value) and a part for open/closed (without). Parts that already "
     "send a value stay as they are. hidden = true/false also sets whether the rules are hidden in the app. Without "
     "apply = true it only reports what would change.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}, "apply": {"type": "boolean"},
                                                      "hidden": {"type": "boolean"}}}},
    {"name": "delete_routine", "description": "Delete one routine. Only after the owner asked for this routine in "
     "the chat. id = the exact routine id, name = its exact current name (both must match). Cannot be undone.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                     "required": ["id", "name"]}},
    {"name": "run_routine", "description": "Run a routine by exact name or id.",
     "inputSchema": {"type": "object", "properties": {"routine": {"type": "string"}}, "required": ["routine"]}},
]


# ---------- Admin tools for Claude (off by default; setup page, Claude part)
# Lets Claude maintain this home without a pc with a screen: read the hub log, list and update Edge drivers from
# a GitHub commit, read the bridge log and update the bridge itself from a GitHub commit. No shell, no free
# commands: every tool does one fixed thing. Only the GitHub owner(s) in ADMIN_OWNERS, repositories named
# smartthings-..., a commit id (not a branch) so what runs is exactly what was reviewed; a new driver only from a
# channel this home already uses and only on hubs named explicitly. Every admin action is written to bridge.log.

ADMIN_OWNERS = ("Stoeckie",)
ADMIN_BRIDGE_REPO = "smartthings-stoeckie-bridge"
ADMIN_MAX_TAR = 8 * 1024 * 1024
ADMIN_SECRET_RES = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)((?:access|refresh)_?token|api_?key|password|secret|setup_?code|pin)([\"'\s:=]+)[^\s,\"'}]{4,}"),
    re.compile(r"\b\d{3}-\d{2}-\d{3}\b"),  # HomeKit setup code
    re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b(?=[^\n]{0,20}(?:token|key))", re.I),
)
ADMIN_STATE: dict[str, Any] = {"hubs": None, "hubs_t": 0.0, "busy": False}
RESTART_CODE = 75  # run.cmd starts the bridge again for this exit code (and applies stoeckie_bridge.next.py)
# run.sh (Docker image) does the same on Linux and exports STBRIDGE_RUNNER=sh. There the Python packages belong to
# the image: an update that needs other packages is refused (rebuild the image on the host), run-tail.cmd is ignored.


def runner_sh() -> bool:
    return os.environ.get("STBRIDGE_RUNNER") == "sh"


def admin_enabled(cfg: dict[str, Any] | None = None) -> bool:
    return bool((claude_cfg(cfg).get("admin") or {}).get("enabled"))


def admin_mask(text: str) -> str:
    text = ADMIN_SECRET_RES[0].sub(lambda m: m.group(1) + "***", text)
    text = ADMIN_SECRET_RES[1].sub(lambda m: m.group(1) + m.group(2) + "***", text)
    text = ADMIN_SECRET_RES[2].sub("***-**-***", text)
    return ADMIN_SECRET_RES[3].sub("***", text)


def admin_ref(ref: Any) -> str:
    ref = str(ref or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{7,40}", ref):
        raise ValueError("ref: a commit id (7 to 40 hex characters), not a branch name")
    return ref


def admin_repo(owner: Any, repo: Any) -> tuple[str, str]:
    owner, repo = str(owner or ADMIN_OWNERS[0]), str(repo or "")
    if owner not in ADMIN_OWNERS:
        raise ValueError(f"owner must be one of {', '.join(ADMIN_OWNERS)}")
    if not re.fullmatch(r"smartthings-[a-z0-9-]{1,60}", repo):
        raise ValueError("repo: a repository named smartthings-...")
    return owner, repo


async def admin_fetch_tree(owner: str, repo: str, ref: str) -> dict[str, bytes]:
    """Files of a repository at a commit, from GitHub (codeload), as {path inside the repo: bytes}."""
    import io
    import tarfile
    url = f"https://codeload.github.com/{owner}/{repo}/tar.gz/{ref}"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
        async with session.get(url) as r:
            if r.status != 200:
                raise RuntimeError(f"GitHub {owner}/{repo}@{ref}: HTTP {r.status}")
            chunks: list[bytes] = []
            total = 0
            async for chunk in r.content.iter_chunked(65536):  # read() gives only what has arrived so far
                total += len(chunk)
                if total > ADMIN_MAX_TAR:
                    raise RuntimeError("repository archive too large")
                chunks.append(chunk)
            data = b"".join(chunks)
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        for m in tf.getmembers():
            if not m.isfile():
                continue
            parts = m.name.split("/", 1)
            if len(parts) < 2 or parts[1].startswith("/") or ".." in parts[1].split("/"):
                continue
            f = tf.extractfile(m)
            if f is not None:
                out[parts[1]] = f.read()
    return out


def admin_driver_zip(files: dict[str, bytes], path: str) -> tuple[bytes, dict[str, Any]]:
    """The Edge driver package as the SmartThings CLI makes it: config.yml, fingerprints/search-parameters,
    profiles/*.yml and src/ without tests."""
    import io
    import zipfile
    base = (path.strip("/") + "/") if path.strip("/") else ""
    if ".." in base.split("/"):
        raise ValueError("path")

    def get(name: str) -> bytes | None:
        for ext in (".yaml", ".yml"):
            if base + name + ext in files:
                return files[base + name + ext]
        return None

    cfg_raw = get("config")
    if cfg_raw is None:
        raise RuntimeError(f"no config.yaml in {base or 'the repository root'}")
    m = re.search(rb"(?m)^packageKey:\s*[\"']?([A-Za-z0-9._-]+)", cfg_raw)
    n = re.search(rb"(?m)^name:\s*[\"']?([^\"'\r\n]+)", cfg_raw)
    if not m:
        raise RuntimeError("config.yaml has no packageKey")
    if base + "src/init.lua" not in files:
        raise RuntimeError("no src/init.lua")
    buf = io.BytesIO()
    count = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("config.yml", cfg_raw)
        for opt in ("fingerprints", "search-parameters"):
            raw = get(opt)
            if raw is not None:
                z.writestr(opt + ".yml", raw)
        for name, raw in sorted(files.items()):
            if not name.startswith(base):
                continue
            rel = name[len(base):]
            if rel.startswith("profiles/") and rel.count("/") == 1 and rel.endswith((".yaml", ".yml")):
                z.writestr("profiles/" + rel[9:].rsplit(".", 1)[0] + ".yml", raw)
                count += 1
            elif rel.startswith("src/"):
                inner = rel[4:]
                if inner.startswith(("test/", "tests/")) or inner.count("/") > 8:
                    continue
                z.writestr(rel, raw)
                count += 1
    return buf.getvalue(), {"packageKey": m.group(1).decode(), "name": (n.group(1).decode().strip() if n else ""),
                            "files": count}


async def admin_st_raw(method: str, url: str, data: bytes | None = None, ctype: str | None = None,
                       body: Any = None) -> Any:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as session:
        tok = await ST_CLOUD._token(session)
        hdr = {"Authorization": "Bearer " + tok, "Accept": "application/json"}
        if ctype:
            hdr["Content-Type"] = ctype
        kw: dict[str, Any] = {"data": data} if data is not None else {"json": body}
        async with session.request(method, url, headers=hdr, **kw) as r:
            txt = await r.text()
            try:
                j = json.loads(txt) if txt else None
            except ValueError:
                j = txt
            if r.status >= 400:
                raise RuntimeError(f"SmartThings {method} {url.split('?')[0].replace('https://api.smartthings.com', '')}"
                                   f": HTTP {r.status} {admin_mask(str(j))[:400]}")
            return j


async def _st_try(method: str, url: str, body: Any = None, accept: str = "application/json") -> tuple[int, Any]:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
        tok = await ST_CLOUD._token(session)
        hdr = {"Authorization": "Bearer " + tok, "Accept": accept}
        async with session.request(method, url, headers=hdr, json=body) as r:
            txt = await r.text()
            try:
                return r.status, (json.loads(txt) if txt else None)
            except ValueError:
                return r.status, txt[:300]


async def admin_device_preferences(a: dict[str, Any]) -> Any:
    """Read the settings of a device, or change some (values = {name: value}). Never for HomeKit codes or keys."""
    c = await ST_CLOUD.load(True)
    d = st_find_device(c, a.get("device", ""))
    did = d["deviceId"]
    values = a.get("values")
    tried: list[str] = []
    cur: Any = None
    for host in ("https://api.smartthings.com", "https://client.smartthings.com"):
        for acc in ("application/json", "application/vnd.smartthings+json;v=20170916", "*/*"):
            st_, j = await _st_try("GET", f"{host}/devices/{did}/preferences", None, acc)
            tried.append(f"GET {host.split('//')[1].split('.')[0]} {acc.split(';')[0]}: {st_}")
            if st_ < 300:
                cur = j
                break
        if cur is not None:
            break
    if not values:
        txt = json.dumps(cur)
        if re.search(r"(?i)homekit|setup.?code|password|token|secret|key\b", txt):
            return {"device": _label(d), "note": "not shown (may hold a code or key)", "tried": tried}
        return {"device": _label(d), "preferences": cur, "tried": tried}
    if not isinstance(values, dict) or any(re.search(r"(?i)code|password|token|secret|key", k) for k in values):
        raise ValueError("values: {name: value}, no codes or keys")
    prefs = (cur or {}).get("values") if isinstance(cur, dict) else None
    # client API (as the app): a list of {name, preferenceType, value}
    ptype = {k: (v or {}).get("preferenceType") for k, v in (prefs or {}).items()} if isinstance(prefs, dict) else {}
    bodies: list[Any] = [[{"name": k, "preferenceType": ptype.get(k), "value": v} for k, v in values.items()],
                         [{"preferenceId": k, "value": v} for k, v in values.items()],
                         [{"name": k, "value": v} for k, v in values.items()]]
    if isinstance(prefs, dict):
        new = json.loads(json.dumps(prefs))
        for k, v in values.items():
            ent = new.get(k) if isinstance(new.get(k), dict) else {}
            ent["value"] = v
            new[k] = ent
        bodies.append({"values": new})
    bodies.append({"values": {k: {"value": v} for k, v in values.items()}})
    bodies.append({k: v for k, v in values.items()})
    for host in ("https://client.smartthings.com",):
        for method in ("PUT",):
            for b in bodies:
                st_, j = await _st_try(method, f"{host}/devices/{did}/preferences", b,
                                       "application/vnd.smartthings+json;v=20170916")
                msg = ((j or {}).get("error") or {}) if isinstance(j, dict) else {}
                detail = (msg.get("message") or "") + " " + json.dumps(msg.get("details") or "")[:200] if msg else str(j)[:80]
                tried.append(f"{method} {host.split('//')[1].split('.')[0]}: {st_} {detail if st_ >= 300 else ''}")
                if st_ < 300:
                    log.info("[admin] preferences of %s changed: %s", _label(d), ", ".join(values))
                    return {"device": _label(d), "changed": list(values), "tried": tried}
    raise RuntimeError("SmartThings refused: " + "; ".join(tried)[:900])


async def admin_hubs(force: bool = False) -> list[dict[str, Any]]:
    if not force and ADMIN_STATE["hubs"] and time.time() - ADMIN_STATE["hubs_t"] < 600:
        return ADMIN_STATE["hubs"]
    items = await ST_CLOUD.all("/devices?type=HUB")
    hubs = []
    for d in items:
        full = await ST_CLOUD.call("GET", f"/devices/{d['deviceId']}")
        hd = ((full or {}).get("hub") or {}).get("hubData") or {}
        hubs.append({"name": d.get("label") or d.get("name"), "id": d["deviceId"], "ip": hd.get("localIP"),
                     "firmware": hd.get("hubFirmwareVersion") or hd.get("firmwareVersion")})
    ADMIN_STATE.update(hubs=hubs, hubs_t=time.time())
    return hubs


async def admin_find_hub(name: Any) -> dict[str, Any]:
    hubs = await admin_hubs()
    q = _norm(str(name or ""))
    hit = [h for h in hubs if q and (q == _norm(h["id"]) or q in _norm(h["name"] or "") or q == h.get("ip"))]
    if len(hit) != 1:
        raise ValueError("hub: one of " + ", ".join(f"{h['name']} ({h['ip']})" for h in hubs))
    return hit[0]


async def admin_installed(hub: dict[str, Any]) -> list[dict[str, Any]]:
    j = await admin_st_raw("GET", f"https://api.smartthings.com/hubdevices/{hub['id']}/drivers")
    items = j if isinstance(j, list) else (j or {}).get("items") or []
    return [{"driverId": x.get("driverId"), "name": x.get("name"), "version": x.get("version"),
             "channelId": x.get("channelId"), "packageKey": x.get("packageKey")} for x in items]


async def admin_hub_log(a: dict[str, Any]) -> dict[str, Any]:
    hub = await admin_find_hub(a.get("hub"))
    if not hub.get("ip"):
        raise RuntimeError("the hub reports no local address")
    seconds = max(5, min(600, int(float(a.get("seconds") or 60))))
    want = str(a.get("driver") or "").strip().lower()
    rx = re.compile(str(a["match"])) if a.get("match") else None
    levels = {"trace": 0, "debug": 1, "info": 2, "warn": 3, "error": 4, "fatal": 5}
    min_level = levels.get(str(a.get("level") or "trace").lower(), 0)
    limit = max(10, min(2000, int(a.get("limit") or 500)))
    cfg = load_config()
    pins = (claude_cfg(cfg).get("admin") or {}).get("hub_pins") or {}
    lines: list[str] = []
    dropped = 0
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=seconds + 20, sock_read=None)) as session:
        tok = await ST_CLOUD._token(session)
        hdr = {"Authorization": "Bearer " + tok, "Accept": "text/event-stream"}
        pin = pins.get(hub["ip"])
        ssl_arg: Any = aiohttp.Fingerprint(bytes.fromhex(pin)) if pin else False
        url = f"https://{hub['ip']}:9495/drivers/logs"
        end = time.monotonic() + seconds
        async with session.get(url, headers=hdr, ssl=ssl_arg) as r:
            if r.status in (401, 403):
                raise RuntimeError(f"hub refused the log (HTTP {r.status})")
            if r.status != 200:
                raise RuntimeError(f"hub log: HTTP {r.status}")
            if not pin:
                try:
                    der = r.connection.transport.get_extra_info("ssl_object").getpeercert(binary_form=True)
                    cfg = load_config()
                    ad = cfg.setdefault("claude", {}).setdefault("admin", {})
                    ad.setdefault("hub_pins", {})[hub["ip"]] = hashlib.sha256(der).hexdigest()
                    save_config(cfg)
                except Exception:  # noqa: BLE001
                    pass
            while time.monotonic() < end:
                try:
                    raw = await asyncio.wait_for(r.content.readline(), timeout=max(0.5, end - time.monotonic()))
                except asyncio.TimeoutError:
                    break
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except ValueError:
                    continue
                lvl = ev.get("log_level")
                lvl_n = lvl if isinstance(lvl, int) else levels.get(str(lvl).lower(), 2)
                name = str(ev.get("driver_name") or "")
                msg = str(ev.get("message") or "")
                if lvl_n < min_level or (want and want not in name.lower() and want != str(ev.get("driver_id"))):
                    continue
                text = admin_mask(f"{ev.get('timestamp', '')} {name}  {msg}")
                if rx and not rx.search(text):
                    continue
                if len(lines) >= limit:
                    dropped += 1
                    continue
                lines.append(text[:600])
    log.info("[admin] hub log %s, %d s, driver %r: %d lines", hub["name"], seconds, want, len(lines))
    return {"hub": hub["name"], "seconds": seconds, "lines": lines, "more_lines_dropped": dropped}


async def admin_deploy(a: dict[str, Any]) -> dict[str, Any]:
    owner, repo = admin_repo(a.get("owner"), a.get("repo"))
    ref = admin_ref(a.get("ref"))
    path = str(a.get("path") or "")
    if ADMIN_STATE["busy"]:
        raise RuntimeError("another admin action is running")
    ADMIN_STATE["busy"] = True
    try:
        files = await admin_fetch_tree(owner, repo, ref)
        if not path and "config.yaml" not in files and "config.yml" not in files and "driver/config.yaml" in files:
            path = "driver"
        package, info = admin_driver_zip(files, path)
        hubs = await admin_hubs(True)
        want_hubs = [x.strip() for x in str(a.get("hubs") or "").split(",") if x.strip()]
        new_on = [await admin_find_hub(x) for x in want_hubs]
        channel = str(a.get("channel") or "").strip()
        where: list[tuple[dict[str, Any], dict[str, Any]]] = []
        channels_seen: set[str] = set()
        for h in hubs:
            for d in await admin_installed(h):
                if d.get("channelId"):
                    channels_seen.add(d["channelId"])
                if d.get("packageKey") == info["packageKey"] or (not d.get("packageKey") and d.get("name") == info["name"]):
                    where.append((h, d))
        # a new install (or one more hub): on the hubs named in "hubs", from a channel this home already uses
        for h in new_on:
            if any(h["id"] == x["id"] for x, _ in where):
                continue
            ch = channel or next((d.get("channelId") for _, d in where if d.get("channelId")), "")
            if not ch:
                raise ValueError("channel: the id of your driver channel (a new driver; see admin_hubs)")
            if ch not in channels_seen:
                raise ValueError("channel: only a channel that already has a driver installed on a hub of this home")
            where.append((h, {"channelId": ch, "new": True}))
        if not where:
            raise RuntimeError(f"driver {info['packageKey']} is not installed on a hub of this home: name the hub(s) "
                               "in 'hubs' (and 'channel') to install it")
        log.info("[admin] deploy %s/%s@%s %s (%d files) to %s", owner, repo, ref, info["packageKey"], info["files"],
                 ", ".join(h["name"] for h, _ in where))
        up = await admin_st_raw("POST", "https://api.smartthings.com/drivers/package", data=package,
                                ctype="application/zip")
        driver_id, version = up.get("driverId"), up.get("version")
        done = []
        channels = {d["channelId"] for _, d in where if d.get("channelId")}
        for ch in channels:
            await admin_st_raw("POST", f"https://api.smartthings.com/distchannels/{ch}/drivers",
                               body={"driverId": driver_id, "version": version})
        for h, d in where:
            await admin_st_raw("PUT", f"https://api.smartthings.com/hubdevices/{h['id']}/drivers/{driver_id}",
                               body={"channelId": d.get("channelId")})
            done.append(h["name"] + (" (new)" if d.get("new") else ""))
        log.info("[admin] deployed %s version %s to %s", info["packageKey"], version, ", ".join(done))
        return {"packageKey": info["packageKey"], "driverId": driver_id, "version": version, "hubs": done,
                "files": info["files"], "note": "the hub restarts the driver within about a minute; check with hub_log"}
    finally:
        ADMIN_STATE["busy"] = False


def admin_bridge_log(a: dict[str, Any]) -> dict[str, Any]:
    n = max(10, min(2000, int(a.get("lines") or 200)))
    rx = re.compile(str(a["match"])) if a.get("match") else None
    try:
        with open(LOG_FILE, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 4 * 1024 * 1024))
            raw = f.read().decode("utf-8", "replace").splitlines()
    except OSError as ex:
        raise RuntimeError(f"bridge.log: {ex}") from None
    if rx:
        raw = [x for x in raw if rx.search(x)]
    return {"version": VERSION, "lines": [admin_mask(x)[:600] for x in raw[-n:]]}


STAGED = DATA / "update-staged"
STAGE_HOURS = 24
PKG_MIN_AGE_DAYS = 0  # owner 20-12-2026: always the newest version (security fixes first); a package must exist on PyPI


def _req_pins(raw: bytes) -> dict[str, str]:
    """{package: version} of a requirements.txt made by uv/pip-compile (name==version lines)."""
    out = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        m = re.match(r"^([A-Za-z0-9_.-]+)==([^\s;\\]+)", line.strip())
        if m:
            out[m.group(1).lower().replace("_", "-")] = m.group(2)
    return out


async def _pkg_age_days(session, name: str, version: str) -> float | None:
    try:
        async with session.get(f"https://pypi.org/pypi/{name}/{version}/json") as r:
            if r.status != 200:
                return None
            j = await r.json()
        times = [u.get("upload_time_iso_8601") for u in j.get("urls") or [] if u.get("upload_time_iso_8601")]
        if not times:
            return None
        first = min(dt.datetime.fromisoformat(t.replace("Z", "+00:00")) for t in times)
        return (dt.datetime.now(dt.timezone.utc) - first).total_seconds() / 86400
    except Exception:  # noqa: BLE001
        return None


def _load_test(path: Path, want: str) -> tuple[bool, str]:
    import subprocess
    chk = subprocess.run(
        [sys.executable, "-c", "import importlib.util,sys;s=importlib.util.spec_from_file_location('nb',sys.argv[1]);"
         "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);print(m.VERSION)", str(path)],
        capture_output=True, text=True, timeout=120, cwd=str(HERE), env={**os.environ, "STBRIDGE_DATA": str(DATA)})
    ok = chk.returncode == 0 and chk.stdout.strip() == want
    return ok, admin_mask((chk.stderr or chk.stdout)[-600:])


def _restart_into(new: bytes, version: str, ref: str) -> None:
    (HERE / "stoeckie_bridge.next.py").write_bytes(new)
    log.info("[admin] bridge update %s -> %s (%s), restarting", VERSION, version, ref)
    asyncio.get_running_loop().call_later(2, lambda: os._exit(RESTART_CODE))


def staged_update() -> dict[str, Any] | None:
    try:
        meta = json.loads((STAGED / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if time.time() - float(meta.get("t", 0)) > STAGE_HOURS * 3600:
        return None
    return meta


RUN_TAIL = "bridge/run-tail.cmd"
_RUN_PY = re.compile(rb'(?m)^"[^"\r\n]*python\.exe" "[^"\r\n]*stoeckie_bridge\.py"[^\r\n]*\r?\n')


def run_split(raw: bytes) -> tuple[bytes, bytes] | None:
    """run.cmd = head (own to this pc, up to and including the line that starts the bridge) + tail (what runs after
    the bridge stops). While the bridge runs, cmd.exe waits at a byte offset just after that line and reads the rest
    of the file again when the bridge stops, so only the tail may change: the head stays byte for byte the same."""
    m = _RUN_PY.search(raw)
    return (raw[:m.end()], raw[m.end():]) if m else None


def run_tail_check(tail: bytes) -> bytes:
    """The new tail from the repo, as CRLF lines; refuses what would break the head/tail rule."""
    try:
        text = tail.decode("ascii")
    except UnicodeDecodeError:
        raise RuntimeError("run-tail.cmd is not plain ASCII") from None
    lines = [ln.rstrip() for ln in text.replace("\r", "").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    out = ("\r\n".join(lines) + "\r\n").encode("ascii")
    if len(out) > 4096 or not lines:
        raise RuntimeError("run-tail.cmd is empty or too long")
    if _RUN_PY.search(out) or "goto loop" not in text:
        raise RuntimeError("run-tail.cmd may not start the bridge itself and must go back to :loop")
    return out


def run_tail_now() -> bytes | None:
    try:
        sp = run_split((HERE / "run.cmd").read_bytes())
    except OSError:
        return None
    return sp[1] if sp else None


def run_tail_write(tail: bytes) -> None:
    """Swap the tail of run.cmd (the head stays the same bytes). Previous run.cmd kept as run.prev.cmd."""
    raw = (HERE / "run.cmd").read_bytes()
    sp = run_split(raw)
    if not sp:
        raise RuntimeError("run.cmd has no line that starts the bridge")
    (HERE / "run.prev.cmd").write_bytes(raw)
    tmp = HERE / "run.cmd.tmp"
    tmp.write_bytes(sp[0] + tail)
    os.replace(tmp, HERE / "run.cmd")


async def _pkg_changes(req_old: bytes, req_new: bytes) -> list[dict[str, Any]]:
    old_p, new_p = _req_pins(req_old), _req_pins(req_new)
    changes = []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        for name in sorted(set(old_p) | set(new_p)):
            if old_p.get(name) == new_p.get(name):
                continue
            age = await _pkg_age_days(session, name, new_p[name]) if name in new_p else None
            changes.append({"package": name, "from": old_p.get(name), "to": new_p.get(name),
                            "age_days": None if age is None else round(age, 1)})
    young = [c for c in changes if c["to"] and (c["age_days"] is None or c["age_days"] < PKG_MIN_AGE_DAYS)]
    if young:
        raise RuntimeError("packages not found on PyPI: " + ", ".join(
            f"{c['package']} {c['to']}" for c in young))
    if b"--hash=sha256:" not in req_new:
        raise RuntimeError("the new requirements.txt has no hashes")
    return changes


async def admin_bridge_update(a: dict[str, Any]) -> dict[str, Any]:
    ref = admin_ref(a.get("ref"))
    sh = runner_sh()
    if not sh and (not (HERE / "run.cmd").exists()
                   or b"stoeckie_bridge.next.py" not in (HERE / "run.cmd").read_bytes()):
        raise RuntimeError("this installation can not update itself yet (run install-remote once from a pc)")
    files = await admin_fetch_tree(ADMIN_OWNERS[0], ADMIN_BRIDGE_REPO, ref)
    new = files.get("bridge/stoeckie_bridge.py")
    if not new:
        raise RuntimeError("no bridge/stoeckie_bridge.py at that commit")
    m = re.search(rb'(?m)^VERSION = "([^"]+)"', new)
    if not m:
        raise RuntimeError("no VERSION in the new bridge")
    version = m.group(1).decode()
    req_new = files.get("bridge/requirements.txt")
    req_old = (HERE / "requirements.txt").read_bytes() if (HERE / "requirements.txt").exists() else b""
    req_changed = req_new is not None and req_new.replace(b"\r", b"") != req_old.replace(b"\r", b"")
    if sh and req_changed:
        raise RuntimeError("this version needs other Python packages: in Docker those come with the image, so "
                           "update on the host instead (git pull, then docker compose up -d --build)")
    tail_new = None if sh else files.get(RUN_TAIL)
    tail_old = None if sh else run_tail_now()
    tail_changed = False
    if tail_new is not None:
        tail_new = run_tail_check(tail_new)
        if tail_old is None:
            raise RuntimeError("run.cmd here has no line that starts the bridge; run install-remote once from a pc")
        tail_changed = tail_new.replace(b"\r", b"").strip() != tail_old.replace(b"\r", b"").strip()
    if req_changed or tail_changed:
        # other packages or a new run.cmd: only after DS approves on the setup page (a phone on the own network will do)
        changes = []
        if req_changed:
            changes = await _pkg_changes(req_old, req_new)
        STAGED.mkdir(parents=True, exist_ok=True)
        (STAGED / "stoeckie_bridge.py").write_bytes(new)
        (STAGED / "requirements.txt").unlink(missing_ok=True)
        (STAGED / "run-tail.cmd").unlink(missing_ok=True)
        if req_changed:
            (STAGED / "requirements.txt").write_bytes(req_new)
        if tail_changed:
            (STAGED / "run-tail.cmd").write_bytes(tail_new)
        meta = {"t": time.time(), "ref": ref, "from": VERSION, "to": version, "changes": changes, "state": "waiting",
                "run_tail_old": tail_old.decode("ascii", "replace") if tail_changed else None,
                "run_tail_new": tail_new.decode("ascii") if tail_changed else None}
        (STAGED / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        what = ([", ".join(f"{c['package']} {c['from']}->{c['to']}" for c in changes)] if changes else []) + (
            ["new run.cmd tail"] if tail_changed else [])
        log.info("[admin] bridge update %s -> %s (%s) waiting for approval on the setup page (%s)",
                 VERSION, version, ref, "; ".join(what))
        return {"needs_approval": True, "from": VERSION, "to": version, "ref": ref, "package_changes": changes,
                "run_cmd_change": tail_changed,
                "note": f"approve on the bridge setup page, Claude part (/setup/claude), within {STAGE_HOURS} hours"}
    nxt = HERE / "stoeckie_bridge.next.py"
    nxt.write_bytes(new)
    ok, err = await asyncio.get_running_loop().run_in_executor(None, _load_test, nxt, version)
    if not ok:
        nxt.unlink(missing_ok=True)
        raise RuntimeError("the new bridge does not load: " + err)
    nxt.unlink(missing_ok=True)
    _restart_into(new, version, ref)
    return {"from": VERSION, "to": version, "ref": ref,
            "note": "the bridge restarts in a few seconds; if the new version does not start, "
                    + ("run.sh" if sh else "run.cmd") + " puts the old one back. Check with bridge_log after a minute."}


async def apply_staged_update() -> None:
    """After approval on the setup page: install the packages (exact versions with hashes), test that the new bridge
    loads, then restart into it. If it does not load, the previous packages are installed again."""
    import subprocess
    meta = staged_update()
    if not meta:
        return

    def state(st: str, detail: str = "") -> None:
        meta.update(state=st, detail=detail[-600:])
        (STAGED / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

    def pip(req: Path) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
                               "--require-hashes", "--no-deps", "-r", str(req)],
                              capture_output=True, text=True, timeout=900, cwd=str(HERE))
    loop = asyncio.get_running_loop()
    req = STAGED / "requirements.txt"
    if req.exists():
        state("installing packages")
        log.info("[admin] approved bridge update to %s: installing packages", meta["to"])
        r = await loop.run_in_executor(None, pip, req)
        if r.returncode != 0:
            state("failed", "pip: " + admin_mask(r.stderr or r.stdout))
            log.warning("[admin] package install failed: %s", admin_mask((r.stderr or r.stdout)[-300:]))
            return
    test = STAGED / "stoeckie_bridge.py"
    ok, err = await loop.run_in_executor(None, _load_test, test, meta["to"])
    if not ok:
        state("failed", "the new bridge does not load: " + err)
        log.warning("[admin] new bridge does not load%s", ", previous packages back" if req.exists() else "")
        if req.exists() and (HERE / "requirements.txt").exists():
            await loop.run_in_executor(None, pip, HERE / "requirements.txt")
        return
    import shutil
    if req.exists():
        if (HERE / "requirements.txt").exists():
            shutil.copyfile(HERE / "requirements.txt", HERE / "requirements.prev.txt")
        shutil.copyfile(req, HERE / "requirements.txt")
    tail = STAGED / "run-tail.cmd"
    if tail.exists():
        try:
            run_tail_write(tail.read_bytes())
        except (OSError, RuntimeError) as e:
            state("failed", f"run.cmd: {e}")
            log.warning("[admin] run.cmd not changed: %s", e)
            return
        log.info("[admin] run.cmd tail replaced (previous in run.prev.cmd)")
    state("done")
    if meta["to"] != VERSION or req.exists():
        _restart_into(test.read_bytes(), meta["to"], meta["ref"])


def admin_mark_update_ok() -> None:
    """Called once the bridge has run for a minute: an update that got this far is kept."""
    for f in ("update-pending.flag",):
        try:
            (HERE / f).unlink(missing_ok=True)
        except OSError:
            pass
    try:
        (HERE / "update-ok.flag").write_text(VERSION)
    except OSError:
        pass


CAP_NAME = re.compile(r"^[a-z][A-Za-z0-9]{1,60}$")
CAP_TAG = re.compile(r"^[a-z]{2}(-[A-Z]{2})?$")


async def _cap_exists(cid: str) -> bool:
    try:
        await admin_st_raw("GET", f"https://api.smartthings.com/capabilities/{cid}/1")
        return True
    except RuntimeError as ex:
        if "HTTP 404" in str(ex) or "HTTP 403" in str(ex):  # 403: a namespace this token can not read
            return False
        raise


def _cap_norm(d: dict[str, Any]) -> Any:
    """What a capability definition says, without the fields SmartThings adds (empty enumCommands and the like)."""
    def clean(v: Any) -> Any:
        if isinstance(v, dict):
            return {k: clean(x) for k, x in v.items() if x not in ([], {}, None)}
        if isinstance(v, list):
            return [clean(x) for x in v]
        return v
    return clean({k: d.get(k) for k in ("name", "attributes", "commands")})


async def admin_capability(a: dict[str, Any]) -> dict[str, Any]:
    """Create or update a custom capability of this home's own namespace from a GitHub commit: <path>/<name>.json
    (definition), <name>-pres.json (presentation) and <name>-<tag>.json (translations), as in the driver repos."""
    ref = admin_ref(a.get("ref"))
    owner, repo = admin_repo(a.get("owner"), a.get("repo"))
    name = str(a.get("name") or "")
    if not CAP_NAME.match(name):
        raise RuntimeError("name = the capability name without namespace, like robotMission")
    path = str(a.get("path") or "capabilities").strip("/")
    if not re.match(r"^[A-Za-z0-9_./-]{1,80}$", path) or ".." in path:
        raise RuntimeError("bad path")
    files = await admin_fetch_tree(owner, repo, ref)

    def load(fn: str) -> Any:
        raw = files.get(f"{path}/{fn}")
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except ValueError as ex:
            raise RuntimeError(f"{path}/{fn} is not valid JSON: {ex}") from None
    definition = load(f"{name}.json")
    if not isinstance(definition, dict):
        raise RuntimeError(f"no {path}/{name}.json at that commit")
    pres = load(f"{name}-pres.json")
    tags = {}
    for k in files:
        m = re.match(rf"^{re.escape(path)}/{re.escape(name)}-([A-Za-z-]+)\.json$", k)
        if m and m.group(1) != "pres":
            if not CAP_TAG.match(m.group(1)):
                raise RuntimeError(f"bad language tag in {k}")
            tags[m.group(1)] = load(k.split("/")[-1])
    nss = await admin_st_raw("GET", "https://api.smartthings.com/capabilities/namespaces")
    items = nss if isinstance(nss, list) else (nss or {}).get("items") or []
    own = sorted({str(n.get("name") if isinstance(n, dict) else n) for n in items
                  if (n.get("name") if isinstance(n, dict) else n)
                  and str((n.get("ownerType") if isinstance(n, dict) else "") or "user").lower() != "smartthings"})
    want = str(a.get("namespace") or "")
    if want:
        if want not in own:
            raise RuntimeError(f"namespace {want} is not one of this account's: {', '.join(own) or 'none'}")
        ns = want
    elif len(own) == 1:
        ns = own[0]
    elif len(have := [n for n in own if await _cap_exists(f"{n}.{name}")]) == 1:
        ns = have[0]  # the namespace that already has this capability
    else:
        raise RuntimeError(f"capability namespaces of this account: {', '.join(own) or 'none'} "
                           f"(answer shape {type(nss).__name__}, {len(items)} items); pass namespace")
    cid = f"{ns}.{name}"
    base = f"https://api.smartthings.com/capabilities/{cid}/1"
    done = []
    cur = await _cap_get(base)
    body = {k: v for k, v in definition.items() if k not in ("id", "version", "status")}
    if cur is None:
        try:
            made = await admin_st_raw("POST", f"https://api.smartthings.com/capabilities?namespace={ns}", body=body)
        except RuntimeError as ex:
            # just made: for some minutes SmartThings answers 403 to the GET and 422 "already exists" to the POST
            if "HTTP 422" not in str(ex) or "already exists" not in str(ex):
                raise
            made = {"id": cid}
            done.append("definition exists (still being published)")
        else:
            done.append("definition created")
        if (made or {}).get("id") != cid:
            raise RuntimeError(f"SmartThings made {made.get('id') if made else '?'} instead of {cid}: check the name "
                               f"in {name}.json")
    elif _cap_norm(cur) != _cap_norm(body):
        await admin_st_raw("PUT", base, body=body)
        done.append("definition updated")
    else:
        done.append("definition unchanged")
    pres = {**pres, "id": cid, "version": 1} if isinstance(pres, dict) else None
    try:
        done += await _cap_extras(base, pres, tags)
    except CapNotReady:
        # a new capability: SmartThings refuses its presentation and translations (403) until it is published,
        # seen 2026-11-20: refused after 1, 2 and 4 minutes, accepted after about 15. Keep trying in the background.
        _cap_later(cid, base, pres, tags)
        done.append(f"presentation and translations: SmartThings does not accept them yet (new capability); the bridge "
                    f"tries again every {CAP_RETRY_SECS // 60} minutes for {CAP_RETRY_SECS * CAP_RETRY_TRIES // 60} "
                    f"minutes, see bridge_log '[admin] capability'")
    log.info("[admin] capability %s from %s@%s: %s", cid, repo, ref[:12], ", ".join(done))
    return {"capability": cid, "done": done,
            "note": "the app may need a few minutes (or a restart) before a changed presentation shows"}


class CapNotReady(RuntimeError):
    pass


CAP_RETRY_SECS, CAP_RETRY_TRIES = 120, 15
CAP_LATER: dict[str, asyncio.Task] = {}


async def _cap_get(url: str) -> Any:
    """GET, or None when absent. SmartThings answers 403 (not 404) for a capability, presentation or translation
    that does not exist (yet), also in the own namespace; a real lack of rights shows in the write that follows."""
    try:
        return await admin_st_raw("GET", url)
    except RuntimeError as ex:
        if "HTTP 404" in str(ex) or "HTTP 403" in str(ex):
            return None
        raise


async def _cap_write(method: str, url: str, body: Any) -> None:
    try:
        await admin_st_raw(method, url, body=body)
    except RuntimeError as ex:
        if "HTTP 403" in str(ex):
            raise CapNotReady(str(ex)) from None
        raise


async def _cap_extras(base: str, pres: dict[str, Any] | None, tags: dict[str, Any]) -> list[str]:
    done = []
    if pres is not None:
        if await _cap_get(base + "/presentation") is None:
            await _cap_write("POST", base + "/presentation", pres)
            done.append("presentation created")
        else:
            await _cap_write("PUT", base + "/presentation", pres)
            done.append("presentation updated")
    for tag, loc in sorted(tags.items()):
        loc = {**(loc or {}), "tag": tag}
        if await _cap_get(f"{base}/i18n/{tag}") is None:
            try:
                await _cap_write("POST", base + "/i18n", loc)
                done.append(f"{tag} created")
                continue
            except RuntimeError as ex:
                # SmartThings makes an "en" translation by itself with a new capability
                if isinstance(ex, CapNotReady) or "already exists" not in str(ex):
                    raise
        await _cap_write("PUT", f"{base}/i18n/{tag}", loc)
        done.append(f"{tag} updated")
    return done


def _cap_later(cid: str, base: str, pres: dict[str, Any] | None, tags: dict[str, Any]) -> None:
    old = CAP_LATER.get(cid)
    if old and not old.done():
        old.cancel()

    async def run() -> None:
        for i in range(1, CAP_RETRY_TRIES + 1):
            await asyncio.sleep(CAP_RETRY_SECS)
            try:
                done = await _cap_extras(base, pres, tags)
            except CapNotReady:
                continue
            except Exception as ex:  # noqa: BLE001
                log.warning("[admin] capability %s: presentation and translations failed: %s", cid, str(ex)[:300])
                return
            log.info("[admin] capability %s after %d min: %s", cid, i * CAP_RETRY_SECS // 60, ", ".join(done))
            return
        log.warning("[admin] capability %s: SmartThings still refuses the presentation after %d min; run "
                    "capability_put again later", cid, CAP_RETRY_TRIES * CAP_RETRY_SECS // 60)
    CAP_LATER[cid] = asyncio.get_running_loop().create_task(run())


ST_GET_OK = re.compile(
    r"^/(devices/[0-9a-f-]{36}(/status|/health|/presentation)?"
    r"|presentation(/deviceconfig)?\?[A-Za-z0-9=&._%-]{1,200}"
    r"|capabilities/[A-Za-z0-9]+\.[A-Za-z0-9]+/\d+(/presentation|/i18n/[a-z]{2})?"
    r"|deviceprofiles/[0-9a-f-]{36})$")


async def admin_st_get(a: dict[str, Any]) -> Any:
    """Read only: a few SmartThings API paths that explain how the app shows a device."""
    path = str(a.get("path") or "")
    if not ST_GET_OK.match(path):
        raise RuntimeError("path not allowed; allowed: /devices/<id>[/status|/health|/presentation], "
                           "/presentation[/deviceconfig]?..., /capabilities/<ns.name>/<v>[/presentation|/i18n/<tag>], "
                           "/deviceprofiles/<id>")
    j = await admin_st_raw("GET", "https://api.smartthings.com" + path)
    txt = admin_mask(json.dumps(j, ensure_ascii=False))
    return json.loads(txt) if len(txt) < 60000 else {"truncated": txt[:60000]}


async def admin_st_export(a: dict[str, Any]) -> Any:
    """Read only: write every SmartThings routine (app and API), scene, room, mode and device (with its status) to
    data/st_export.json.gz, for rebuilding them elsewhere (Home Assistant). Nothing is changed in SmartThings."""
    st = ST_CLOUD
    c = await st.load()
    lid = c["loc"]["locationId"]
    base = "https://client.smartthings.com/rules"
    out: dict[str, Any] = {"exported": time.time(), "locationId": lid, "errors": []}
    items = ((await st.call("GET", f"{base}?locationId={lid}&max=500")) or {}).get("items") or []
    out["app_rules"] = []
    for x in items:
        try:
            out["app_rules"].append(await st.call("GET", f"{base}/{x['id']}?locationId={lid}"))
        except Exception as e:
            out["errors"].append({"app_rule": x.get("id"), "error": str(e)[:200]})
    out["api_rules"] = await st.all(f"/rules?locationId={lid}")
    out["scenes"] = await st.all(f"/scenes?locationId={lid}")
    out["scene_details"] = {}
    for sc in out["scenes"]:
        sid = sc.get("sceneId") or sc.get("id")
        bid = sc.get("behaviorId") or sid
        got = {}
        for key, url in (("scene", f"https://client.smartthings.com/scenes/{sid}?locationId={lid}"),
                         ("behavior", f"https://client.smartthings.com/behaviors/{bid}?locationId={lid}"),
                         ("rule", f"https://client.smartthings.com/rules/{bid}?locationId={lid}"),
                         ("api_scene", f"/scenes/{sid}?locationId={lid}")):
            try:
                got[key] = await st.call("GET", url)
            except Exception as e:
                out["errors"].append({"scene": sid, "url": key, "error": str(e)[:120]})
        out["scene_details"][sid] = got
    out["rooms"] = await st.all(f"/locations/{lid}/rooms")
    try:
        out["modes"] = await st.call("GET", f"/locations/{lid}/modes")
    except Exception as e:
        out["errors"].append({"modes": str(e)[:200]})
    out["devices"] = await st.all(f"/devices?locationId={lid}")
    out["status"] = {}
    for d in out["devices"]:
        try:
            out["status"][d["deviceId"]] = await st.call("GET", f"/devices/{d['deviceId']}/status")
        except Exception as e:
            out["errors"].append({"status": d.get("deviceId"), "error": str(e)[:120]})
    raw = admin_mask(json.dumps(out, ensure_ascii=False)).encode()
    path = DATA / "st_export.json.gz"
    await asyncio.to_thread(path.write_bytes, gzip.compress(raw))
    return {"file": str(path), "bytes": path.stat().st_size, "app_rules": len(out["app_rules"]),
            "api_rules": len(out["api_rules"]), "scenes": len(out["scenes"]), "devices": len(out["devices"]),
            "errors": out["errors"][:20]}



# ---------------------------------------------------------------- heat plan (config "heat_plan")
# A pick list in the SmartThings app for one thermostat, e.g. no choice / away / home / fire tonight. An option can
# carry a setpoint; it holds between "from" and "until" (local time, may pass midnight). At "until" the thermostat
# gets its own setpoint back and the pick returns to the first option. A setpoint somebody changed by hand in the
# meantime is left alone.
#   "heat_plan": {"name": "Evening living room", "device": "Floor Heating Living", "from": "13:00", "until": "00:00",
#                 "none": "No choice", "options": {"Away": 18, "Home": null, "Fire": 18.5}}
HEATPLAN_FILE = DATA / "heat-plan.json"
HEATPLAN_ID = "choice-heatplan"
HEATPLAN_LOCK = asyncio.Lock()


def heatplan_cfg(cfg: dict[str, Any] | None = None) -> dict[str, Any] | None:
    h = (cfg if cfg is not None else load_config()).get("heat_plan")
    if not isinstance(h, dict) or not h.get("device") or not isinstance(h.get("options"), dict) or not h["options"]:
        return None
    opts: dict[str, float | None] = {}
    for k, v in h["options"].items():
        try:
            opts[str(k)[:40]] = None if v is None else max(5.0, min(30.0, float(v)))
        except (TypeError, ValueError):
            opts[str(k)[:40]] = None

    try:
        lead = max(0.0, min(24.0, float(h.get("lead_hours", 6))))
    except (TypeError, ValueError):
        lead = 6.0

    def hm(v: Any, d: int) -> int:
        m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(v or ""))
        return (int(m.group(1)) % 24) * 60 + int(m.group(2)) % 60 if m else d
    return {"name": str(h.get("name") or "Heat plan")[:60], "device": str(h["device"]), "none": str(h.get("none") or "-")[:40],
            "options": opts, "from": hm(h.get("from"), 13 * 60), "until": hm(h.get("until"), 0), "lead": lead}


def heatplan_window(t: float, frm: int, until: int) -> tuple[float, float]:
    """(start, end) of the window that holds t, or else of the next one. Minutes of the day, local time."""
    lt = time.localtime(t)
    for day in (-1, 0, 1):
        start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + day, frm // 60, frm % 60, 0, 0, 0, -1))
        dur = ((until - frm) % 1440) or 1440
        end = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + day, frm // 60, frm % 60 + dur, 0, 0, 0, -1))
        if end > t:
            return start, end
    raise RuntimeError("no window")


def heatplan_state() -> dict[str, Any]:
    try:
        s = json.loads(HEATPLAN_FILE.read_text(encoding="utf-8"))
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def heatplan_save(s: dict[str, Any]) -> None:
    tmp = HEATPLAN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s), encoding="utf-8")
    tmp.replace(HEATPLAN_FILE)


def heatplan_step(h: dict[str, Any], s: dict[str, Any], now: float, current: float | None) -> tuple[dict[str, Any], float | None]:
    """One decision: (new state, setpoint to send or None). current = the setpoint of the thermostat now."""
    s = dict(s)
    pick = s.get("pick")
    if pick not in h["options"]:
        pick = None
    if pick and now >= float(s.get("ends") or 0):
        pick = None                                          # the window it was picked for is over
    want = h["options"].get(pick) if pick else None
    if want is not None and not (float(s.get("starts") or 0) <= now):
        want = None                                          # picked ahead: nothing until "from"
    send = None
    applied = s.get("applied")
    if want is not None:
        if applied is None:
            if current is None:
                return {**s, "pick": pick}, None             # setpoint unknown: try again next round
            s["base"] = current
        if applied != want:
            send, s["applied"] = want, want
    elif applied is not None:
        if current is not None and abs(current - float(applied)) < 0.05 and s.get("base") is not None:
            send = float(s["base"])                          # still ours: give the own setpoint back
        s["applied"] = s["base"] = None
    s["pick"] = pick
    if not pick:
        s.pop("starts", None)
        s.pop("ends", None)
        s.pop("by", None)
    return s, send


# The heat plan can read a calendar: a published ICS link (Outlook, Google, ...). An appointment with the name of an
# option in its title (or one of "calendar_words": {"Fire": ["stoken", "haard"]}) picks that option for that day.
# A pick made by hand that day wins. Only the option per day is kept: titles and the link are never logged.
HEATPLAN_CAL: dict[str, Any] = {"fetched": 0.0, "error": None, "windows": []}
HEATPLAN_CAL_EVERY = 1800
ICS_DAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def heatplan_cal_url_ok(url: str) -> bool:
    return bool(re.fullmatch(r"(https|webcal)://[A-Za-z0-9.-]+(:\d+)?/\S*", url))


def ics_events(text: str) -> list[dict[str, Any]]:
    """The VEVENTs of an ICS file: {"summary", "start": date, "end": date (last day), "rrule": {..}, "exdates": {date}}.
    Times with Z are turned into local time; other times are taken as they stand (the calendar's own zone)."""
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)

    def moment(value: str) -> dt.datetime | None:
        """The local date and time of a value with a time (None for a date only)."""
        m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z)?", value.strip())
        if not m:
            return None
        try:
            t = dt.datetime(*(int(m.group(i)) for i in range(1, 7)))
            return t.replace(tzinfo=dt.timezone.utc).astimezone().replace(tzinfo=None) if m.group(7) else t
        except ValueError:
            return None

    def when(params: str, value: str) -> tuple[dt.date, bool] | None:
        m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})(Z)?)?", value.strip())
        if not m:
            return None
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            if m.group(4) is None:
                return dt.date(y, mo, d), True
            if m.group(7):
                u = dt.datetime(y, mo, d, int(m.group(4)), int(m.group(5)), int(m.group(6)), tzinfo=dt.timezone.utc)
                return u.astimezone().date(), False
            return dt.date(y, mo, d), False
        except ValueError:
            return None

    out: list[dict[str, Any]] = []
    ev: dict[str, Any] | None = None
    for line in lines:
        if line == "BEGIN:VEVENT":
            ev = {"summary": "", "exdates": set(), "rrule": {}}
        elif line == "END:VEVENT":
            if ev and ev.get("start"):
                ev.setdefault("end", ev["start"])
                if ev["end"] < ev["start"]:
                    ev["end"] = ev["start"]
                out.append(ev)
            ev = None
        elif ev is not None and ":" in line:
            head, value = line.split(":", 1)
            name, _, params = head.partition(";")
            name = name.upper()
            if name == "SUMMARY":
                ev["summary"] = value.replace("\\,", ",").replace("\\;", ";").replace("\\n", " ").replace("\\\\", "\\")
            elif name == "DTSTART":
                w = when(params, value)
                if w:
                    ev["start"] = w[0]
                    ev["t0"] = moment(value)
            elif name == "DTEND":
                w = when(params, value)
                if w:        # an all-day end is the day after; a timed end at 00:00 also belongs to the day before
                    ev["end"] = w[0] - dt.timedelta(days=1) if (w[1] or re.search(r"T000000Z?$", value.strip())) else w[0]
                    ev["t1"] = moment(value)
            elif name == "EXDATE":
                for v in value.split(","):
                    w = when(params, v)
                    if w:
                        ev["exdates"].add(w[0])
            elif name == "RRULE":
                ev["rrule"] = {k.upper(): v for k, _, v in (x.partition("=") for x in value.split(";"))}
            elif name == "STATUS" and value.strip().upper() == "CANCELLED":
                ev["cancelled"] = True
    return out


def ics_on(ev: dict[str, Any], day: dt.date) -> bool:
    """Does this event fall on that day? Repeats: daily, weekly (with days), monthly and yearly on the same date,
    with interval, until and count."""
    if ev.get("cancelled") or day in ev["exdates"]:
        return False
    start, length = ev["start"], (ev["end"] - ev["start"]).days
    if start <= day <= ev["end"]:
        return True
    r = ev.get("rrule") or {}
    freq = r.get("FREQ", "").upper()
    if not freq or day < start:
        return False
    try:
        interval = max(1, int(r.get("INTERVAL") or 1))
        count = int(r["COUNT"]) if r.get("COUNT") else None
    except ValueError:
        return False
    until = None
    if r.get("UNTIL"):
        m = re.match(r"(\d{4})(\d{2})(\d{2})", r["UNTIL"])
        until = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None
    days = sorted({ICS_DAYS[x[-2:]] for x in r.get("BYDAY", "").upper().split(",") if x[-2:] in ICS_DAYS})
    n = 0
    cur = start
    week0 = start - dt.timedelta(days=start.weekday())
    while cur <= day and n < 5000:
        hit = False
        if freq == "DAILY":
            hit = (cur - start).days % interval == 0
        elif freq == "WEEKLY":
            wk = ((cur - dt.timedelta(days=cur.weekday())) - week0).days // 7
            hit = wk % interval == 0 and (cur.weekday() in days if days else cur.weekday() == start.weekday())
        elif freq == "MONTHLY":
            hit = cur.day == start.day and ((cur.year - start.year) * 12 + cur.month - start.month) % interval == 0
        elif freq == "YEARLY":
            hit = (cur.month, cur.day) == (start.month, start.day) and (cur.year - start.year) % interval == 0
        else:
            return False
        if hit:
            if until and cur > until:
                return False
            n += 1
            if count is not None and n > count:
                return False
            if cur <= day <= cur + dt.timedelta(days=length) and cur not in ev["exdates"]:
                return True
        cur += dt.timedelta(days=1)
    return False


def heatplan_words(opt: str, words: Any) -> list[str]:
    """The title words of an option: its list in calendar_words, or without one the name of the option."""
    got = (words or {}).get(opt) if isinstance(words, dict) else None
    got = [str(w).strip().lower() for w in got if str(w).strip()] if isinstance(got, list) else []
    return list(dict.fromkeys(got)) or [opt.lower()]


def heatplan_cal_windows(h: dict[str, Any], words: Any, text: str, today: dt.date, lead_hours: float) -> list[dict[str, Any]]:
    """When the calendar wants which option: [{"opt", "starts", "ends"}] (epoch seconds), oldest first, for yesterday
    up to the day after tomorrow. An appointment with a time: from lead_hours before its start until its end. An
    all-day appointment: the from and until of the plan on that day. Windows of one option that touch are joined."""
    look = [(_norm(w), opt) for opt in h["options"] for w in heatplan_words(opt, words)]
    lead = dt.timedelta(hours=max(0.0, min(24.0, lead_hours)))
    found: list[dict[str, Any]] = []
    for ev in ics_events(text):
        title = _norm(ev["summary"])
        opt = next((o for w, o in look if re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", title)), None)
        if not opt:
            continue
        first = {**ev, "end": ev["start"]}                       # an occurrence starts on a day, however long it lasts
        for n in range(-1, 3):
            day = today + dt.timedelta(days=n)
            if not ics_on(first, day):
                continue
            t0, t1 = ev.get("t0"), ev.get("t1")
            if t0 is None:                                       # all day
                lo = time.mktime((day.year, day.month, day.day, h["from"] // 60, h["from"] % 60, 0, 0, 0, -1))
                hi = lo + (((h["until"] - h["from"]) % 1440) or 1440) * 60 + (ev["end"] - ev["start"]).days * 86400
            else:
                a = dt.datetime.combine(day, t0.time())
                b = a + (t1 - t0 if t1 and t1 > t0 else dt.timedelta(hours=1))
                lo, hi = (a - lead).timestamp(), b.timestamp()
            found.append({"opt": opt, "starts": lo, "ends": hi})
    found.sort(key=lambda w: (w["starts"], w["ends"]))
    out: list[dict[str, Any]] = []
    for w in found:
        if out and out[-1]["opt"] == w["opt"] and w["starts"] <= out[-1]["ends"]:
            out[-1]["ends"] = max(out[-1]["ends"], w["ends"])
        else:
            out.append(dict(w))
    return out


def heatplan_cal_picks(h: dict[str, Any], words: Any, text: str, today: dt.date) -> dict[str, str]:
    """{"YYYY-MM-DD": option} for today and tomorrow from the ICS text."""
    look: list[tuple[str, str]] = []
    for opt in h["options"]:
        for w in heatplan_words(opt, words):
            look.append((_norm(w), opt))
    events = ics_events(text)
    picks: dict[str, str] = {}
    for day in (today, today + dt.timedelta(days=1)):
        for ev in events:
            title = _norm(ev["summary"])
            opt = next((o for w, o in look if re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", title)), None)
            if opt and ics_on(ev, day):
                picks[day.isoformat()] = opt
                break
    return picks


def heatplan_cal_source(raw: dict[str, Any]) -> dict[str, Any] | None:
    c = raw.get("calendar")
    if isinstance(c, dict) and c.get("kind") == "etesync" and c.get("session") and c.get("server"):
        return c
    if isinstance(c, dict) and c.get("kind") == "ics" and c.get("url"):
        return c
    if raw.get("calendar_url"):                                # 2026-11-29e
        return {"kind": "ics", "url": raw["calendar_url"]}
    return None


def etesync_login(server: str, user: str, password: str) -> str:
    """Log in once; what is kept is the session EteSync hands out, not the password."""
    import etebase
    client = etebase.Client("stoeckie-bridge", server)
    return etebase.Account.login(client, user, password).save(None)


def etesync_ics(server: str, session: str, name: str = "") -> str:
    """Every appointment of the EteSync calendars (or of the one with this name) as one ICS text."""
    import etebase
    account = etebase.Account.restore(etebase.Client("stoeckie-bridge", server), session, None)
    cols = account.get_collection_manager()
    out: list[str] = []
    stoken, n = None, 0
    while n < 50:
        n += 1
        page = cols.list("etebase.vevent", etebase.FetchOptions().stoken(stoken))
        for col in page.data:
            meta = col.meta if isinstance(col.meta, dict) else {}
            if col.deleted or (name and _norm(meta.get("name")) != _norm(name)):
                continue
            items = cols.get_item_manager(col)
            it_stoken, m = None, 0
            while m < 200:
                m += 1
                ipage = items.list(etebase.FetchOptions().stoken(it_stoken).limit(200))
                for item in ipage.data:
                    if not item.deleted:
                        out.append(bytes(item.content).decode("utf-8", "replace"))
                it_stoken = ipage.stoken
                if ipage.done:
                    break
        stoken = page.stoken
        if page.done:
            break
    return "BEGIN:VCALENDAR\n" + "\n".join(out) + "\nEND:VCALENDAR\n"


async def heatplan_cal_refresh(h: dict[str, Any]) -> None:
    raw = load_config().get("heat_plan") or {}
    src = heatplan_cal_source(raw)
    if not src:
        HEATPLAN_CAL.update(windows=[], error=None)
        return
    if time.time() - HEATPLAN_CAL["fetched"] < HEATPLAN_CAL_EVERY:
        return
    HEATPLAN_CAL["fetched"] = time.time()
    try:
        if src["kind"] == "etesync":
            text = await asyncio.wait_for(asyncio.to_thread(etesync_ics, src["server"], src["session"], src.get("name") or ""), 120)
        else:
            auth = aiohttp.BasicAuth(src["username"], src.get("password") or "") if src.get("username") else None
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                async with session.get(src["url"], allow_redirects=False, auth=auth) as r:
                    if r.status != 200:
                        raise RuntimeError(f"HTTP {r.status}")
                    text = (await r.content.read(8 * 1024 * 1024)).decode("utf-8", "replace")
        if "BEGIN:VCALENDAR" not in text:
            raise RuntimeError("not a calendar")
        HEATPLAN_CAL.update(windows=heatplan_cal_windows(h, raw.get("calendar_words"), text, dt.date.today(), h["lead"]),
                            error=None)
        log.info("[heatplan] calendar read: %d time(s) with a pick", len(HEATPLAN_CAL["windows"]))
    except asyncio.CancelledError:
        raise
    except BaseException as ex:  # noqa: BLE001
        HEATPLAN_CAL["error"] = (type(ex).__name__ if not isinstance(ex, RuntimeError) else str(ex))[:60]   # never the link
        log.warning("[heatplan] calendar: %s", HEATPLAN_CAL["error"])


def history_card(status: str = "") -> str:
    c = claude_cfg()
    return ('<div class="card part" id="history"><h3>Local history (optional)</h3>' + status +
            '<p>Every event SmartThings has of your devices (temperature, locks, lights, buttons, motion, ...), kept in '
            'history.db next to config.json. SmartThings itself keeps 7 days. Needs the SmartThings login of the Claude '
            'part. Over the size limit the oldest events go first. What was said to an Echo is kept 7 days. The requests '
            'of the private Alexa skill (if there is one) are kept without limit.</p>'
            '<form method="post"><input type="hidden" name="section" value="history">'
            f'<label><input type="checkbox" name="enabled" value="1" style="width:auto"{" checked" if c.get("history") else ""}> '
            'Keep the history</label>'
            f'<label>Size limit in GB</label><input name="max_gb" type="number" min="1" max="500" value="{history_max_bytes() // 1024 ** 3 or 1}">'
            '<button type="submit">Save history</button></form>'
            '<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>\n')


def newdevices_card(status: str = "") -> str:
    on = claude_cfg().get("notify_new_devices")
    return ('<div class="card part" id="newdevices"><h3>New device notification (optional)</h3>' + status +
            '<p>Checks SmartThings every 10 minutes. A device that was added gives a notification in the Alexa app '
            '(needs the Amazon Echo part) and a line in the bridge log. Needs the SmartThings login of the Claude part.</p>'
            '<form method="post"><input type="hidden" name="section" value="newdevices">'
            f'<label><input type="checkbox" name="enabled" value="1" style="width:auto"{" checked" if on else ""}> '
            'Tell me about new devices</label>'
            '<button type="submit">Save notification</button></form>'
            '<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>\n')


def heatplan_card(status: str = "") -> str:
    raw = load_config().get("heat_plan")
    hp = heatplan_cfg()
    if not isinstance(raw, dict) or not hp:
        return ""
    src = heatplan_cal_source(raw)
    kind = src["kind"] if src else ""
    cw = raw.get("calendar_words")
    try:
        import etebase  # noqa: F401
        ete = ""
    except Exception:  # noqa: BLE001
        ete = " (not installed in this bridge)"
    if not src:
        state = "No calendar yet."
    elif kind == "etesync":
        state = "Reads EteSync" + (f', calendar "{html.escape(src["name"])}".' if src.get("name") else ", all calendars.")
    else:
        state = "Reads a calendar link" + (" with login." if src.get("username") else ".")
    if src and HEATPLAN_CAL.get("error"):
        state += " Last read failed: " + html.escape(str(HEATPLAN_CAL["error"])) + "."

    def step(title: str, body: str, active: bool = False, is_open: bool = False) -> str:
        return (f'<div class="step{" active" if active else ""}"><details{" open" if is_open else ""}>'
                f'<summary style="font-weight:600">{title}{" (in use)" if active else ""}</summary>{body}</details></div>')
    fields = "".join(
        f'<label>{html.escape(opt)}</label><input name="w_{i}" value="'
        + html.escape(", ".join(heatplan_words(opt, cw))) + '" required>' for i, opt in enumerate(hp["options"]))
    words = step("Calendar: words in the title", '<form method="post"><input type="hidden" name="section" value="heatplan_words">'
                 + fields + '<p class="hint">Commas between the words. Whole words, capitals do not matter.</p>'
                 '<button type="submit">Save words</button></form>')
    link = step("Calendar: link", '<p class="hint">Outlook: Settings, Calendar, Shared calendars, Publish a calendar, ICS '
                'link.<br>Google: settings of the calendar, Secret address in iCal format.<br>Nextcloud: share link of the '
                'calendar with ?export behind it. For a private calendar: its address with ?export, user name and app '
                'password.</p>'
                '<form method="post"><input type="hidden" name="section" value="heatplan_calendar">'
                '<input type="hidden" name="kind" value="ics">'
                '<label>Link' + (" (empty keeps the saved one)" if kind == "ics" else "") + '</label>'
                '<input name="url" type="password" autocomplete="off" placeholder="https://.../calendar.ics">'
                '<label>User name (optional)</label><input name="username" type="text" autocomplete="username" autocapitalize="none">'
                '<label>Password (optional)</label><input name="password" type="password" autocomplete="current-password">'
                '<button type="submit">Save link</button></form>', active=kind == "ics")
    etes = step("Calendar: EteSync" + ete, '<p class="hint">Only the session is kept, not the password.</p>'
                '<form method="post"><input type="hidden" name="section" value="heatplan_calendar">'
                '<input type="hidden" name="kind" value="etesync">'
                '<label for="ete_user">User name</label>'
                '<input id="ete_user" name="username" type="text" inputmode="email" autocomplete="username" autocapitalize="none" '
                'autocorrect="off" spellcheck="false" required>'
                '<label for="ete_pw">Password</label>'
                '<input id="ete_pw" name="password" type="password" autocomplete="current-password" required>'
                '<label for="ete_server">Server (empty for etebase.com)</label>'
                '<input id="ete_server" name="server" type="text" inputmode="url" autocapitalize="none" autocomplete="off" '
                'placeholder="https://etesync.example.org">'
                '<label for="ete_cal">Calendar name (empty for all)</label><input id="ete_cal" name="name" autocomplete="off">'
                '<button type="submit">Log in</button></form>', active=kind == "etesync")
    def hm(m: int) -> str:
        return f"{m // 60:02d}:{m % 60:02d}"
    plan = step("Thermostat and times", '<form method="post"><input type="hidden" name="section" value="heatplan_plan">'
                f'<label>Thermostat (name in SmartThings)</label><input name="device" value="{html.escape(hp["device"])}" required>'
                f'<label>From</label><input name="from" type="time" value="{hm(hp["from"])}" required>'
                f'<label>Until (then the thermostat gets its own temperature back)</label>'
                f'<input name="until" type="time" value="{hm(hp["until"])}" required>'
                + "".join(f'<label>Temperature for {html.escape(opt)} (empty = leave the thermostat alone)</label>'
                          f'<input name="sp_{i}" type="number" step="0.5" min="5" max="30" value="{"" if v is None else f"{v:g}"}">'
                          for i, (opt, v) in enumerate(hp["options"].items()))
                + '<label>Calendar appointment with a time: start this many hours before it</label>'
                f'<input name="lead_hours" type="number" step="0.5" min="0" max="24" value="{hp["lead"]:g}" required>'
                '<p class="hint">Picked by hand or an all-day appointment: the two times above. An appointment with a '
                'time: from these hours before its start until its end.</p>'
                '<button type="submit">Save plan</button></form>')
    remove = ('<form method="post"><input type="hidden" name="section" value="heatplan_calendar">'
              '<input type="hidden" name="clear" value="1"><button type="submit">Remove the calendar</button></form>') if src else ""
    return ('<div class="card part" id="heatplan" style="overflow-wrap:anywhere"><h3>' + html.escape(hp["name"]) + ' (heat plan)</h3>'
            + status + '<p>A pick list in the SmartThings app. An option with a temperature sets the thermostat to it '
            'between the two times.</p>' + plan +
            f'<p>A calendar can pick for you: an appointment with one of the words below in its title picks that option '
            f'for that day. A pick made by hand that day wins. {state}</p>' + words + link + etes + remove +
            '<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>\n')


def heatplan_cal_next(windows: list[dict[str, Any]], options: dict[str, Any], now: float) -> dict[str, Any] | None:
    """The calendar window that counts now: running, or starting before the end of today (local time).
    A window of a later day is left for that day, so the choice in the app shows "today" and goes back to the
    first option at midnight when today has no appointment (DS 16-12)."""
    midnight = dt.datetime.combine(dt.datetime.fromtimestamp(now).date() + dt.timedelta(days=1), dt.time()).timestamp()
    return next((w for w in windows if w["ends"] > now and w["starts"] < midnight and w["opt"] in options), None)


async def heatplan_run(pick: str | None = None) -> None:
    """Apply the plan now; pick = a new choice from the app (the first option or an unknown one clears it)."""
    h = heatplan_cfg()
    if not h:
        return
    async with HEATPLAN_LOCK:
        s = heatplan_state()
        now = time.time()
        start, end = heatplan_window(now, h["from"], h["until"])
        if pick is not None:
            s["hand"] = end                                   # a pick by hand (also the first option) holds this window
            s.pop("by", None)
            if pick in h["options"]:
                s["pick"] = pick
                s["starts"], s["ends"] = start, end
                log.info("[heatplan] %s picked", pick)
            else:
                s["pick"] = None
        elif now >= float(s.get("hand") or 0):
            await heatplan_cal_refresh(h)
            cal = heatplan_cal_next(HEATPLAN_CAL["windows"], h["options"], now)
            if cal and (s.get("pick"), s.get("starts"), s.get("ends")) != (cal["opt"], cal["starts"], cal["ends"]):
                s.update(pick=cal["opt"], starts=cal["starts"], ends=cal["ends"], by="calendar")
                log.info("[heatplan] %s picked by the calendar, from %s until %s", cal["opt"],
                         time.strftime("%d-%m %H:%M", time.localtime(cal["starts"])),
                         time.strftime("%d-%m %H:%M", time.localtime(cal["ends"])))
            elif not cal and s.get("by") == "calendar" and HEATPLAN_CAL["error"] is None \
                    and heatplan_cal_source(load_config().get("heat_plan") or {}):
                s["pick"] = None                              # the appointment is gone
                s.pop("by", None)
        current = None
        dev_id = None
        if STCloud.configured() and (s.get("pick") or s.get("applied") is not None):
            c = await ST_CLOUD.load()
            dev_id = st_find_device(c, h["device"])["deviceId"]
            j = await ST_CLOUD.call("GET", f"/devices/{dev_id}/components/main/capabilities/thermostatHeatingSetpoint/status")
            v = ((j or {}).get("heatingSetpoint") or {}).get("value")
            current = float(v) if isinstance(v, (int, float)) else None
        new, send = heatplan_step(h, s, now, current)
        if send is not None and dev_id:
            await ST_CLOUD.call("POST", f"/devices/{dev_id}/commands", {"commands": [{
                "component": "main", "capability": "thermostatHeatingSetpoint", "command": "setHeatingSetpoint",
                "arguments": [send]}]})
            log.info("[heatplan] %s: setpoint %s (%s)", h["device"], send, new.get("pick") or "own setpoint back")
        if new != heatplan_state():
            heatplan_save(new)
        heatplan_publish(h, new)


def heatplan_publish(h: dict[str, Any], s: dict[str, Any]) -> None:
    async def command(cmd: str, value: Any = None) -> None:
        if cmd == "mode":
            await heatplan_run(str(value))
        else:
            await heatplan_run()
    REG.upsert(HEATPLAN_ID, "choice", h["name"], {"mode": s.get("pick") or h["none"], "modes": [h["none"], *h["options"]],
                                                    "applied": s.get("applied")}, True, command)


BACKGROUND: list[asyncio.Task] = []


def background_done(task: asyncio.Task) -> None:
    """A loop that should run forever has stopped: say so in the log instead of dying silently."""
    if task.cancelled():
        log.warning("[bridge] background task %s was cancelled", task.get_name())
    else:
        ex = task.exception()
        log.error("[bridge] background task %s stopped: %s", task.get_name(), (type(ex).__name__ + ": " + str(ex)[:200]) if ex else "returned")


async def heatplan_loop() -> None:
    await asyncio.sleep(20)
    while True:
        try:
            await asyncio.wait_for(heatplan_run(), 300)
        except asyncio.CancelledError:
            raise
        except BaseException as ex:  # noqa: BLE001  (a panic inside the EteSync library is not an Exception)
            log.warning("[heatplan] %s: %s", type(ex).__name__, str(ex)[:200])
            h = heatplan_cfg()
            if h:
                heatplan_publish(h, heatplan_state())
        await asyncio.sleep(60)


# ---------------------------------------------------------------- weather boost (config "weather_boost")
# A slow floor cannot catch up after a cold night, so on a night with frost in the forecast the thermostat gets a few
# tenths more, from the afternoon until the next morning; afterwards its own setpoint comes back. A setpoint changed
# by hand in the meantime is left alone until the end of that window.
#   "weather_boost": {"device": "Floor Heating Kitchen", "from": "15:00", "until": "10:00",
#                     "steps": [{"below": 0, "add": 0.3}, {"below": -3, "add": 0.5}]}
# The forecast is Open-Meteo for the location of the rain radar (hourly temperature, CC BY 4.0).
WB_FILE = DATA / "weather-boost.json"
WB_FORECAST: dict[str, Any] = {"fetched": 0.0, "hours": [], "error": None, "tmin": None}
WB_LOCK = asyncio.Lock()


def wb_cfg(cfg: dict[str, Any] | None = None) -> dict[str, Any] | None:
    w = (cfg if cfg is not None else load_config()).get("weather_boost")
    if not isinstance(w, dict) or not w.get("device"):
        return None
    steps = []
    for x in w.get("steps") or []:
        try:
            steps.append((float(x["below"]), max(0.0, min(3.0, float(x["add"])))))
        except (KeyError, TypeError, ValueError):
            continue
    if not steps:
        return None

    def hm(v: Any, d: int) -> int:
        m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(v or ""))
        return (int(m.group(1)) % 24) * 60 + int(m.group(2)) % 60 if m else d
    return {"device": str(w["device"]), "from": hm(w.get("from"), 15 * 60), "until": hm(w.get("until"), 10 * 60),
            "steps": sorted(steps)}


def wb_state() -> dict[str, Any]:
    try:
        s = json.loads(WB_FILE.read_text(encoding="utf-8"))
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def wb_save(s: dict[str, Any]) -> None:
    tmp = WB_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s), encoding="utf-8")
    tmp.replace(WB_FILE)


def wb_add(steps: list[tuple[float, float]], tmin: float | None) -> float:
    """The extra degrees for the coldest forecast temperature: the largest add of the steps it is below."""
    if tmin is None:
        return 0.0
    return max([a for b, a in steps if tmin < b] or [0.0])


def wb_tmin(hours: list[tuple[float, float]], start: float, end: float) -> float | None:
    """Coldest forecast temperature for the hours that touch [start, end) (epoch seconds)."""
    v = [t for at, t in hours if at + 3600 > start and at < end]
    return min(v) if v else None


def wb_step(w: dict[str, Any], s: dict[str, Any], now: float, start: float, end: float, add: float,
            current: float | None) -> tuple[dict[str, Any], float | None]:
    """One decision: (new state, setpoint to send or None)."""
    s = dict(s)
    if now >= float(s.get("hand") or 0) and s.get("hand"):
        s.pop("hand", None)
    applied = s.get("applied")
    inside = start <= now < end and not s.get("hand")
    if applied is not None and current is not None and abs(current - float(applied)) >= 0.05:
        s.update(applied=None, base=None, add=0.0, hand=end)          # changed by hand: leave it until the window ends
        return s, None
    if inside and add > 0:
        if applied is None:
            if current is None:
                return s, None
            s["base"] = current
        want = round(float(s["base"]) + add, 1)
        if applied is None or abs(float(applied) - want) >= 0.05:
            s.update(applied=want, add=add)
            return s, want
        return s, None
    if applied is not None:
        base = s.get("base")
        s.update(applied=None, base=None, add=0.0)
        return s, (float(base) if base is not None else None)
    return s, None


async def wb_forecast() -> None:
    """Hourly temperature for the coming 36 hours, fetched once an hour."""
    if time.time() - WB_FORECAST["fetched"] < 3600:
        return
    WB_FORECAST["fetched"] = time.time()
    b = load_config().get("buienradar") or {}
    try:
        lat, lon = float(b["lat"]), float(b["lon"])
    except (KeyError, TypeError, ValueError):
        WB_FORECAST.update(error="no location: set up the rain radar location first", hours=[])
        return
    params = {"latitude": f"{lat:.4f}", "longitude": f"{lon:.4f}", "timezone": "UTC", "hourly": "temperature_2m",
              "forecast_hours": "36", "past_hours": "12"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.get(OPENMETEO_URL, params=params, headers={"User-Agent": f"stoeckie-bridge/{VERSION}"}) as r:
                if r.status != 200:
                    raise RuntimeError(f"Open-Meteo HTTP {r.status}")
                h = (await r.json(content_type=None)).get("hourly") or {}
        hours = [(dt.datetime.fromisoformat(t).replace(tzinfo=dt.timezone.utc).timestamp(), float(v))
                 for t, v in zip(h.get("time") or [], h.get("temperature_2m") or []) if v is not None]
        WB_FORECAST.update(hours=hours, error=None)
    except Exception as ex:  # noqa: BLE001
        WB_FORECAST["error"] = str(ex)[:80]
        log.warning("[weatherboost] forecast: %s", WB_FORECAST["error"])


async def wb_run() -> None:
    w = wb_cfg()
    if not w:
        return
    async with WB_LOCK:
        now = time.time()
        start, end = heatplan_window(now, w["from"], w["until"])
        await wb_forecast()
        tmin = wb_tmin(WB_FORECAST["hours"], start, end)
        WB_FORECAST["tmin"] = None if tmin is None else round(tmin, 1)
        add = wb_add(w["steps"], tmin)
        s = wb_state()
        current, dev_id = None, None
        if STCloud.configured() and ((start <= now < end and add > 0) or s.get("applied") is not None):
            c = await ST_CLOUD.load()
            dev_id = st_find_device(c, w["device"])["deviceId"]
            j = await ST_CLOUD.call("GET", f"/devices/{dev_id}/components/main/capabilities/thermostatHeatingSetpoint/status")
            v = ((j or {}).get("heatingSetpoint") or {}).get("value")
            current = float(v) if isinstance(v, (int, float)) else None
        new, send = wb_step(w, s, now, start, end, add, current)
        if new.get("hand") and not s.get("hand"):
            log.info("[weatherboost] %s changed by hand, left alone until %s", w["device"],
                     time.strftime("%d-%m %H:%M", time.localtime(new["hand"])))
        if send is not None and dev_id:
            await ST_CLOUD.call("POST", f"/devices/{dev_id}/commands", {"commands": [{
                "component": "main", "capability": "thermostatHeatingSetpoint", "command": "setHeatingSetpoint",
                "arguments": [send]}]})
            log.info("[weatherboost] %s: setpoint %s (coldest forecast %s C)", w["device"], send, WB_FORECAST["tmin"])
        if new != s:
            wb_save(new)


async def wb_loop() -> None:
    await asyncio.sleep(40)
    while True:
        try:
            await asyncio.wait_for(wb_run(), 300)
        except asyncio.CancelledError:
            raise
        except BaseException as ex:  # noqa: BLE001
            log.warning("[weatherboost] %s: %s", type(ex).__name__, str(ex)[:200])
        await asyncio.sleep(600)


def wb_card(status: str = "") -> str:
    raw = load_config().get("weather_boost")
    w = wb_cfg() or {"device": "Floor Heating Kitchen", "from": 15 * 60, "until": 10 * 60, "steps": [(0.0, 0.3), (-3.0, 0.5)]}
    steps = list(w["steps"]) + [(None, None)] * (3 - len(w["steps"]))

    def hm(m: int) -> str:
        return f"{m // 60:02d}:{m % 60:02d}"
    rows = "".join(
        f'<label>Step {i + 1}: coldest forecast below (C) / add (degrees)</label>'
        f'<input name="below_{i}" type="number" step="0.5" value="{"" if b is None else f"{b:g}"}" style="width:48%"> '
        f'<input name="add_{i}" type="number" step="0.1" min="0" max="3" value="{"" if a is None else f"{a:g}"}" style="width:48%">'
        for i, (b, a) in enumerate(steps[:3]))
    off = ('<form method="post"><input type="hidden" name="section" value="weatherboost"><input type="hidden" name="off" value="1">'
           '<button type="submit">Turn off</button></form>') if isinstance(raw, dict) else ""
    return ('<div class="card part" id="weatherboost"><h3>Weather boost (optional)</h3>' + status +
            '<p>A slow floor cannot catch up after a cold night. When the forecast for the window below has frost, '
            'the thermostat gets a few tenths more; afterwards its own setpoint comes back. Changed by hand: left alone '
            'until the window ends. Forecast: Open-Meteo for the location of the rain radar.</p>'
            '<form method="post"><input type="hidden" name="section" value="weatherboost">'
            f'<label>Thermostat (name in SmartThings)</label><input name="device" value="{html.escape(w["device"])}" required>'
            f'<label>From</label><input name="from" type="time" value="{hm(w["from"])}" required>'
            f'<label>Until (next morning)</label><input name="until" type="time" value="{hm(w["until"])}" required>'
            + rows + '<button type="submit">Save weather boost</button></form>' + off +
            '<p class="top"><a href="#top">&#x2039; Back to the overview</a></p></div>\n')


# ---------------------------------------------------------------- local history (claude.history)
# Every event SmartThings has of the home, kept in a SQLite file next to config.json: SmartThings itself keeps 7 days.
# Raw events, nothing is averaged away; when the file passes its size limit the oldest events go first.
# Also in the file: the requests of the private Alexa skill (table alexa_requests, kept without limit, never removed
# by the size limit) and what was said to an Echo (alexaVoice events, kept 7 days).
HISTORY_FILE = DATA / "history.db"
HISTORY_EVERY = 300
HISTORY_OVERLAP_MS = 15 * 60 * 1000      # events can show up late in the SmartThings history
HISTORY_SKIP_CAPS: tuple[str, ...] = ()  # capabilities never stored (none at the moment)
HISTORY_SHORT_CAPS = {"alexaVoice": 7 * 86400}   # what was said to an Echo: kept 7 days, then removed
HISTORY_HIDE = ("code", "password", "pin", "token", "secret")


def history_max_bytes(cfg: dict[str, Any] | None = None) -> int:
    try:
        gb = float(claude_cfg(cfg).get("history_max_gb") or 10)
    except (TypeError, ValueError):
        gb = 10.0
    return int(max(0.05, min(500.0, gb)) * 1024 ** 3)


def hot_water_events(points: list[tuple[int, float]], light: list[tuple[int, str]] | None = None,
                     voice: list[int] | None = None) -> list[dict[str, Any]]:
    """Draws of hot water from a probe on the pipe out of the boiler: (epoch ms, degrees) oldest first.
    A draw starts with a fast rise (>= 1 degree within 2 minutes: only flowing water heats the pipe that fast) and
    ends when the pipe starts to cool. While the temperature stays flat the probe may report nothing, so the end lies
    between the last flat report and the first falling one (end_lo, end_hi). Each draw has its own rise and cooling,
    so three short taps in a row stay three taps. A shower reaches the boiler plateau (>= 48) and flows >= 4 min.
    light: (ms, "on"/"off") of the bathroom light, voice: ms of voice commands on the bathroom Echo (context only)."""
    pts = sorted((int(t), float(v)) for t, v in points if v is not None)
    out: list[dict[str, Any]] = []
    i = 1
    while i < len(pts):
        (t0, v0), (t1, v1) = pts[i - 1], pts[i]
        if v1 - v0 >= 1.0 and t1 - t0 <= 120000:
            j, peak = i, v1
            while j + 1 < len(pts) and pts[j + 1][1] >= pts[j][1] - 0.15:
                j += 1
                peak = max(peak, pts[j][1])
            end_lo = pts[j][0]
            end_hi = pts[j + 1][0] if j + 1 < len(pts) else None
            lo = (end_lo - t0) / 60000
            hi = (end_hi - t0) / 60000 if end_hi else None
            # best estimate of the end (9-12-2026): the pipe cools at a steady rate in the first minutes after the
            # water stops, so the cooling line through the first two falling reports, followed back to the last flat
            # value, gives the moment the cooling began (to about half a minute), clamped to [end_lo, end_hi]
            est = None
            if end_hi and j + 2 < len(pts) and pts[j + 2][1] < pts[j + 1][1] and pts[j + 2][0] > pts[j + 1][0]:
                rate = (pts[j + 1][1] - pts[j + 2][1]) / (pts[j + 2][0] - pts[j + 1][0])
                back = (pts[j][1] - pts[j + 1][1]) / rate if rate > 0 else 0
                est = (min(end_hi, max(end_lo, end_hi - back)) - t0) / 60000
            kind = "shower" if peak >= 48 and (hi if hi is not None else lo) >= 4 else "tap"
            out.append({"start_ms": t0, "end_lo_ms": end_lo, "end_hi_ms": end_hi,
                        "minutes": [round(lo, 1), round(hi, 1) if hi is not None else None],
                        "minutes_est": round(est, 1) if est is not None else None, "peak": round(peak, 1),
                        "from": round(v0, 1), "kind": kind, "ongoing": end_hi is None})
            i = j + 1
        else:
            i += 1
    on_spans: list[tuple[int, int]] = []
    on = None
    for t, st_ in sorted(light or []):
        if st_ == "on" and on is None:
            on = t
        elif st_ == "off" and on is not None:
            on_spans.append((on, t))
            on = None
    if on is not None:
        on_spans.append((on, 2 ** 62))
    for e in out:
        a, b = e["start_ms"] - 300000, (e["end_hi_ms"] or e["end_lo_ms"]) + 300000
        e["bathroom_light"] = any(x <= b and y >= a for x, y in on_spans)
        e["bathroom_voice"] = any(a <= v <= b for v in voice or [])
    return out


class History:
    """One connection, used from a worker thread, one call at a time."""

    def __init__(self, path: Path) -> None:
        import sqlite3
        import threading
        self.path = path
        self.lock = threading.Lock()
        new = not path.exists()
        self.db = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        if new:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS devices(n INTEGER PRIMARY KEY, device_id TEXT UNIQUE NOT NULL, label TEXT,
                                               room TEXT, type TEXT, first_ms INTEGER, last_ms INTEGER);
            CREATE TABLE IF NOT EXISTS attrs(n INTEGER PRIMARY KEY, component TEXT NOT NULL, capability TEXT NOT NULL,
                                             attribute TEXT NOT NULL, unit TEXT, UNIQUE(component, capability, attribute));
            CREATE TABLE IF NOT EXISTS events(d INTEGER NOT NULL, a INTEGER NOT NULL, t INTEGER NOT NULL, num REAL,
                                              txt TEXT NOT NULL DEFAULT '', PRIMARY KEY(d, a, t, txt)) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS events_t ON events(t);
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS alexa_requests(n INTEGER PRIMARY KEY, t INTEGER NOT NULL, locale TEXT, type TEXT,
                                                      intent TEXT, item_value TEXT, item_er TEXT, item_er_value TEXT,
                                                      list_value TEXT, list_er TEXT, list_er_value TEXT, said TEXT,
                                                      end_session INTEGER, new_session INTEGER, pending TEXT, user TEXT,
                                                      reason TEXT, error TEXT, raw TEXT NOT NULL UNIQUE);
            CREATE INDEX IF NOT EXISTS alexa_requests_t ON alexa_requests(t);
        """)
        self.db.commit()

    def meta(self, k: str, v: str | None = None) -> str | None:
        with self.lock:
            if v is not None:
                self.db.execute("INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
                self.db.commit()
                return v
            r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
            return r[0] if r else None

    @staticmethod
    def row(e: dict) -> tuple[str, str, str, str, int, float | None, str, str | None] | None:
        """(device, component, capability, attribute, ms, number, text, unit) of a history event, None = do not keep."""
        cap, attr = str(e.get("capability") or ""), str(e.get("attribute") or "")
        ms = e.get("epoch")
        if not e.get("deviceId") or not attr or not isinstance(ms, (int, float)) or any(c in cap for c in HISTORY_SKIP_CAPS):
            return None
        v = e.get("value")
        num, txt = None, ""
        if any(h in attr.lower() for h in HISTORY_HIDE):
            txt = "(hidden)"
        elif isinstance(v, bool):
            txt = "true" if v else "false"
        elif isinstance(v, (int, float)):
            num = float(v)
        elif isinstance(v, str):
            txt = v[:500]
        elif v is not None:
            txt = json.dumps(v, ensure_ascii=False, separators=(",", ":"))[:500]
        return (e["deviceId"], str(e.get("component") or "main"), cap, attr, int(ms), num, txt, e.get("unit") or None)

    def add(self, events: list[dict], devices: dict[str, dict] | None = None) -> int:
        """Store events (duplicates are ignored); devices = deviceId -> {label, room, type} for the names."""
        rows = [r for r in (self.row(e) for e in events) if r]
        if not rows:
            return 0
        with self.lock:
            c = self.db.cursor()
            dn: dict[str, int] = {}
            an: dict[tuple[str, str, str], int] = {}
            for dev, comp, cap, attr, ms, _num, _txt, unit in rows:
                if dev not in dn:
                    info = (devices or {}).get(dev) or {}
                    c.execute("INSERT INTO devices(device_id, label, room, type, first_ms, last_ms) VALUES(?,?,?,?,?,?) "
                              "ON CONFLICT(device_id) DO UPDATE SET label=COALESCE(excluded.label, label), "
                              "room=COALESCE(excluded.room, room), type=COALESCE(excluded.type, type)",
                              (dev, info.get("label"), info.get("room"), info.get("type"), ms, ms))
                    dn[dev] = c.execute("SELECT n FROM devices WHERE device_id=?", (dev,)).fetchone()[0]
                k = (comp, cap, attr)
                if k not in an:
                    c.execute("INSERT OR IGNORE INTO attrs(component, capability, attribute, unit) VALUES(?,?,?,?)", (*k, unit))
                    an[k] = c.execute("SELECT n FROM attrs WHERE component=? AND capability=? AND attribute=?", k).fetchone()[0]
            before = self.db.total_changes
            c.executemany("INSERT OR IGNORE INTO events(d, a, t, num, txt) VALUES(?,?,?,?,?)",
                          [(dn[r[0]], an[(r[1], r[2], r[3])], r[4], r[5], r[6]) for r in rows])
            added = self.db.total_changes - before
            for dev, n in dn.items():
                ts = [r[4] for r in rows if r[0] == dev]
                c.execute("UPDATE devices SET first_ms=MIN(first_ms, ?), last_ms=MAX(last_ms, ?) WHERE n=?", (min(ts), max(ts), n))
            self.db.commit()
            return added

    def newest(self) -> int:
        with self.lock:
            r = self.db.execute("SELECT MAX(t) FROM events").fetchone()
            return int(r[0] or 0)

    def size(self) -> int:
        return sum(q.stat().st_size for q in (self.path, Path(str(self.path) + "-wal")) if q.exists())

    def prune(self, max_bytes: int) -> int:
        """Over the limit: the oldest tenth of the events goes, until the file fits again (at most 5 rounds a call)."""
        gone = 0
        for _ in range(5):
            with self.lock:
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                if self.size() <= max_bytes:
                    break
                n = self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                if not n:
                    break
                cut = self.db.execute("SELECT t FROM events ORDER BY t LIMIT 1 OFFSET ?", (max(1, n // 10),)).fetchone()
                if not cut:
                    break
                gone += self.db.execute("DELETE FROM events WHERE t < ?", (cut[0],)).rowcount
                self.db.commit()
                self.db.execute("PRAGMA incremental_vacuum")
                self.db.commit()
        return gone

    def expire_short(self, now_ms: int | None = None) -> int:
        """Remove the events of the short-lived capabilities (HISTORY_SHORT_CAPS) that are older than their days."""
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        gone = 0
        with self.lock:
            for cap, secs in HISTORY_SHORT_CAPS.items():
                gone += self.db.execute("DELETE FROM events WHERE t < ? AND a IN (SELECT n FROM attrs WHERE capability LIKE ?)",
                                        (now_ms - secs * 1000, f"%{cap}%")).rowcount
            self.db.commit()
        return gone

    @staticmethod
    def alexa_row(line: str) -> tuple | None:
        """One line of a requests-YYYY-MM-DD.jsonl file of the Alexa skill as a row of alexa_requests, None = skip."""
        raw = line.strip()
        if not raw:
            return None
        try:
            j = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(j, dict):
            return None
        try:
            when = dt.datetime.fromisoformat(str(j.get("time") or "").replace("Z", "+00:00"))
        except ValueError:
            return None
        ms = int((when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)).timestamp() * 1000)
        slots = j.get("slots") if isinstance(j.get("slots"), dict) else {}

        def txt(v: Any) -> str | None:
            if v is None or v == "":
                return None
            return (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))[:2000]

        def slot(name: str) -> tuple[str | None, str | None, str | None]:
            x = slots.get(name) if isinstance(slots.get(name), dict) else {}
            return txt(x.get("value")), txt(x.get("er")), txt(x.get("er_value"))

        def flag(v: Any) -> int | None:
            return None if v is None else int(bool(v))
        return (ms, txt(j.get("locale")), txt(j.get("type")), txt(j.get("intent")), *slot("Item"), *slot("List"),
                txt(j.get("said")), flag(j.get("end")), flag(j.get("new_session")), txt(j.get("pending")),
                txt(j.get("user")), txt(j.get("reason")), txt(j.get("error")), raw)

    def add_alexa(self, lines: list[str]) -> int:
        """Store the request lines of the Alexa skill; a line that is already stored is ignored."""
        rows = [r for r in (self.alexa_row(x) for x in lines) if r]
        if not rows:
            return 0
        with self.lock:
            before = self.db.total_changes
            self.db.executemany(
                "INSERT OR IGNORE INTO alexa_requests(t, locale, type, intent, item_value, item_er, item_er_value, "
                "list_value, list_er, list_er_value, said, end_session, new_session, pending, user, reason, error, raw) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            added = self.db.total_changes - before
            self.db.commit()
            return added

    def alexa_count(self) -> int:
        with self.lock:
            return int(self.db.execute("SELECT COUNT(*) FROM alexa_requests").fetchone()[0])

    def alexa_list(self, since_ms: int | None = None, text: str = "", limit: int = 100) -> list[dict[str, Any]]:
        """Requests of the Alexa skill, newest first; text = only those with it in item, list, said or intent."""
        cols = ("t", "locale", "type", "intent", "item_value", "item_er", "item_er_value", "list_value", "list_er",
                "list_er_value", "said", "end_session", "new_session", "pending", "user", "reason", "error")
        q = f"SELECT {', '.join(cols)} FROM alexa_requests WHERE t >= ?"
        args: list[Any] = [since_ms or 0]
        if text:
            like = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            q += " AND (" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in (
                "item_value", "item_er_value", "list_value", "list_er_value", "said", "intent")) + ")"
            args += [like] * 6
        q += " ORDER BY t DESC, n DESC LIMIT ?"
        args.append(limit)
        with self.lock:
            rows = self.db.execute(q, args).fetchall()
        return [dict(zip(cols, r)) for r in rows]

    def events(self, device_id: str, since_ms: int, until_ms: int | None = None, limit: int = 200000) -> list[dict]:
        """Events of one device in the shape of the SmartThings history (for series_compact), oldest first."""
        with self.lock:
            rows = self.db.execute(
                "SELECT e.t, a.component, a.capability, a.attribute, e.num, e.txt FROM events e JOIN devices d ON d.n=e.d "
                "JOIN attrs a ON a.n=e.a WHERE d.device_id=? AND e.t>=? AND e.t<=? ORDER BY e.t LIMIT ?",
                (device_id, since_ms, until_ms if until_ms is not None else 2 ** 62, limit)).fetchall()
        return [{"epoch": t, "component": comp, "capability": cap, "attribute": attr, "value": num if num is not None else txt}
                for t, comp, cap, attr, num, txt in rows]

    def brief(self) -> dict[str, Any]:
        """Cheap status for the setup page (no count of all events)."""
        with self.lock:
            lo, hi = self.db.execute("SELECT MIN(t), MAX(t) FROM events").fetchone()

        def iso(ms: int | None) -> str | None:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000)) if ms is not None else None
        return {"oldest": iso(lo), "newest": iso(hi), "size_mb": round(self.size() / 1024 ** 2, 1)}

    def stats(self) -> dict[str, Any]:
        with self.lock:
            n, lo, hi = self.db.execute("SELECT COUNT(*), MIN(t), MAX(t) FROM events").fetchone()
            devs = self.db.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
            day = self.db.execute("SELECT COUNT(*) FROM events WHERE t >= ?", ((time.time() - 86400) * 1000,)).fetchone()[0]
            top = self.db.execute(
                "SELECT d.label, a.attribute, COUNT(*) c FROM events e JOIN devices d ON d.n=e.d JOIN attrs a ON a.n=e.a "
                "WHERE e.t >= ? GROUP BY e.d, e.a ORDER BY c DESC LIMIT 10", ((time.time() - 86400) * 1000,)).fetchall()

            an, alo, ahi = self.db.execute("SELECT COUNT(*), MIN(t), MAX(t) FROM alexa_requests").fetchone()
            voice = self.db.execute("SELECT COUNT(*) FROM events WHERE a IN (SELECT n FROM attrs WHERE capability LIKE ?)",
                                    ("%alexaVoice%",)).fetchone()[0]

        def iso(ms: int | None) -> str | None:
            return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ms / 1000)) if ms is not None else None
        return {"events": n, "devices": devs, "oldest": iso(lo), "newest": iso(hi), "events_last_24h": day,
                "size_mb": round(self.size() / 1024 ** 2, 1), "busiest_last_24h": [f"{a} {b}: {c}" for a, b, c in top],
                "echo_requests": {"count": an, "oldest": iso(alo), "newest": iso(ahi), "kept": "without limit"},
                "echo_voice_events": {"count": voice, "kept": "7 days"}}


HISTORY: History | None = None


def history_open() -> History:
    global HISTORY
    if HISTORY is None:
        HISTORY = History(HISTORY_FILE)
    return HISTORY


HISTORY_PAGE_WAIT = 2.0        # SmartThings allows about 50 history requests a minute: stay at 30
HISTORY_429_WAIT = 65.0


async def history_collect(max_pages: int = 3000) -> dict[str, int]:
    """Read the history of the whole home from SmartThings, newest first, back to what is already stored. Until one
    run has reached 7 days back (all SmartThings keeps) every run goes that far; duplicates are ignored."""
    h = await asyncio.to_thread(history_open)
    c = await ST_CLOUD.load()
    names = {d["deviceId"]: {"label": _label(d), "room": _room(c, d.get("roomId")), "type": d.get("type")}
             for d in c.get("devices") or [] if d.get("deviceId")}
    newest = await asyncio.to_thread(h.newest)
    filled = await asyncio.to_thread(h.meta, "backfilled")
    floor = (newest - HISTORY_OVERLAP_MS) if (newest and filled) else int((time.time() - 7 * 86400) * 1000)
    url: str | None = f"/history/devices?locationId={c['loc']['locationId']}&limit=200"
    pages = added = seen = busy = 0
    done = False
    while url and pages < max_pages:
        try:
            j = await ST_CLOUD.call("GET", url) or {}
        except Exception as ex:  # noqa: BLE001
            if "429" not in str(ex) or busy >= 20:
                raise
            busy += 1
            await asyncio.sleep(HISTORY_429_WAIT)
            continue
        items = j.get("items") or []
        pages += 1
        seen += len(items)
        added += await asyncio.to_thread(h.add, [e for e in items if (e.get("epoch") or 0) >= floor], names)
        url = ((j.get("_links") or {}).get("next") or {}).get("href")
        if not url or not items or min((e.get("epoch") or 0) for e in items) < floor:
            done = True
            break
        await asyncio.sleep(HISTORY_PAGE_WAIT)
    if done and not filled:
        await asyncio.to_thread(h.meta, "backfilled", str(int(time.time())))
    return {"pages": pages, "seen": seen, "added": added}


# SmartThings' history API leaves some attributes out: not one battery event of any device was in history.db after
# 14 days (8-12-2026), while the devices do report it. Those are read from the device status once an hour instead
# and stored with the time SmartThings gives the value, so an unchanged value is not stored twice.
HISTORY_SNAPSHOT_CAPS: tuple[str, ...] = ("battery",)
HISTORY_SNAPSHOT_EVERY = 3600
HISTORY_SNAPSHOT_WAIT = 0.5


def _iso_ms(v: Any) -> int | None:
    try:
        when = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return int((when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)).timestamp() * 1000)


async def history_snapshot(caps: tuple[str, ...] = HISTORY_SNAPSHOT_CAPS) -> dict[str, int]:
    """Read the current value of the capabilities that the SmartThings history leaves out and store it as an event."""
    h = await asyncio.to_thread(history_open)
    c = await ST_CLOUD.load()
    names: dict[str, dict] = {}
    events: list[dict] = []
    read = 0
    for d in c.get("devices") or []:
        dev = d.get("deviceId")
        if not dev:
            continue
        for comp in d.get("components") or []:
            ids = {x.get("id") for x in comp.get("capabilities") or []}
            for cap in caps:
                if cap not in ids:
                    continue
                try:
                    st = await ST_CLOUD.call("GET", f"/devices/{dev}/components/{comp.get('id') or 'main'}/capabilities/{cap}/status") or {}
                except Exception as ex:  # noqa: BLE001
                    if "429" in str(ex):
                        raise
                    continue
                read += 1
                names[dev] = {"label": _label(d), "room": _room(c, d.get("roomId")), "type": d.get("type")}
                for attr, x in st.items():
                    if not isinstance(x, dict) or x.get("value") is None:
                        continue
                    ms = _iso_ms(x.get("timestamp"))
                    if ms is None:
                        continue
                    events.append({"deviceId": dev, "component": comp.get("id") or "main", "capability": cap,
                                   "attribute": attr, "epoch": ms, "value": x.get("value"), "unit": x.get("unit")})
                await asyncio.sleep(HISTORY_SNAPSHOT_WAIT)
    added = await asyncio.to_thread(h.add, events, names) if events else 0
    return {"read": read, "added": added}


# The private Alexa skill writes one JSON line per request to requests-YYYY-MM-DD.jsonl and keeps 7 days; the
# folder is served read-only as a plain directory listing. Every request is copied into history.db (alexa_requests).
ALEXA_REQ_URL = "https://home.stoeckel.nu/alexa-requests/"
ALEXA_REQ_IP = "192.168.20.10"        # the name is connected to this address directly (empty = normal DNS)
ALEXA_REQ_MAX = 32 * 1024 ** 2        # bytes per file or listing at most
ALEXA_REQ_FILE = re.compile(r'href="(requests-(\d{4}-\d{2}-\d{2})\.jsonl)"')
ALEXA_REQ_STATE: dict[str, Any] = {"error": None, "first": True}


class _FixedResolver(AbstractResolver):
    """One host name answered with a fixed address; TLS still checks the certificate against the name (SNI, Host)."""

    def __init__(self, host: str, ip: str) -> None:
        self.host, self.ip = host.lower(), ip
        self.other = aiohttp.ThreadedResolver()

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict[str, Any]]:
        if host.lower().rstrip(".") != self.host:
            return await self.other.resolve(host, port, family)
        fam = socket.AF_INET6 if ":" in self.ip else socket.AF_INET
        return [{"hostname": host, "host": self.ip, "port": port, "family": fam, "proto": 0, "flags": socket.AI_NUMERICHOST}]

    async def close(self) -> None:
        await self.other.close()


def alexa_requests_cfg(cfg: dict[str, Any] | None = None) -> tuple[str, str]:
    c = claude_cfg(cfg)
    url = str(c.get("alexa_requests_url") or ALEXA_REQ_URL).strip()
    ip = c.get("alexa_requests_ip")
    ip = ALEXA_REQ_IP if ip is None else str(ip).strip()
    return (url if url.endswith("/") else url + "/"), ip


async def _alexa_get(session: aiohttp.ClientSession, url: str) -> str:
    async with session.get(url, headers={"User-Agent": f"stoeckie-bridge/{VERSION}"}) as r:
        if r.status != 200:
            raise RuntimeError(f"HTTP {r.status}")
        body = bytearray()
        async for chunk in r.content.iter_chunked(65536):
            body += chunk
            if len(body) > ALEXA_REQ_MAX:
                raise RuntimeError("file too large")
        return body.decode("utf-8", "replace")


async def alexa_requests_collect(everything: bool = False, cfg: dict[str, Any] | None = None) -> dict[str, int]:
    """Read the listing and copy the request files of today and yesterday (UTC) into history.db; all files when
    everything is set or nothing is stored yet. Lines already stored are ignored."""
    from urllib.parse import urlsplit
    url, ip = alexa_requests_cfg(cfg)
    h = await asyncio.to_thread(history_open)
    if not everything and not await asyncio.to_thread(h.alexa_count):
        everything = True
    host = urlsplit(url).hostname or ""
    connector = aiohttp.TCPConnector(resolver=_FixedResolver(host, ip)) if ip and host else None
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60), connector=connector) as session:
        listing = await _alexa_get(session, url)
        files = sorted(set(ALEXA_REQ_FILE.findall(listing)))
        if not everything:
            now = time.time()
            days = {time.strftime("%Y-%m-%d", time.gmtime(now - d * 86400)) for d in (0, 1)}
            files = [f for f in files if f[1] in days]
        added = 0
        for name, _day in files:
            text = await _alexa_get(session, url + name)
            added += await asyncio.to_thread(h.add_alexa, text.splitlines())
    return {"files": len(files), "added": added}


def _alexa_error(ex: BaseException) -> str:
    """Short reason without the address or anything secret."""
    if isinstance(ex, RuntimeError):
        return str(ex)[:60]
    if isinstance(ex, asyncio.TimeoutError):
        return "timeout"
    return type(ex).__name__[:60]


async def alexa_requests_step() -> None:
    """One run of the collector; a problem is logged once per change and never stops the bridge."""
    try:
        r = await alexa_requests_collect(everything=ALEXA_REQ_STATE["first"])
    except asyncio.CancelledError:
        raise
    except Exception as ex:  # noqa: BLE001
        err = _alexa_error(ex)
        if err != ALEXA_REQ_STATE["error"]:
            log.warning("[echo requests] reading the requests of the Alexa skill failed: %s", err)
        ALEXA_REQ_STATE["error"] = err
        return
    if ALEXA_REQ_STATE["error"] is not None:
        log.info("[echo requests] reading works again")
    if ALEXA_REQ_STATE["first"]:
        log.info("[echo requests] %d new request(s) from %d file(s)", r["added"], r["files"])
    ALEXA_REQ_STATE["error"] = None
    ALEXA_REQ_STATE["first"] = False


def _amsterdam(ms: int) -> str:
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.fromtimestamp(ms / 1000, ZoneInfo("Europe/Amsterdam")).strftime("%Y-%m-%d %H:%M:%S %Z")
    except Exception:  # noqa: BLE001
        return time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(ms / 1000))


async def alexa_requests_tool(a: dict[str, Any]) -> dict[str, Any]:
    """The tool alexa_requests: read only, from history.db."""
    if not HISTORY_FILE.exists():
        return {"alexa_requests": "no local history (claude.history in config.json)"}
    h = str(a.get("hours") if a.get("hours") is not None else 72).strip().lower()
    try:
        hours = None if h in ("all", "") else float(h)
    except ValueError:
        raise ValueError("hours: a number or 'all'") from None
    if hours is not None and hours <= 0:
        hours = None
    try:
        limit = max(1, min(1000, int(a.get("limit") or 100)))
    except (TypeError, ValueError):
        raise ValueError("limit: a number from 1 to 1000") from None
    text = " ".join(str(a.get("text") or "").split())[:100]
    since = int((time.time() - hours * 3600) * 1000) if hours is not None else None
    rows = await asyncio.to_thread(history_open().alexa_list, since, text, limit)
    out = []
    for r in rows:
        x: dict[str, Any] = {"time_utc": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(r["t"] / 1000)),
                             "time_local": _amsterdam(r["t"])}
        for k in ("intent", "type", "locale"):
            if r[k]:
                x[k] = r[k]
        for k in ("item", "list"):
            s = {f: r[f"{k}_{f}"] for f in ("value", "er", "er_value") if r[f"{k}_{f}"]}
            if s:
                x[k] = s
        for k in ("said", "pending", "reason", "error", "user"):
            if r[k]:
                x[k] = r[k]
        if r["end_session"] is not None:
            x["end"] = bool(r["end_session"])
        if r["new_session"] is not None:
            x["new_session"] = bool(r["new_session"])
        out.append(x)
    return {"hours": "all" if hours is None else (int(hours) if hours == int(hours) else hours), "text": text or None, "count": len(out),
            "more": len(out) == limit, "requests": out}


async def history_loop() -> None:
    await asyncio.sleep(120)
    first = True
    last_prune = 0.0
    last_snap = 0.0
    while True:
        try:
            if claude_cfg().get("history") and STCloud.configured():
                r = await history_collect()
                if first or r["pages"] > 20:
                    log.info("[history] %d new event(s) from %d page(s)", r["added"], r["pages"])
                if time.time() - last_snap > HISTORY_SNAPSHOT_EVERY:
                    last_snap = time.time()
                    sn = await history_snapshot()
                    if first:
                        log.info("[history] battery of %d device(s) read, %d new value(s)", sn["read"], sn["added"])
                first = False
                gone = await asyncio.to_thread(history_open().expire_short)
                if gone:
                    log.debug("[history] %d Echo voice event(s) older than 7 days removed", gone)
                if time.time() - last_prune > 6 * 3600:
                    last_prune = time.time()
                    gone = await asyncio.to_thread(history_open().prune, history_max_bytes())
                    if gone:
                        log.info("[history] over the size limit: %d oldest event(s) removed", gone)
        except Exception as ex:  # noqa: BLE001
            log.warning("[history] %s", str(ex)[:200])
        if claude_cfg().get("history"):
            await alexa_requests_step()
        await asyncio.sleep(HISTORY_EVERY)


def _echo_live() -> Any:
    e = ECHO_LIVE
    if e is None or e.login is None:
        raise RuntimeError("the Echo part is not logged in")
    return e


async def _alexa_call(method: str, path: str, body: Any = None, app: bool = False) -> tuple[int, Any]:
    """An Alexa web API call with the session of the Echo part (website identity, or the Alexa app's with app)."""
    lg = _echo_live().login
    hdr = lg._headers.copy()
    csrf = next((c.value for c in lg.session.cookie_jar if c.key == "csrf"), None)
    if csrf:
        hdr["csrf"] = csrf
    hdr.update({"Accept": "application/json", "Content-Type": "application/json; charset=utf-8"})
    if app:
        hdr["User-Agent"] = EchoCloud.ALEXA_APP_UA
    elif method == "GET" and path.startswith("/api/notifications"):
        # with the user agent of the app Amazon always answers "400 Rate exceeded" here (alexa-remote, openhab #21515)
        from alexapy.const import API_USER_AGENT
        hdr["User-Agent"] = API_USER_AGENT
    async with lg.session.request(method, "https://alexa." + lg.url + path, json=body, headers=hdr, ssl=lg._ssl,
                                  timeout=aiohttp.ClientTimeout(total=30)) as r:
        txt = await r.text()
    try:
        return r.status, (json.loads(txt) if txt else None)
    except ValueError:
        return r.status, txt[:300]


def _routine_summary(r: dict[str, Any]) -> dict[str, Any]:
    trig = []
    for t in r.get("triggers") or []:
        p = t.get("payload") or {}
        trig.append({k: v for k, v in {"type": t.get("type"), "utterance": p.get("utterance"),
                                       "device": p.get("deviceSerialNumber") or p.get("entityId") or
                                       (p.get("endpointId") if isinstance(p.get("endpointId"), str) else None),
                                       "event": p.get("eventType") or p.get("name")}.items() if v})
    seq = json.dumps(r.get("sequence") or {})
    return {"id": r.get("automationId"), "name": r.get("name"), "status": r.get("status"), "triggers": trig,
            "actions": seq.count('"type"')}


async def admin_alexa_routines(a: dict[str, Any]) -> Any:
    if a.get("path"):
        # read only: any GET under /api/behaviors/ (to see the formats Amazon uses), /api/phoenix/group (groups) or
        # /api/notifications (alarms, timers and reminders of the Echos)
        path = str(a["path"])
        if not re.fullmatch(r"/api/(behaviors/|phoenix/group|notifications)[A-Za-z0-9_./?=&:%-]{0,300}", path) or ".." in path:
            raise ValueError("path: a GET path under /api/behaviors/, /api/phoenix/group or /api/notifications")
        status, js = await _alexa_call("GET", path)
        txt = json.dumps(js, ensure_ascii=False)
        return {"status": status, "answer": js if len(txt) < 60000 else txt[:60000]}
    if a.get("endpoints") is not None:
        # Alexa's devices with their endpoint id (what routine triggers and actions name as target)
        e = _echo_live()
        status, js, body = await e._alexa_json("post", "/nexus/v1/graphql", {"query": ECHO_GQL_ENDPOINTS.replace(
            "applianceId", "applianceId friendlyName")})
        items = ((((js or {}).get("data") or {}).get("endpoints") or {}).get("items") or []) if isinstance(js, dict) else []
        text = str(a.get("endpoints") or "").lower()
        out = []
        for it in items:
            la = it.get("legacyAppliance") or {}
            name = str(la.get("friendlyName") or "")
            if text and text not in name.lower():
                continue
            serials = [x.get("dmsDeviceSerialNumber") for x in la.get("alexaDeviceIdentifierList") or [] if isinstance(x, dict)]
            out.append({"name": name, "endpointId": it.get("id"), "applianceId": la.get("applianceId"),
                        "types": la.get("applianceTypes"),
                        "maker": la.get("manufacturerName"), "echo": bool(serials)})
        return {"count": len(out), "endpoints": out[:300]}
    status, js = await _alexa_call("GET", "/api/behaviors/v2/automations?limit=2000")
    if status >= 300 or not isinstance(js, list):
        raise RuntimeError(f"Alexa routines: HTTP {status} {str(js)[:200]}")
    if a.get("id"):
        hit = [r for r in js if r.get("automationId") == a["id"]]
        if not hit:
            raise ValueError("no routine with that id")
        return hit[0]
    text = str(a.get("text") or "").lower()
    return {"count": len(js), "routines": [_routine_summary(r) for r in js
                                           if not text or text in str(r.get("name") or "").lower()]}


async def admin_alexa_devices_remove(a: dict[str, Any]) -> Any:
    """Remove smart home devices of one maker (skill) from Alexa, e.g. after that skill was disabled."""
    from urllib.parse import quote
    maker = str(a.get("maker") or "").strip()
    if not maker:
        raise ValueError("maker: the exact manufacturer name of the devices to remove (as alexa_routines endpoints shows)")
    names = {str(n).strip().lower() for n in (a.get("names") or []) if str(n).strip()}
    apply = a.get("apply") is True
    e = _echo_live()
    status, js, body = await e._alexa_json("post", "/nexus/v1/graphql", {"query": ECHO_GQL_ENDPOINTS.replace(
        "applianceId", "applianceId friendlyName")})
    items = ((((js or {}).get("data") or {}).get("endpoints") or {}).get("items") or []) if isinstance(js, dict) else []
    hits = []
    for it in items:
        la = it.get("legacyAppliance") or {}
        if str(la.get("manufacturerName") or "") != maker or not la.get("applianceId"):
            continue
        if la.get("alexaDeviceIdentifierList"):  # never an Echo itself
            continue
        name = str(la.get("friendlyName") or "")
        if names and name.lower() not in names:
            continue
        hits.append((name, str(la["applianceId"])))
    if not apply:
        return {"maker": maker, "would_remove": len(hits), "names": sorted({n for n, _ in hits})[:300],
                "note": "dry run; pass apply=true to remove"}
    done, failed = 0, []
    for name, aid in hits[:400]:
        st, ans = await _alexa_call("DELETE", "/api/phoenix/appliance/" + quote(aid, safe=""))
        if st < 300:
            done += 1
        else:
            failed.append(f"{name}: HTTP {st} {str(ans)[:80]}")
    log.info("[admin] Alexa devices of %r removed: %d, failed %d", maker[:40], done, len(failed))
    return {"maker": maker, "removed": done, "failed": failed[:30]}


def alarm_when(time_txt: Any, date_txt: Any, now: Any) -> str:
    """The first ring as YYYY-MM-DDTHH:MM:SS in local time; without a date the next time this hour comes."""
    import datetime as dt
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(time_txt or "").strip())
    if not m:
        raise ValueError("time: HH:MM (24 hours)")
    if date_txt:
        day = dt.date.fromisoformat(str(date_txt))
    else:
        day = now.date()
        if (int(m[1]), int(m[2])) <= (now.hour, now.minute):
            day += dt.timedelta(days=1)
    when = dt.datetime(day.year, day.month, day.day, int(m[1]), int(m[2]))
    if when <= now.replace(tzinfo=None):
        raise ValueError("this moment is already past")
    return when.strftime("%Y-%m-%dT%H:%M:%S")


async def admin_alexa_alarm(a: dict[str, Any]) -> Any:
    """Alarms of the Echos through Amazon's own API: silent, no Echo says anything."""
    import datetime as dt
    from zoneinfo import ZoneInfo
    from alexapy import AlexaAPI
    e = _echo_live()
    names = {str(sr): str(d.get("accountName") or sr) for sr, d in e.devs.items()}
    echo = str(a.get("echo") or "").strip().lower()
    action = str(a.get("action") or "list")

    async def read() -> list[dict[str, Any]]:
        status, js = await _alexa_call("GET", "/api/notifications")
        if status != 200 or not isinstance(js, dict):
            raise RuntimeError(f"Alexa: HTTP {status} {str(js)[:200]}")
        return [n for n in js.get("notifications") or [] if "Alarm" in str(n.get("type"))]

    def show(n: dict[str, Any]) -> dict[str, Any]:
        return {"echo": names.get(str(n.get("deviceSerialNumber")), "?"), "date": n.get("originalDate"),
                "time": str(n.get("originalTime") or "")[:5], "status": n.get("status"),
                "repeat": n.get("recurringPattern"), "id": n.get("notificationIndex")}

    def pick(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [n for n in items if not echo or names.get(str(n.get("deviceSerialNumber")), "").lower() == echo]

    if action == "list":
        return {"alarms": [show(n) for n in pick(await read())]}
    if action == "create":
        hit = [sr for sr, n in names.items() if n.lower() == echo]
        if len(hit) != 1:
            raise ValueError("echo: the exact name of one Echo: " + ", ".join(sorted(names.values())))
        when = alarm_when(a.get("time"), a.get("date"), dt.datetime.now(ZoneInfo("Europe/Amsterdam")))
        ok = await AlexaAPI.create_alarm(e.login, hit[0], str(e.devs[hit[0]].get("deviceType")), when)
        log.info("[admin] Alexa alarm %s on %s: %s", when, names[hit[0]], "ok" if ok else "refused")
        await asyncio.sleep(2)
        return {"created": bool(ok), "when": when, "alarms": [show(n) for n in pick(await read())]}
    if action in ("off", "delete"):
        hits = [n for n in pick(await read()) if n.get("notificationIndex") == a.get("id")]
        if len(hits) != 1:
            raise ValueError("id: the id of one alarm, as list shows it")
        ok = await (AlexaAPI.disable_alarm(e.login, str(a["id"])) if action == "off"
                    else AlexaAPI.delete_notification(e.login, hits[0]))
        log.info("[admin] Alexa alarm %s: %s", action, "ok" if ok else "refused")
        await asyncio.sleep(2)
        return {action: bool(ok), "alarms": [show(n) for n in pick(await read())]}
    raise ValueError("action: list, create, off or delete")


async def admin_alexa_group_delete(a: dict[str, Any]) -> Any:
    """Delete an Alexa group that has no members (its devices are never touched)."""
    from urllib.parse import quote
    gid = str(a.get("groupId") or "")
    if not gid.startswith("amzn1.HomeAutomation.ApplianceGroup."):
        raise ValueError("groupId: the id of an Alexa group (alexa_routines path /api/phoenix/group)")
    status, js = await _alexa_call("GET", "/api/phoenix/group")
    if status >= 300 or not isinstance(js, dict):
        raise RuntimeError(f"Alexa: HTTP {status}")
    grp = next((g for g in js.get("applianceGroups") or [] if g.get("groupId") == gid), None)
    if grp is None:
        raise ValueError("no Alexa group with this groupId")
    if grp.get("applianceIds"):
        raise ValueError(f"group {grp.get('name')!r} still has {len(grp['applianceIds'])} member(s); empty it first")
    status, js = await _alexa_call("DELETE", "/api/phoenix/group/" + quote(gid, safe=""))
    log.info("[admin] Alexa group %r deleted: HTTP %s", str(grp.get("name"))[:40], status)
    if status >= 300:
        raise RuntimeError(f"Alexa: HTTP {status} {str(js)[:300]}")
    return {"status": status, "deleted": grp.get("name")}


async def admin_alexa_group_put(a: dict[str, Any]) -> Any:
    """Change the members of an existing Alexa group (group = the JSON from /api/phoenix/group, with applianceIds)."""
    from urllib.parse import quote
    grp = a.get("group")
    if not isinstance(grp, dict) or not str(grp.get("groupId") or "").startswith("amzn1.HomeAutomation.ApplianceGroup."):
        raise ValueError("group: an Alexa group JSON (as alexa_routines path /api/phoenix/group returns) with its groupId")
    if not isinstance(grp.get("applianceIds"), list):
        raise ValueError("group.applianceIds: the list of appliance ids")
    status, js = await _alexa_call("PUT", "/api/phoenix/group/" + quote(str(grp["groupId"]), safe=""), grp)
    log.info("[admin] Alexa group %r changed: HTTP %s", str(grp.get("name"))[:40], status)
    if status >= 300:
        raise RuntimeError(f"Alexa: HTTP {status} {str(js)[:300]}")
    return {"status": status, "answer": js if not isinstance(js, str) else js[:300]}


async def admin_alexa_routine_put(a: dict[str, Any]) -> Any:
    rule = a.get("rule")
    if not isinstance(rule, dict) or not rule.get("triggers") or not (rule.get("sequence") or rule.get("sequenceJson")):
        raise ValueError("rule: a routine JSON with triggers and sequence")
    from urllib.parse import quote
    rid = rule.get("automationId")
    # the Alexa web app writes routines to /api/behaviors/automations (v2 is read only); try both
    tried = []
    v1 = {k: v for k, v in rule.items() if k != "sequence"}
    if "sequenceJson" not in v1 and rule.get("sequence"):
        v1["sequenceJson"] = json.dumps(rule["sequence"])
    base = "/api/behaviors/automations" + ("/" + quote(str(rid), safe="") if rid else "")
    status, js = 0, None
    for how, body, app in (("web", rule, False), ("app", rule, True), ("web sequenceJson", v1, False),
                           ("app sequenceJson", v1, True)):
        status, js = await _alexa_call("PUT" if rid else "POST", base, body, app)
        tried.append(f"{how}: {status} {str(js)[:60]}")
        if status < 300:
            break
    log.info("[admin] Alexa routine %s %r: HTTP %s", "changed" if rid else "created", str(rule.get("name"))[:60], status)
    if status >= 300:
        raise RuntimeError(f"Alexa: HTTP {status} {str(js)[:400]} ({'; '.join(tried)})")
    return {"status": status, "answer": js if not isinstance(js, dict) else
            {k: js.get(k) for k in ("automationId", "name", "status") if k in js} or js}


async def admin_virtual_switch(a: dict[str, Any]) -> Any:
    label = " ".join(str(a.get("name") or "").split())
    if not label or len(label) > 80:
        raise ValueError("name: 1 to 80 characters")
    c = await ST_CLOUD.load(True)
    if any(_norm(_label(x)) == _norm(label) for x in c.get("devices") or []):
        raise ValueError(f"a device is already called {label}")
    body: dict[str, Any] = {"name": label, "prototype": "VIRTUAL_SWITCH",
                            "owner": {"ownerType": "LOCATION", "ownerId": c["loc"]["locationId"]}}
    room = " ".join(str(a.get("room") or "").split())
    if room:
        hit = [r for r in c.get("rooms") or [] if r.get("roomId") == room or _norm(r.get("name")) == _norm(room)]
        if len(hit) != 1:
            raise ValueError("room: one of " + ", ".join(sorted(str(r.get("name")) for r in c.get("rooms") or [])))
        body["roomId"] = hit[0]["roomId"]
    j = await admin_st_raw("POST", "https://api.smartthings.com/virtualdevices/prototypes", body=body)
    log.info("[admin] virtual switch %s made", label)
    return {"id": (j or {}).get("deviceId"), "name": (j or {}).get("label") or label, "room": room or None}


async def admin_device_rename(a: dict[str, Any]) -> dict[str, Any]:
    """Give one device another name (label) and/or put it in another room. Nothing else of the device changes."""
    c = await ST_CLOUD.load(True)
    d = st_find_device(c, str(a.get("device") or ""))
    label = " ".join(str(a.get("name") or "").split())
    room = " ".join(str(a.get("room") or "").split())
    if not label and not room:
        raise ValueError("name or room is required")
    if len(label) > 80 or any(ord(ch) < 32 for ch in label):
        raise ValueError("name: at most 80 characters, no control characters")
    old = {"name": _label(d), "room": _room(c, d.get("roomId"))}
    body: dict[str, Any] = {}
    if label and label != _label(d):
        clash = [x for x in c.get("devices") or [] if x is not d and _norm(_label(x)) == _norm(label)]
        if clash:
            raise ValueError(f"another device is already called {_label(clash[0])}")
        body["label"] = label
    if room:
        hit = [r for r in c.get("rooms") or [] if r.get("roomId") == room or _norm(r.get("name")) == _norm(room)]
        if len(hit) != 1:
            raise ValueError("room: one of " + ", ".join(sorted(str(r.get("name")) for r in c.get("rooms") or [])))
        if hit[0]["roomId"] != d.get("roomId"):
            body["roomId"] = hit[0]["roomId"]
    if body:
        await admin_st_raw("PUT", f"https://api.smartthings.com/devices/{d['deviceId']}", body=body)
    c = await ST_CLOUD.load(True)
    n = st_find_device(c, d["deviceId"])
    now = {"name": _label(n), "room": _room(c, n.get("roomId"))}
    log.info("[admin] device %s (%s) is now %s (%s)", old["name"], old["room"], now["name"], now["room"])
    return {"id": d["deviceId"], "was": old, "now": now}


def device_driver_hub(d: dict[str, Any]) -> tuple[str | None, str | None]:
    """(driverId, hubId) of a device from the SmartThings device list (lan, zigbee, zwave, matter, ...)."""
    for k in ("lan", "zigbee", "zwave", "matter", "edgeChild"):
        x = d.get(k)
        if isinstance(x, dict) and x.get("driverId"):
            return x.get("driverId"), x.get("hubId") or d.get("parentDeviceId")
    return None, None


async def admin_device_delete(a: dict[str, Any]) -> dict[str, Any]:
    """Delete one device. Only by its exact id, and the name has to match too, so a loose name can never remove the
    wrong device. Hubs are refused."""
    c = await ST_CLOUD.load(True)
    did, name = str(a.get("id") or "").strip(), " ".join(str(a.get("name") or "").split())
    d = next((x for x in c.get("devices") or [] if x.get("deviceId") == did), None)
    if not d:
        raise ValueError("no device with this id")
    if _label(d) != name:
        raise ValueError(f"name does not match: the device with this id is called {_label(d)}")
    if d.get("type") == "HUB":
        raise ValueError("a hub is not deleted with this tool")
    await admin_st_raw("DELETE", f"https://api.smartthings.com/devices/{did}")
    ST_CLOUD.cache["t"] = 0
    log.info("[admin] device deleted: %s (%s, %s)", name, d.get("type"), _room(c, d.get("roomId")))
    return {"deleted": {"id": did, "name": name, "type": d.get("type"), "room": _room(c, d.get("roomId"))}}


async def admin_driver_remove(a: dict[str, Any]) -> dict[str, Any]:
    """Uninstall a driver from one hub. Refused while a device on that hub still uses it."""
    hubs = await admin_hubs(True)
    want = str(a.get("hub") or "").strip()
    hub = next((h for h in hubs if h["id"] == want or _norm(h["name"]) == _norm(want)), None)
    if not hub:
        raise ValueError("hub: one of " + ", ".join(h["name"] for h in hubs))
    installed = await admin_st_raw("GET", f"https://api.smartthings.com/hubdevices/{hub['id']}/drivers") or []
    installed = installed.get("items", []) if isinstance(installed, dict) else installed
    dw = str(a.get("driver") or "").strip()
    drv = [x for x in installed if x.get("driverId") == dw or _norm(x.get("name")) == _norm(dw)]
    if len(drv) != 1:
        raise ValueError(f"driver: {len(drv)} match(es) on {hub['name']}; use the driverId")
    drv = drv[0]
    c = await ST_CLOUD.load(True)
    users = [_label(d) for d in c.get("devices") or [] if device_driver_hub(d) == (drv["driverId"], hub["id"])]
    if users:
        raise ValueError(f"still used on {hub['name']} by: " + ", ".join(sorted(users)))
    await admin_st_raw("DELETE", f"https://api.smartthings.com/hubdevices/{hub['id']}/drivers/{drv['driverId']}")
    ADMIN_STATE["hubs_t"] = 0
    log.info("[admin] driver %s removed from %s", drv.get("name"), hub["name"])
    return {"removed": {"driver": drv.get("name"), "driverId": drv["driverId"], "hub": hub["name"]}}


NEW_DEVICES_FILE = DATA / "known-devices.json"
NEW_DEVICES_EVERY = 600


def new_devices_diff(known: list[str] | None, devices: list[dict]) -> tuple[list[str], list[dict]]:
    """(the ids to remember, the devices that are new). No list yet: everything is known, nothing is new."""
    ids = [d["deviceId"] for d in devices if d.get("deviceId")]
    if known is None:
        return ids, []
    seen = set(known)
    return sorted(seen | set(ids)), [d for d in devices if d.get("deviceId") and d["deviceId"] not in seen]


async def new_devices_once() -> list[dict]:
    try:
        known = json.loads(NEW_DEVICES_FILE.read_text(encoding="utf-8"))
        known = known if isinstance(known, list) else None
    except (OSError, ValueError):
        known = None
    c = await ST_CLOUD.load(True)
    ids, new = new_devices_diff(known, c.get("devices") or [])
    if known is None or new:
        tmp = NEW_DEVICES_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(ids), encoding="utf-8")
        os.replace(tmp, NEW_DEVICES_FILE)
    if known is None:
        log.info("[claude] new device watch: %d device(s) known from now on", len(ids))
    for d in new:
        log.info("[claude] new device in SmartThings: %s (%s, room %s)", _label(d), d.get("type"),
                 _room(c, d.get("roomId")) or "none")
    if new and ECHO_NOW is not None:
        names = ", ".join(_label(d) for d in new[:5]) + (f" and {len(new) - 5} more" if len(new) > 5 else "")
        try:
            await ECHO_NOW.push_to_phone("SmartThings: new device" + ("s" if len(new) > 1 else ""),
                                         f"New in SmartThings: {names}. Ask Claude to name it and put it in a room.")
        except Exception as ex:  # noqa: BLE001
            log.warning("[claude] new device notification failed: %s", str(ex)[:160])
    return new


async def new_devices_loop() -> None:
    """claude.notify_new_devices: tell the owner (Alexa app notification, bridge log) when a device was added to the
    home, so it can get its name and room without looking for it."""
    await asyncio.sleep(90)
    while True:
        try:
            if claude_cfg().get("notify_new_devices") and STCloud.configured():
                await new_devices_once()
        except Exception as ex:  # noqa: BLE001
            log.warning("[claude] new device watch: %s", str(ex)[:160])
        await asyncio.sleep(NEW_DEVICES_EVERY)


# ---------------------------------------------------------------- Auto Mode: level signals with their value
# The hidden "zz Auto: wijziging ..." rules of the Auto Mode driver signal every change of a zone's devices. Since
# Auto Mode 2026-12-02a a level signal can carry the value (second argument), so the driver can ignore measuring
# errors (a closed curtain that reports 3 % instead of 2 %). This rewrites such rules: "level:<lamp>" gets the
# lamp's level, "shade:<shade>" is split into a rule part for the position (with the value) and one for
# open/closed/opening (without). Parts that already send a value, and other kinds, stay as they are.
AUTO_SIGNAL_CAP = "autoSignal"
AUTO_LEVEL_ATTRS = {("switchLevel", "level"), ("windowShadeLevel", "shadeLevel")}


def _strip_ids(x):
    if isinstance(x, dict):
        return {k: _strip_ids(v) for k, v in x.items() if k != "id"}
    if isinstance(x, list):
        return [_strip_ids(v) for v in x]
    return x


def _changes_operands(cond, out):
    """Every device operand of a 'changes' condition anywhere in this condition."""
    if isinstance(cond, dict):
        ch = cond.get("changes")
        if isinstance(ch, dict) and isinstance((ch.get("operand") or {}).get("device"), dict):
            out.append(ch["operand"]["device"])
        for k, v in cond.items():
            if k not in ("then", "else", "changes"):
                _changes_operands(v, out)
    elif isinstance(cond, list):
        for v in cond:
            _changes_operands(v, out)
    return out


def _changes_if(dev, then):
    op = {k: dev[k] for k in ("devices", "component", "capability", "attribute") if k in dev}
    return {"changes": {"operand": {"device": {**op, "trigger": "Always"}, "type": "device"}}, "type": "changes",
            "then": then, "sequence": {"then": "Parallel", "else": "Parallel"}}


def auto_signal_values(actions):
    """(new actions, number of rule parts changed) for the actions of one rule."""
    out, changed = [], 0
    for act in actions or []:
        iff = act.get("if") if isinstance(act, dict) else None
        then = (iff or {}).get("then") or []
        cmd = None
        if iff and len(then) == 1 and not iff.get("else"):
            cmds = ((then[0].get("command") or {}).get("commands")) or []
            if len(cmds) == 1 and str(cmds[0].get("capability", "")).endswith("." + AUTO_SIGNAL_CAP) \
                    and cmds[0].get("command") == "signal":
                cmd = cmds[0]
        args = (cmd or {}).get("arguments") or []
        src = str((args[0] or {}).get("string") or "") if len(args) == 1 and isinstance(args[0], dict) else ""
        kind = src.split(":", 1)[0]
        if kind not in ("level", "shade"):
            out.append(act)
            continue
        ops = _changes_operands({k: v for k, v in iff.items() if k not in ("then", "else")}, [])
        lev = [o for o in ops if (o.get("capability"), o.get("attribute")) in AUTO_LEVEL_ATTRS]
        rest = [o for o in ops if (o.get("capability"), o.get("attribute")) not in AUTO_LEVEL_ATTRS]
        if len(lev) != 1:
            out.append(act)
            continue

        def signal(value_of=None):
            a = [{"string": src, "type": "string"}]
            if value_of:
                val = {k: value_of[k] for k in ("devices", "component", "capability", "attribute") if k in value_of}
                a.append({"device": {**val, "trigger": "Never"}, "type": "device"})
            c = _strip_ids(then[0]["command"])
            c["commands"] = [{**_strip_ids(cmd), "arguments": a}]
            return [{"command": c, "type": "command"}]

        out.append({"if": _changes_if(lev[0], signal(lev[0])), "type": "if"})
        for o in rest:
            out.append({"if": _changes_if(o, signal()), "type": "if"})
        changed += 1
    return out, changed


# ---------------------------------------------------------------- Proxmox (admin tools for Claude)
# A Proxmox API token (user claude@pve, role ClaudeVM: VM audit, power, snapshot, guest agent; no host shell, no
# users) is pasted on the Claude part of the setup page. The self-signed certificate of Proxmox is pinned when the
# token is saved. Only the LAN address: Proxmox is never reached over the internet.
PVE_POWER = ("start", "shutdown", "reboot", "stop")


def pve_cfg(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    return (claude_cfg(cfg).get("admin") or {}).get("proxmox") or {}


async def pve_call(method: str, path: str, data: dict[str, Any] | None = None, timeout: int = 60) -> Any:
    p = pve_cfg()
    if not (p.get("host") and p.get("token_id") and p.get("secret") and p.get("pin")):
        raise RuntimeError("Proxmox is not set up (bridge setup page, Claude part, Proxmox)")
    url = f"https://{p['host']}:{int(p.get('port') or 8006)}/api2/json{path}"
    hdr = {"Authorization": f"PVEAPIToken={p['token_id']}={p['secret']}"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.request(method, url, headers=hdr, data=data,
                                       ssl=aiohttp.Fingerprint(bytes.fromhex(p["pin"]))) as r:
                text = await r.text()
                if r.status in (401, 403):
                    raise PermissionError(f"Proxmox refused (HTTP {r.status}): token or rights. {text[:200]}")
                if r.status >= 400:
                    raise RuntimeError(f"Proxmox HTTP {r.status}: {text[:300]}")
                return (json.loads(text) if text else {}).get("data")
    except aiohttp.ServerFingerprintMismatch:
        raise PermissionError("the Proxmox certificate changed: save the token again on the setup page") from None


def pve_vmid(a: dict[str, Any]) -> int:
    try:
        v = int(a.get("vmid"))
    except (TypeError, ValueError):
        raise ValueError("vmid: the number of the VM, e.g. 101") from None
    if not 100 <= v <= 999999999:
        raise ValueError("vmid out of range")
    return v


def pve_node() -> str:
    node = str(pve_cfg().get("node") or "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}", node):
        raise RuntimeError("Proxmox node name not set")
    return node


async def admin_pve_vms(_a: dict[str, Any]) -> dict[str, Any]:
    node = pve_node()
    st = await pve_call("GET", f"/nodes/{node}/status")
    vms = await pve_call("GET", f"/nodes/{node}/qemu")
    out = []
    for v in sorted(vms or [], key=lambda x: int(x.get("vmid", 0))):
        out.append({"vmid": v.get("vmid"), "name": v.get("name"), "status": v.get("status"),
                    "cpu": round(float(v.get("cpu") or 0), 3), "mem_mb": int((v.get("mem") or 0) / 1048576),
                    "maxmem_mb": int((v.get("maxmem") or 0) / 1048576), "uptime_s": v.get("uptime")})
    mem = (st or {}).get("memory") or {}
    return {"node": node, "pve": (st or {}).get("pveversion"), "uptime_s": (st or {}).get("uptime"),
            "cpu": round(float((st or {}).get("cpu") or 0), 3), "loadavg": (st or {}).get("loadavg"),
            "mem_used_mb": int((mem.get("used") or 0) / 1048576), "mem_total_mb": int((mem.get("total") or 0) / 1048576),
            "vms": out}


async def admin_pve_exec(a: dict[str, Any]) -> dict[str, Any]:
    vmid, node = pve_vmid(a), pve_node()
    cmd = str(a.get("command") or "")
    if not cmd.strip():
        raise ValueError("command: the shell command (bash) to run inside the VM")
    wait = max(5, min(600, int(float(a.get("timeout") or 120))))
    r = await pve_call("POST", f"/nodes/{node}/qemu/{vmid}/agent/exec", {"command": "bash", "input-data": cmd})
    pid = (r or {}).get("pid")
    if pid is None:
        raise RuntimeError(f"guest agent gave no pid: {r}")
    log.info("[admin] pve_exec vm %s pid %s (%d chars)", vmid, pid, len(cmd))
    end = time.monotonic() + wait
    while time.monotonic() < end:
        await asyncio.sleep(1)
        s = await pve_call("GET", f"/nodes/{node}/qemu/{vmid}/agent/exec-status?pid={int(pid)}")
        if s and s.get("exited"):
            return {"vmid": vmid, "exitcode": s.get("exitcode"),
                    "out": admin_mask(str(s.get("out-data") or ""))[-50000:],
                    "err": admin_mask(str(s.get("err-data") or ""))[-20000:],
                    "out_truncated": bool(s.get("out-truncated"))}
    return {"vmid": vmid, "pid": pid, "still_running": True,
            "note": f"not finished after {wait} s; it keeps running in the VM"}


async def admin_pve_power(a: dict[str, Any]) -> dict[str, Any]:
    vmid, node = pve_vmid(a), pve_node()
    act = str(a.get("action") or "")
    if act not in PVE_POWER:
        raise ValueError("action: " + ", ".join(PVE_POWER))
    task = await pve_call("POST", f"/nodes/{node}/qemu/{vmid}/status/{act}")
    log.info("[admin] pve_power vm %s %s", vmid, act)
    return {"vmid": vmid, "action": act, "task": task}


async def admin_pve_snapshot(a: dict[str, Any]) -> dict[str, Any]:
    vmid, node = pve_vmid(a), pve_node()
    act = str(a.get("action") or "list")
    if act == "list":
        snaps = await pve_call("GET", f"/nodes/{node}/qemu/{vmid}/snapshot")
        return {"vmid": vmid, "snapshots": [{"name": s.get("name"), "time": s.get("snaptime"),
                                             "description": s.get("description")} for s in snaps or []]}
    if act == "create":
        name = str(a.get("name") or "")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{1,39}", name):
            raise ValueError("name: letters, digits, _ and -, starting with a letter, 2 to 40 characters")
        task = await pve_call("POST", f"/nodes/{node}/qemu/{vmid}/snapshot",
                              {"snapname": name, "description": str(a.get("description") or "")[:200]})
        log.info("[admin] pve_snapshot vm %s create %s", vmid, name)
        return {"vmid": vmid, "created": name, "task": task}
    raise ValueError("action: list or create (rollback and delete only by the owner in Proxmox)")


# pve_disk: show a VM disk with the free space of its storage, or make it bigger. Only growing: Proxmox cannot shrink
# a disk, and the tool refuses anything else. The partition and file system inside the VM are grown afterwards
# (for example growpart and resize2fs through pve_exec).
PVE_DISK_OK = re.compile(r"(scsi|virtio|sata|ide)\d{1,2}")


async def admin_pve_disk(a: dict[str, Any]) -> dict[str, Any]:
    vmid, node = pve_vmid(a), pve_node()
    disk = str(a.get("disk") or "scsi0")
    if not PVE_DISK_OK.fullmatch(disk):
        raise ValueError("disk: e.g. scsi0, virtio0, sata0")
    act = str(a.get("action") or "info")
    if act not in ("info", "grow"):
        raise ValueError("action: info or grow (a disk can only grow)")
    cfg = await pve_call("GET", f"/nodes/{node}/qemu/{vmid}/config") or {}
    line = str(cfg.get(disk) or "")
    if not line or "media=cdrom" in line:
        raise ValueError(f"VM {vmid} has no disk {disk}")
    storage = line.split(":", 1)[0]
    m = re.search(r"(?:^|,)size=(\d+(?:\.\d+)?)([KMGT]?)", line)
    unit = {"": 1 / 1073741824, "K": 1 / 1048576, "M": 1 / 1024, "G": 1, "T": 1024}
    size_gb = round(float(m.group(1)) * unit[m.group(2)], 1) if m else None
    st = await pve_call("GET", f"/nodes/{node}/storage/{storage}/status") or {}
    free_gb = round(int(st.get("avail") or 0) / 1073741824, 1)
    info = {"vmid": vmid, "disk": disk, "storage": storage, "size_gb": size_gb, "storage_free_gb": free_gb}
    if act == "info":
        return info
    try:
        gb = int(a.get("grow_gb"))
    except (TypeError, ValueError):
        raise ValueError("grow_gb: whole GB to add, 1 to 200") from None
    if not 1 <= gb <= 200:
        raise ValueError("grow_gb: whole GB to add, 1 to 200")
    if free_gb - gb < 10:
        raise RuntimeError(f"not enough room on {storage}: {free_gb} GB free, at least 10 GB must stay free")
    await pve_call("PUT", f"/nodes/{node}/qemu/{vmid}/resize", {"disk": disk, "size": f"+{gb}G"}, timeout=300)
    log.info("[admin] pve_disk vm %s %s +%d GB", vmid, disk, gb)
    cfg = await pve_call("GET", f"/nodes/{node}/qemu/{vmid}/config") or {}
    return {**info, "grown_gb": gb, "now": str(cfg.get(disk) or ""),
            "next": "grow the partition and file system inside the VM, e.g. growpart /dev/sda 1 && resize2fs /dev/sda1"}


# pve_usb: see the USB devices of the Proxmox host and pass one through to a VM (radio sticks for Home Assistant).
# Proxmox only lets root give a raw host USB device to a VM; other users go through a USB resource mapping
# (Datacenter, Resource Mappings), so attach makes (or reuses) a mapping per vendor:product and adds usbN=mapping=..
PVE_USBID_OK = re.compile(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{4}")


async def admin_pve_tasks(a: dict[str, Any]) -> dict[str, Any]:
    """Read only: the Proxmox task log of the host (who did what: console, start, backup), newest first."""
    node = pve_node()
    q = [f"limit={max(1, min(int(a.get('limit') or 50), 500))}", "source=all"]
    if a.get("vmid"):
        q.append(f"vmid={int(a['vmid'])}")
    if a.get("since"):
        q.append(f"since={int(a['since'])}")
    rows = await pve_call("GET", f"/nodes/{node}/tasks?" + "&".join(q))
    out = []
    for t in rows or []:
        out.append({k: t.get(k) for k in ("starttime", "endtime", "type", "id", "user", "status")})
    return {"node": node, "tasks": out}


async def admin_pve_notify(a: dict[str, Any]) -> dict[str, Any]:
    """Make (or keep) the secret and set up the Proxmox webhook target 'stoeckie-bridge' pointing at this bridge,
    and route the default matcher to it. The secret goes from config.json straight into Proxmox, never shown."""
    cfg = load_config()
    pn = cfg.setdefault("pve_notify", {})
    if not pn.get("token"):
        pn["token"] = secrets.token_urlsafe(32)
        save_config(cfg)
    url = str(a.get("url") or "").strip()
    if not url:
        raise ValueError("url = address of this bridge as Proxmox reaches it, e.g. http://192.168.2.12:8787")
    url = url.rstrip("/") + "/proxmox/notify"
    b64 = lambda x: base64.b64encode(x.encode()).decode()
    body = '{"title": {{ json title }}, "message": {{ json message }}, "severity": {{ json severity }}}'
    data = [("url", url), ("method", "post"),
            ("header", f"name=Content-Type,value={b64('application/json')}"),
            ("header", f"name=Authorization,value={b64('Bearer {{ secrets.token }}')}"),
            ("body", b64(body)), ("secret", f"name=token,value={b64(pn['token'])}"),
            ("comment", "Stoeckie Bridge: notifications to SmartThings (device Proxmox Alerts)")]
    name = "stoeckie-bridge"
    have = {e.get("name") for e in (await pve_call("GET", "/cluster/notifications/endpoints/webhook") or [])}
    if name in have:
        await pve_call("PUT", f"/cluster/notifications/endpoints/webhook/{name}", data)
    else:
        await pve_call("POST", "/cluster/notifications/endpoints/webhook", [("name", name)] + data)
    pve_note_register()
    out: dict[str, Any] = {"target": name, "url": url, "device": PVENOTE_ID}
    if a.get("route", True):
        await pve_call("PUT", "/cluster/notifications/matchers/default-matcher", [("target", name)])
        out["default_matcher"] = [name]
    if a.get("test"):
        await pve_call("POST", f"/cluster/notifications/targets/{name}/test")
        out["test"] = "sent"
    return out


async def admin_pve_usb(a: dict[str, Any]) -> dict[str, Any]:
    node = pve_node()
    act = str(a.get("action") or "list")
    if act == "list":
        devs = await pve_call("GET", f"/nodes/{node}/hardware/usb")
        maps = await pve_call("GET", "/cluster/mapping/usb")
        out = []
        for d in devs or []:
            if str(d.get("class")) == "9":  # hubs
                continue
            out.append({"id": f"{d.get('vendid', '')}:{d.get('prodid', '')}", "vendor": d.get("manufacturer"),
                        "product": d.get("product"), "port": f"{d.get('busnum')}-{d.get('usbpath')}",
                        "speed": d.get("speed")})
        return {"node": node, "devices": out,
                "mappings": [{"id": m.get("id"), "map": m.get("map")} for m in maps or []]}
    vmid = pve_vmid(a)
    usbid = str(a.get("usb") or "").lower()
    if act == "attach":
        if not PVE_USBID_OK.fullmatch(usbid):
            raise ValueError("usb: vendor:product as in the list, e.g. 10c4:ea60")
        maps = await pve_call("GET", "/cluster/mapping/usb") or []
        mid = None
        for m in maps:
            for e in m.get("map") or []:
                if f"node={node}" in str(e) and f"id={usbid}" in str(e):
                    mid = m.get("id")
        if not mid:
            mid = "usb-" + usbid.replace(":", "-")
            await pve_call("POST", "/cluster/mapping/usb",
                           {"id": mid, "map": f"node={node},id={usbid}",
                            "description": str(a.get("description") or "")[:100]})
        cfg = await pve_call("GET", f"/nodes/{node}/qemu/{vmid}/config") or {}
        for k, v in cfg.items():
            if re.fullmatch(r"usb\d+", k) and f"mapping={mid}" in str(v):
                return {"vmid": vmid, "usb": usbid, "mapping": mid, "slot": k, "note": "already attached"}
        slot = next(f"usb{i}" for i in range(0, 14) if f"usb{i}" not in cfg)
        await pve_call("PUT", f"/nodes/{node}/qemu/{vmid}/config", {slot: f"mapping={mid},usb3=1"})
        log.info("[admin] pve_usb vm %s attach %s (%s)", vmid, usbid, slot)
        return {"vmid": vmid, "usb": usbid, "mapping": mid, "slot": slot,
                "note": "attached; a running VM sees it at once (hotplug) or after a stop/start"}
    if act == "detach":
        cfg = await pve_call("GET", f"/nodes/{node}/qemu/{vmid}/config") or {}
        slots = [k for k, v in cfg.items() if re.fullmatch(r"usb\d+", k) and usbid.replace(":", "-") in str(v)]
        for k in slots:
            await pve_call("PUT", f"/nodes/{node}/qemu/{vmid}/config", {"delete": k})
        log.info("[admin] pve_usb vm %s detach %s %s", vmid, usbid, slots)
        return {"vmid": vmid, "usb": usbid, "removed": slots}
    raise ValueError("action: list, attach or detach")



# ha_api: Home Assistant REST API with the long-lived token from the setup page (part Home Assistant).
async def admin_ha_api(a: dict[str, Any]) -> dict[str, Any]:
    hs = load_config().get("hass") or {}
    if not (hs.get("url") and hs.get("token")):
        raise RuntimeError("Home Assistant is not set up (bridge setup page, part Home Assistant)")
    method = str(a.get("method") or "GET").upper()
    path = str(a.get("path") or "")
    if method not in ("GET", "POST", "DELETE") or not path.startswith("/api/"):
        raise ValueError("method GET, POST or DELETE; path starting with /api/")
    body = a.get("body")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
        async with session.request(method, hs["url"] + path, json=body if body is not None else None,
                                   headers={"Authorization": "Bearer " + hs["token"]}) as r:
            text = await r.text()
    log.info("[admin] ha_api %s %s -> %s", method, path.split("?")[0], r.status)
    try:
        data: Any = json.loads(text)
    except ValueError:
        data = text[:5000]
    return {"status": r.status, "data": data}


async def admin_ha_ws(a: dict[str, Any]) -> dict[str, Any]:
    """One Home Assistant websocket command (message = {"type": ..., ...}); for what REST does not offer."""
    hs = load_config().get("hass") or {}
    if not (hs.get("url") and hs.get("token")):
        raise RuntimeError("Home Assistant is not set up (bridge setup page, part Home Assistant)")
    msg = a.get("message")
    if not isinstance(msg, dict) or not msg.get("type"):
        raise ValueError("message: an object with at least type, e.g. {\"type\": \"config_entries/flow/progress\"}")
    url = hs["url"].replace("http://", "ws://").replace("https://", "wss://") + "/api/websocket"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as session:
        async with session.ws_connect(url) as ws:
            await ws.receive_json()
            await ws.send_json({"type": "auth", "access_token": hs["token"]})
            r = await ws.receive_json()
            if r.get("type") != "auth_ok":
                raise PermissionError("Home Assistant refused the token")
            await ws.send_json(dict(msg, id=1))
            while True:
                r = await ws.receive_json()
                if r.get("id") == 1 and r.get("type") == "result":
                    log.info("[admin] ha_ws %s -> %s", msg.get("type"), r.get("success"))
                    return {"success": r.get("success"), "result": r.get("result"), "error": r.get("error")}

# pve_create only adds a new VM (never changes or removes one) from a cloud image in local:import, the way VM 100
# and 101 were made: cloud-init, user david, vendor snippet that installs Docker and the guest agent.
PVE_BRIDGES = ("vmbr0", "vmbr20")
PVE_IMAGE_OK = re.compile(r"local:import/[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.(qcow2|raw|img)")
PVE_SNIPPET_OK = re.compile(r"local:snippets/[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.ya?ml")
PVE_NAME_OK = re.compile(r"[a-z][a-z0-9-]{1,30}")
PVE_IP_OK = re.compile(r"192\.168\.(2|20)\.(\d{1,3})/24")


def pve_num(a: dict[str, Any], key: str, lo: int, hi: int, default: int) -> int:
    try:
        v = int(a.get(key) if a.get(key) is not None else default)
    except (TypeError, ValueError):
        raise ValueError(f"{key}: a number {lo}..{hi}") from None
    if not lo <= v <= hi:
        raise ValueError(f"{key}: {lo}..{hi}")
    return v


def pve_create_params(a: dict[str, Any]) -> dict[str, Any]:
    """Check the input and build the Proxmox create call. Raises ValueError on anything outside the allowed set."""
    vmid = pve_vmid(a)
    name = str(a.get("name") or "")
    if not PVE_NAME_OK.fullmatch(name):
        raise ValueError("name: lowercase letters, digits and -, 2 to 31 characters")
    bridge = str(a.get("bridge") or "")
    if bridge not in PVE_BRIDGES:
        raise ValueError("bridge: " + " or ".join(PVE_BRIDGES))
    ip = str(a.get("ip") or "")
    m = PVE_IP_OK.fullmatch(ip)
    if not m or not 2 <= int(m.group(2)) <= 254:
        raise ValueError("ip: 192.168.2.x/24 (vmbr0) or 192.168.20.x/24 (vmbr20)")
    if (m.group(1) == "20") != (bridge == "vmbr20"):
        raise ValueError("ip does not match the bridge: vmbr0 = 192.168.2.x, vmbr20 = 192.168.20.x")
    image = str(a.get("image") or "")
    if not PVE_IMAGE_OK.fullmatch(image):
        raise ValueError("image: a cloud image in local:import, e.g. local:import/debian-13-genericcloud-amd64.qcow2")
    vendor = str(a.get("vendor") or "local:snippets/docker-vendor.yaml")
    if not PVE_SNIPPET_OK.fullmatch(vendor):
        raise ValueError("vendor: a snippet in local:snippets")
    mem = pve_num(a, "memory_mb", 512, 8192, 1024)
    cores = pve_num(a, "cores", 1, 4, 1)
    disk = pve_num(a, "disk_gb", 4, 64, 10)
    gw = f"192.168.{m.group(1)}.1"
    return {"vmid": vmid, "disk_gb": disk, "data": {
        "vmid": vmid, "name": name, "memory": mem, "cores": cores, "cpu": "host", "ostype": "l26",
        "scsihw": "virtio-scsi-single", "scsi0": f"local-lvm:0,import-from={image},discard=on,iothread=1",
        "ide2": "local-lvm:cloudinit", "boot": "order=scsi0", "serial0": "socket", "vga": "serial0",
        "agent": "enabled=1", "net0": f"virtio,bridge={bridge},firewall=0", "ipconfig0": f"ip={ip},gw={gw}",
        "nameserver": gw, "ciuser": "david", "cicustom": f"vendor={vendor}", "onboot": 1,
        "description": str(a.get("description") or "")[:200]}}


async def pve_task_wait(node: str, upid: str, wait: int = 300) -> str:
    end = time.monotonic() + wait
    while time.monotonic() < end:
        await asyncio.sleep(2)
        s = await pve_call("GET", f"/nodes/{node}/tasks/{upid}/status")
        if (s or {}).get("status") == "stopped":
            return str(s.get("exitstatus") or "")
    return "still running"


async def admin_pve_create(a: dict[str, Any]) -> dict[str, Any]:
    node = pve_node()
    if str(a.get("action") or "") == "options":
        content = await pve_call("GET", f"/nodes/{node}/storage/local/content")
        vms = await pve_call("GET", f"/nodes/{node}/qemu")
        return {"images": sorted(c["volid"] for c in content or [] if c.get("content") == "import"),
                "snippets": sorted(c["volid"] for c in content or [] if c.get("content") == "snippets"),
                "vmids_in_use": sorted(int(v["vmid"]) for v in vms or []), "bridges": list(PVE_BRIDGES)}
    p = pve_create_params(a)
    vmid = p["vmid"]
    vms = await pve_call("GET", f"/nodes/{node}/qemu")
    if any(int(v.get("vmid", 0)) == vmid for v in vms or []):
        raise ValueError(f"VM {vmid} already exists; pve_create only makes new VMs")
    log.info("[admin] pve_create vm %s %s", vmid, p["data"]["name"])
    upid = await pve_call("POST", f"/nodes/{node}/qemu", p["data"], timeout=120)
    status = await pve_task_wait(node, str(upid))
    if status != "OK":
        return {"vmid": vmid, "created": False, "task": upid, "status": status}
    await pve_call("PUT", f"/nodes/{node}/qemu/{vmid}/resize", {"disk": "scsi0", "size": f"{p['disk_gb']}G"})
    started = None
    if a.get("start", True):
        started = await pve_call("POST", f"/nodes/{node}/qemu/{vmid}/status/start")
    return {"vmid": vmid, "created": True, "name": p["data"]["name"], "ip": p["data"]["ipconfig0"],
            "disk_gb": p["disk_gb"], "started": bool(started),
            "note": "cloud-init installs Docker and the guest agent on first boot (a few minutes)"}


ADMIN_TOOLS = [
    {"name": "admin_hubs", "description": "Admin: the SmartThings hubs of this home (name, id, local IP, firmware) and "
     "the Edge drivers installed on each (name, packageKey, version, driverId).", "inputSchema": _OBJ},
    {"name": "hub_log", "description": "Admin: read the live log of a hub for some seconds (like 'smartthings "
     "edge:drivers:logcat'). hub = name or IP. Optional: driver (part of the driver name), match (regex on the "
     "line), level (trace..error), seconds (5..600, default 60), limit (lines, default 500). Secrets are masked.",
     "inputSchema": {"type": "object", "properties": {"hub": {"type": "string"}, "driver": {"type": "string"},
                     "match": {"type": "string"}, "level": {"type": "string"}, "seconds": {"type": "number"},
                     "limit": {"type": "number"}}, "required": ["hub"]}},
    {"name": "driver_deploy", "description": "Admin: build an Edge driver from a GitHub commit (repo "
     "smartthings-..., ref = commit id, optional path of the driver folder) and install it on every hub of this "
     "home that has that driver. To install it on (more) hubs: hubs = hub names, comma separated; for a driver that "
     "is not installed yet also channel = id of a driver channel this home already uses. Returns the new version.",
     "inputSchema": {"type": "object", "properties": {"repo": {"type": "string"}, "ref": {"type": "string"},
                     "path": {"type": "string"}, "hubs": {"type": "string"}, "channel": {"type": "string"}},
                     "required": ["repo", "ref"]}},
    {"name": "bridge_log", "description": "Admin: the last lines of the bridge log (lines, default 200; match = "
     "regex filter). Secrets are masked.", "inputSchema": {"type": "object", "properties": {
         "lines": {"type": "number"}, "match": {"type": "string"}}}},
    {"name": "bridge_update", "description": "Admin: update this bridge to bridge/stoeckie_bridge.py of a commit of "
     "smartthings-stoeckie-bridge (ref = commit id). Checked first; restarts the bridge; the old version comes back "
     "if the new one does not start. When the commit needs other Python packages (they must exist on PyPI) the "
     "update waits for the owner's approval on the setup page (needs_approval).", "inputSchema": {"type": "object", "properties": {"ref": {"type": "string"}},
                                                       "required": ["ref"]}},
    {"name": "capability_put", "description": "Admin: create or update a custom capability of this home's own "
     "namespace from a GitHub commit (repo smartthings-..., ref = commit id, name = capability name without "
     "namespace, optional path, default 'capabilities'). Uses <name>.json (definition), <name>-pres.json "
     "(presentation) and <name>-<language>.json (translations).",
     "inputSchema": {"type": "object", "properties": {"repo": {"type": "string"}, "ref": {"type": "string"},
                     "name": {"type": "string"}, "path": {"type": "string"}, "namespace": {"type": "string"}},
                     "required": ["repo", "ref", "name"]}},
    {"name": "st_export", "description": "Admin, read only: write every SmartThings routine (app and API), scene, "
     "room, mode and device with its status to data/st_export.json.gz (for rebuilding them in Home Assistant).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "st_get", "description": "Admin, read only: GET a SmartThings API path that explains how the app shows "
     "a device: /devices/<id>, /devices/<id>/status, /devices/<id>/health, /devices/<id>/presentation, "
     "/presentation?presentationId=..&manufacturerName=.., /presentation/deviceconfig?.., "
     "/capabilities/<namespace.name>/<version>[/presentation|/i18n/<tag>], /deviceprofiles/<id>.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "device_rename", "description": "Admin: give a device another name in SmartThings and/or put it in "
     "another room (device = name or id, name = the new name, room = name of an existing room; one of the two is "
     "enough). Routines and the device itself stay as they are.",
     "inputSchema": {"type": "object", "properties": {"device": {"type": "string"}, "name": {"type": "string"},
                     "room": {"type": "string"}}, "required": ["device"]}},
    {"name": "device_delete", "description": "Admin: delete a device from SmartThings. Only after the owner confirmed "
     "this device in the chat. id = the exact device id, name = its current name (both must match). Hubs are refused.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                     "required": ["id", "name"]}},
    {"name": "driver_remove", "description": "Admin: uninstall an Edge driver from one hub (hub = name or id, "
     "driver = name or driverId). Refused while a device on that hub still uses it. Only after the owner agreed.",
     "inputSchema": {"type": "object", "properties": {"hub": {"type": "string"}, "driver": {"type": "string"}},
                     "required": ["hub", "driver"]}},
    {"name": "pve_vms", "description": "Admin: Proxmox host Stoeck: node status and every VM (vmid, name, status, "
     "cpu, memory, uptime).", "inputSchema": _OBJ},
    {"name": "pve_exec", "description": "Admin: run a bash command inside a Proxmox VM through the QEMU guest agent "
     "(as root in that VM; vmid, command, timeout seconds 5..600, default 120). Returns exit code and output. "
     "Not on the Proxmox host itself.", "inputSchema": {"type": "object", "properties": {
         "vmid": {"type": "number"}, "command": {"type": "string"}, "timeout": {"type": "number"}},
         "required": ["vmid", "command"]}},
    {"name": "pve_power", "description": "Admin: start, shutdown, reboot or stop (hard) a Proxmox VM (vmid, action).",
     "inputSchema": {"type": "object", "properties": {"vmid": {"type": "number"}, "action": {"type": "string"}},
                     "required": ["vmid", "action"]}},
    {"name": "ha_api", "description": "Admin: call the local Home Assistant REST API (method GET|POST|DELETE, path "
     "starting with /api/, optional JSON body), e.g. /api/config/config_entries/flow to set up an integration.",
     "inputSchema": {"type": "object", "properties": {"method": {"type": "string"}, "path": {"type": "string"},
                     "body": {}}, "required": ["path"]}},
    {"name": "ha_ws", "description": "Admin: one Home Assistant websocket command (message = object with type, "
     "e.g. config_entries/flow/progress, config/device_registry/list, zwave_js/network_status).",
     "inputSchema": {"type": "object", "properties": {"message": {"type": "object"}}, "required": ["message"]}},
    {"name": "pve_tasks", "description": "Admin, read only: the Proxmox task log of the host (type, VM, user, "
     "start and end time, status), newest first; optional vmid, limit, since (unix time). Shows who opened a console.",
     "inputSchema": {"type": "object", "properties": {"vmid": {"type": "number"}, "limit": {"type": "number"},
                     "since": {"type": "number"}}}},
    {"name": "pve_notify", "description": "Admin: set up Proxmox notifications to this bridge (webhook target "
     "stoeckie-bridge, secret made here and never shown) -> device Proxmox Alerts with a button per severity; url = "
     "this bridge as Proxmox reaches it (http://IP:port); route (default true) points the default matcher at it; "
     "test sends a test notification.",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}, "route": {"type": "boolean"},
                     "test": {"type": "boolean"}}, "required": ["url"]}},
    {"name": "pve_usb", "description": "Admin: USB devices of the Proxmox host (action list, with the USB resource "
     "mappings), or pass one through to a VM (action attach, vmid, usb = vendor:product from the list, optional "
     "description) or take it off (action detach). Uses a Proxmox USB resource mapping per device.",
     "inputSchema": {"type": "object", "properties": {"action": {"type": "string"}, "vmid": {"type": "number"},
                     "usb": {"type": "string"}, "description": {"type": "string"}}}},
    {"name": "pve_disk", "description": "Admin: a VM disk with the free space of its storage (action info, default), "
     "or make it bigger (action grow, grow_gb 1..200; at least 10 GB must stay free on the storage). Disks only "
     "grow, never shrink. Afterwards grow the partition and file system inside the VM with pve_exec.",
     "inputSchema": {"type": "object", "properties": {"vmid": {"type": "number"}, "disk": {"type": "string"},
                     "action": {"type": "string"}, "grow_gb": {"type": "number"}}, "required": ["vmid"]}},
    {"name": "pve_snapshot", "description": "Admin: list the snapshots of a Proxmox VM, or create one before a "
     "change (vmid, action list|create, name, description). Rollback and delete are left to the owner.",
     "inputSchema": {"type": "object", "properties": {"vmid": {"type": "number"}, "action": {"type": "string"},
                     "name": {"type": "string"}, "description": {"type": "string"}}, "required": ["vmid"]}},
    {"name": "alexa_routines", "description": "Admin: the Alexa routines of the Echo account (Amazon's own routine "
     "API, as the Alexa app uses it). Without id: name, id, on/off, triggers and number of actions of each "
     "(text = only routines with it in the name). With id: the full routine JSON (to copy or change with "
     "alexa_routine_put). With endpoints (text, may be empty): Alexa's devices with their endpoint id. With path: "
     "a read only GET of that path under /api/behaviors/, /api/phoenix/group (the Alexa groups) or /api/notifications "
     "(alarms, timers, reminders).",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "text": {"type": "string"},
                                                     "endpoints": {"type": "string"}, "path": {"type": "string"}}}},
    {"name": "alexa_routine_put", "description": "Admin: create an Alexa routine (rule = routine JSON in the format "
     "alexa_routines returns, without automationId) or replace one (with automationId). Only for routines the owner "
     "asked for in the chat. Returns Amazon's answer.",
     "inputSchema": {"type": "object", "properties": {"rule": {"type": "object"}}, "required": ["rule"]}},
    {"name": "alexa_devices_remove", "description": "Admin: remove smart home devices from Alexa that come from one "
     "maker or skill (maker = exact manufacturer name, as alexa_routines endpoints shows; names = optional list of "
     "device names to limit it). Echo devices are never removed. Dry run unless apply = true. Only when the owner "
     "asked for it in the chat.",
     "inputSchema": {"type": "object", "properties": {"maker": {"type": "string"}, "names": {"type": "array",
                     "items": {"type": "string"}}, "apply": {"type": "boolean"}}, "required": ["maker"]}},
    {"name": "alexa_alarm", "description": "Admin: alarms of the Echos through Amazon's API, silent (no Echo speaks). "
     "action = list (default), create (echo, time HH:MM, optional date YYYY-MM-DD), off or delete (id from list). echo = "
     "the exact name of the Echo. Only on the Echo the owner named in the chat.",
     "inputSchema": {"type": "object", "properties": {"action": {"type": "string"}, "echo": {"type": "string"},
                                                      "time": {"type": "string"}, "date": {"type": "string"},
                                                      "id": {"type": "string"}}}},
    {"name": "alexa_group_delete", "description": "Admin: delete an Alexa group that has no members (groupId as in "
     "alexa_routines path /api/phoenix/group). A group with members is refused; devices are never removed. Only for "
     "groups the owner asked to remove in the chat.",
     "inputSchema": {"type": "object", "properties": {"groupId": {"type": "string"}}, "required": ["groupId"]}},
    {"name": "alexa_group_put", "description": "Admin: change the members of an existing Alexa group (group = the "
     "group JSON as alexa_routines path /api/phoenix/group returns it, with groupId and the new applianceIds). Only "
     "for groups the owner asked to change in the chat.",
     "inputSchema": {"type": "object", "properties": {"group": {"type": "object"}}, "required": ["group"]}},
    {"name": "device_preferences", "description": "Admin: the settings of a device (device = name or id), or change "
     "some with values = {name: value}. Not for codes, keys or passwords.",
     "inputSchema": {"type": "object", "properties": {"device": {"type": "string"}, "values": {"type": "object"}},
                     "required": ["device"]}},
    {"name": "virtual_switch_create", "description": "Admin: make a new virtual switch in SmartThings (name, room = "
     "an existing room). It shows up in Alexa through the SmartThings skill, so an Alexa routine can switch it.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}, "room": {"type": "string"}},
                     "required": ["name"]}},
    {"name": "pve_create", "description": "Admin: make a NEW Proxmox VM from a cloud image in local:import "
     "(cloud-init, user david, vendor snippet with Docker and guest agent, starts on boot). action options = list "
     "images, snippets and VM ids in use. Otherwise: vmid (unused), name, bridge vmbr0 (IoT, ip 192.168.2.x/24) or "
     "vmbr20 (DMZ, ip 192.168.20.x/24), ip, image, memory_mb 512..8192 (1024), cores 1..4 (1), disk_gb 4..64 (10), "
     "optional vendor, description, start (true). Never changes or removes an existing VM.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string"}, "vmid": {"type": "number"}, "name": {"type": "string"},
         "bridge": {"type": "string"}, "ip": {"type": "string"}, "image": {"type": "string"},
         "memory_mb": {"type": "number"}, "cores": {"type": "number"}, "disk_gb": {"type": "number"},
         "vendor": {"type": "string"}, "description": {"type": "string"}, "start": {"type": "boolean"}}}},
]
ADMIN_NAMES = {t["name"] for t in ADMIN_TOOLS}
BRIDGE_TOOL = {"name": "bridge_tool", "description": "Any tool of this bridge by name, also one that a bridge "
               "update added after this connector was connected (Claude keeps the tool list until you connect again). "
               "tool = help (default) lists every tool with its arguments and the bridge version; otherwise tool = the "
               "name and args = its arguments. Same rights and checks as calling the tool itself.",
               "inputSchema": {"type": "object", "properties": {"tool": {"type": "string"}, "args": {"type": "object"}}}}


async def admin_tool(name: str, a: dict) -> Any:
    if not admin_enabled():
        raise RuntimeError("admin tools are off (bridge setup page, Claude part)")
    log.info("[admin] %s %s", name, admin_mask(json.dumps({k: v for k, v in a.items()}, ensure_ascii=False))[:300])
    if name == "admin_hubs":
        hubs = await admin_hubs(True)
        for h in hubs:
            try:
                h["drivers"] = await admin_installed(h)
            except Exception as ex:  # noqa: BLE001
                h["drivers_error"] = str(ex)[:200]
        return {"hubs": hubs}
    if name == "hub_log":
        return await admin_hub_log(a)
    if name == "driver_deploy":
        return await admin_deploy(a)
    if name == "bridge_log":
        return admin_bridge_log(a)
    if name == "bridge_update":
        return await admin_bridge_update(a)
    if name == "capability_put":
        return await admin_capability(a)
    if name == "st_get":
        return await admin_st_get(a)
    if name == "st_export":
        return await admin_st_export(a)
    if name == "device_rename":
        return await admin_device_rename(a)
    if name == "device_delete":
        return await admin_device_delete(a)
    if name == "driver_remove":
        return await admin_driver_remove(a)
    if name == "pve_vms":
        return await admin_pve_vms(a)
    if name == "pve_exec":
        return await admin_pve_exec(a)
    if name == "pve_power":
        return await admin_pve_power(a)
    if name == "pve_snapshot":
        return await admin_pve_snapshot(a)
    if name == "pve_disk":
        return await admin_pve_disk(a)
    if name == "pve_usb":
        return await admin_pve_usb(a)
    if name == "pve_tasks":
        return await admin_pve_tasks(a)
    if name == "pve_notify":
        return await admin_pve_notify(a)
    if name == "ha_api":
        return await admin_ha_api(a)
    if name == "ha_ws":
        return await admin_ha_ws(a)
    if name == "pve_create":
        return await admin_pve_create(a)
    if name == "alexa_routines":
        return await admin_alexa_routines(a)
    if name == "alexa_routine_put":
        return await admin_alexa_routine_put(a)
    if name == "alexa_devices_remove":
        return await admin_alexa_devices_remove(a)
    if name == "alexa_alarm":
        return await admin_alexa_alarm(a)
    if name == "alexa_group_delete":
        return await admin_alexa_group_delete(a)
    if name == "alexa_group_put":
        return await admin_alexa_group_put(a)
    if name == "virtual_switch_create":
        return await admin_virtual_switch(a)
    if name == "device_preferences":
        return await admin_device_preferences(a)
    raise ValueError(name)


async def claude_rpc(m: dict) -> dict | None:
    mid, method, params = m.get("id"), m.get("method"), m.get("params") or {}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": params.get("protocolVersion") or "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "stoeckie-smartthings", "title": "Stoeckie Bridge", "version": VERSION, "icons": [
                {"src": "data:image/png;base64," + base64.b64encode(ICON_PNG).decode(), "mimeType": "image/png",
                 "sizes": ["192x192"]},
                {"src": "data:image/svg+xml;base64," + base64.b64encode(ICON_SVG).decode(), "mimeType": "image/svg+xml",
                 "sizes": ["any"]}]},
            "instructions": "SmartThings home control. Find devices with list_devices or get_many before sending "
                            "commands. Device names are matched loosely; when several match, ask which one."}}
    if method is None or str(method).startswith("notifications/"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        # the admin tools are always listed (Claude keeps the list until the connector is connected again); when
        # they are switched off on the setup page a call answers that they are off
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": CLAUDE_TOOLS + ADMIN_TOOLS + [BRIDGE_TOOL]}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == BRIDGE_TOOL["name"]:
            # one tool that never changes: Claude keeps the tool list of a connector until it is connected again, so
            # a tool (or an argument) that a bridge update added is reached through this one
            name = str(args.get("tool") or "help")
            args = args.get("args") if isinstance(args.get("args"), dict) else {}
            if name == "help":
                txt = json.dumps({"version": VERSION, "tools": CLAUDE_TOOLS + ADMIN_TOOLS}, ensure_ascii=False)
                return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": txt}]}}
        admin = name in ADMIN_NAMES
        if name not in {t["name"] for t in CLAUDE_TOOLS} and not admin:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {name}"}}
        try:
            r = await (admin_tool if admin else st_tool)(name, args)
            return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": json.dumps(r, ensure_ascii=False)}]}}
        except Exception as ex:  # noqa: BLE001
            log.info("[claude] tool %s failed: %s", name, str(ex)[:160])
            return {"jsonrpc": "2.0", "id": mid, "result": {"isError": True, "content": [{"type": "text", "text": str(ex)}]}}
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}


# The icon of the connector (a house on a bridge): served at /favicon.* and named in serverInfo, so Claude shows it.
ICON_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAMAAAADACAYAAABS3GwHAAAABmJLR0QA/wD/AP+gvaeTAAAWRklEQVR4nO3deXQUVdoH4N+t6k7SSUhCWAJZOxCyEHaVcUCBIKgoyo4LkiAIioiKAuJsrjiyyMAoOC5gDIhIHJFxBpwRaBgRvwEJA0yAQMgKgRgDIfvSXff7A0G2QLq6lu7q9zmHwyFJ3fuecN+uW3U3BjcQM3FHLGdSMmNIAOcJnAkJDDwUQACAEACBAMx6x0mc0gSgGkAFgBowlEPiR8FYDsCPMMayC9JTCvQOkulRaWTq1ggThCFgbLAEnsKAKD3iIHpjRZxxGzjfxkX7luJVd5ZoHoFWFUWO22URAhqHM85TAQwDIGpVN/EEXALY9xw8w8devy73k3sqtahV9QSImbgjiQvSXAY8AMCidn3ECFgtIH3GGFtYkJ5yRNWa1Co4NnVLDwnCbDD2MH3aE3m4BLBNEmOvFqcP2qNGDYonQMwj/+4I0f4WwB7U6xmDGA4H8AljmFOQnnJayYKVa6AvvyxE5w94jIEtBBCsWLmE/OIc53ipqK7sHWSOdyhRoCIJED15SyfBIa7jwC1KlEfI9XCw3UxiDxauHpjvalmCqwVYJ9lGMof4AzV+ohUG3hcC/2902rbxrpcl1yCbKSaaLwFjM10NghCZOAeWFdWWzZbbJZKVAHEzN/k2VVrWABgr53pClMQZNko1vg+dyOxX5+y1TieAdZItROJsIwMf4Oy1hKiGYYfoYx+R9/7Qc85d5gTrJFsI57AB6OV0gISob5/oa09xJgla/BAcOW6XReJsIzV+4sZ6OxpMm8OnfeXf0gtalgDj1ouipXENdXuIB/i1T0PgOgyymVrywy1KgBhL2z+B8dEuh0aIBjhwX3QMFrXkZ2/4DBCdahvLGDIViYwQLTE+pjB98BfX/ZHrfTN2ytYYyS5m4fziFEI8TQUkoc/1Royb7wKNWy9yu5BJjZ94sBAI0lqMW9/sbORmEyDa0u4pmt5ADODWGP92TzT3zWt2gayTbB04x+Gf1+MS4uFYJRxCYuGaAaeu/M417wCc8yXU+Ilx8CAmSm9e6ztX3QGsk2y9OEcWLWYhBsMF7uiVnzHkwKVfvOoOwDl+R42fGBCTmPjiVV+89B/WSbZEznk2wFxeJ0CIG3IIIk/OXzU458IXLmvoEscL1PiJgYmSXZh76Rcu3gHiJmwKajL5nwJ4iycSEeKBavxEc8ecVbdV4dI7QJPZbyw1fu0wxvHCgG/x0mAbBMb1DsebBNQ5Gkdd+McvM+Y4m6hXRN7GLEpYPOxrjEg8v+dTa0s95nx9F5oc1PvUAgObCCADF7pAERNskSYTL6T+v/r8zU1Ycf/fMSj28ukpu4qiMG3jCFQ3+OgWm/fgEhymyMI1A04JAGA2Ywg1fvW19a/FZw+uv6rxA0C/6GJ8Oj4Tbf1rdYnNuzABomMwLj4DcJaid0hGFxV8DpkPfYbuYaXN/kz3sFJsmPApYluf1TQ2L5WCCwnAOR+odzRG5kzDbkmiEAVwDAEAFjNxRywEKU/veIyqX3Qx3h+xEYG+jU5dV9tkxpN/G47t+bGqxebtBJNkFTiTkvUOxKhGJh3Gx2P+6nTjx88Pyx+M3HjxTRFRntQkdhUYQ6LegRjR5Jv2Yck9m2EWJdllmEUJS+/djOl9VdkZ3OsxhkQTgAS9AzESxjjm3r5TsUZ7YcCsfWA1XrMNgsRpnqJSJMYTTGDoAhqIVMSVA1xKerTPPhowUxjjiBfA0VbvQIxAiz67K88U5FpYGwEcgXqH4emuN8ClNBowUxJvJYCxVnqH4cn0eG9PA2aKaSX8fAg1kUHPhkgDZopoJQCcZl/J4A5dES27XgblS68TZHCnh1EaMHMNJYCTlBjgUhoNmMnXoi2kifIDXEqjATN5KAFaQM0BLqXRgJlz6Dd0A57Yx3anZxR3RwlwHZ78lsUd3lJ5AkqAZhjhPTsNmN0YJcA1GKnhGCGR1UQJcAUjdh08uSunNkqASxj54dETH+a1QAnwM3cc4FIaDZhdjcWk2Wg5TAsVzF6idwgtYl38nN4heAy6AxCvRglAvBolAPFqlADEq1ECEK9Gs0E14uybGU954+Tp6A5AvBolAPFqlADEq1ECEK9GCUC8GiVAC4mC5ywyN5vov7Wl6Dd1A13CAzA/LR573+6ndygttmfZrzE/LR5x4XTs843QOEAzbokPxhP3RGNwzzZgnvPhDwAICTBjQko4JqSE44dj5/CXfxRh6/5ycJr3exVKgEuYTQLG9g/D5Lsi0SU8QO9wFHFzl2B8+Gx3HD1Zg1X/OoG/fleKJrtx1zw4ixLg/FE5uOfmdpg7rhNi2lv0DkcV8REBePPRBDx9fwze+aoI63aUQKI7AiVA/66tMW98J3S3escu8eFt/PDGpHikDYnAgsw8bNtfrndIuvLaBEiIDMBvH+iMAd1D9Q5FFwmRAVg1qzv+ffAM5n92HDknavQOSRdelwAmkWHq3VF4bpSVXhcCGNA9FP26tsYHXxfjTxsK0OhlzwdelQA3xQXjzcnxhnnAVYpJZJh+bzSG3dwOL6bn4PvDFXqHpBmvWBQfaDHhhbGxmDA4HIJG7zQb7RKOnqxBwek65JfWoeDnP9X1dtQ2OFBZa0dNvQMAEOAnIsjfBH9fEYF+JljDLIjtYDn/d5g/ukT4w0eju5XEOdZsK8GCzLyL8RmZ4ROgT1wQ3p7eFRFt/FStp7bBgazcSuzOqcD/5ZzD/rxKNDQp053wNQvo1TkItyaE4Jb4YPSJC4K/r6hI2c05WV6Pp1Ycwr7jlarWozfDJgBjwKNDI/Hi+E6q9fUbmiTszD6LTXvKsPmHMtQ2aPOJ6WsWcHtya9zTtz3u6tMWAX7qJIPdwfHOV4X488YCw74yNWQCtA40462piRjcs40q5X936Cw++/cpbNlXrlmjb46/r4ghvdvggQEd0b9ra1Xq2Prfcsz+8AjOVjepUr6eDJcAPTsF4Z3pXRHVTtkuT5Ndwle7y/D+5mIcKa5WtGyldOrgj4l3hOOhgeHw81H2rnfqTAOe/ssh7Dl6TtFy9WaoBHh4UDhendgFJlG5B92aegdW/usEMracxE+VnrFnaNsgH6QNicDkOyMV7R7ZHRx/WH0Ma7eXKFam3gyRAIwBz4yw4tmRVtXrWvplAZZ+WaB6PXI8O1Kb38FH35zAa2tzDfFc4PHjAP6+IpY+noQ7+7TVOxSv8ejQSMSG+WPGimyPf1Xq0UOh7UN8sG5eL8Ua/7kauyLluDOlHmQH9QjF57/tjY6hvoqUpxePTYD4iABs/MNN6BHr+iQ2u4Njxd+LsHrbSUVic2ef2Erw7j+KYHe43n9JigrEF7/rg/gIzx1Z98gESI4JxLp5vRT59DlcXI3Rr2dh4ed5ijQKd2d3cCzIzMPwl/dif36Vy+V1DPVF5m96o6cCH0R68LgE6BHbCmvm9ERoK7NL5XB+/mHuvpf34oACDcHTHCmuxpjXs7D0ywJILi4VCw4wYfWcnugTF6RYfFrxqAToGx+MtXN7onWga43/TFUTpiw9iFc+yfWKT/3m2B0cS78sQOriAy6/4g3yN2HNnJ7ol6TOYJxaPCYBbk0MwUfP9UCgxbUXV/vzKnH/K3u9fiHIpXZmn8V9L+/FbhcHufx9Rayc1Q23d/OcNRYekQADu4ciY3YPlwd1Pvi6GGPm78OJn+oVi80oTp1pwMML/osPvi52qRyLj4gPn+nmMQuN3D4BencOwrtPJbs0Hdju4Pj96mOYv+64V3d5bsTu4Ji/7jjmrsxx6ffkaxbw/sxu6BsfrGh8anDrBEiMCkT6cz1cmvpbU+/AY8sOYvVW47/iVMr6b08h7a0DqKyVPy7i5yNg5azu6Bbj3m+H3DYBrGEWrJ7dA8EB8vv8xWX1GPlqFrYfOKNobN7gu0Nncf8re5FfWie7jFYWEzJm90Dnju67QZdbJkDHUF+sndsT7YJ9ZJdxsKAKI1/LwrES71zsrYSC0jqMnb8PBwvkvyYObWVGxuwebjti7HYJENrKjDVzeiLchRVce3PP4eEF+1HuIbM33Vl5ZSMmLNyPrFz5K8Mi2vhh9WzXx27U4FYJYDYJWDEj2aVb5u6cCqQuPoCqOuPP69FKZa0djyzaj53ZZ2WXERfuj/ef7qbZ2uaWcptoGAMWTE7ArYkhssvYcfAMUt864PEzFN1RbYMDk/90EN/s+0l2GTd3CcaSqYlutdeq2yTAjOExGN0vTPb132T9hKnL/of6Ru/a10ZLjXYJM5YfwjdZ8pNg+K/a48nhMYrG5Qq3SIC7b2qH50bLX8ixM/ssZqw45HWbOumh0S5h+vJsl96szR4di/t+1V7RuOTSPQG6xbTCkmmJsvfr2Xe8Eo+//T9q/BqyOzimv5Mte+oEY8CiKYno1Vn/yXO6JkCH1r5YOaub7IGuw8XVSKM+vy7qGh2Yuuyg7A0C/HwEvDczGR1a6/t6VLcEMIkMb0/virAQeb+AgtI6pC52bbSSuOZcjR0TFh1A3ulaWdeHhfji3aeSdd2jVbc1wS+O74xbXJgrYg2zYM+yq48tcudF655OjUX3vTsHYd64Tnjt01xFy20pXVJvaJ+2mHxnpB5VEzc0+c5I3HNLO13q1jwBrGEW2e+COR1y5fbk/B9deCjWY86Qpgng5yNg+ZPJaCVzUct3h7xn225PtUvm1uoBfiKWz0iGxUfdTX+vpGkCvJ4aj+SYQFnXfr7zNH44Zqxt+Yxoz9FzsneOS4wMwB8fjVc8puvRLAHG9O+Asbd1kHXtf45U4MX0o4rHRNTx0ppc7M6RdycY+eswjHJhRoCzNEmAyLZ+eOWROFnXlpTXY/rybDra04M02SU88U42SsrlLT19dWIX1c9zuED1BBAYsPixRFmL2e0OjpnvHsaZKuNty210Z6qaMH25vOkprSwmLH08CaKg/qw51RPgiXujZc/wfHVtLvbmUr/fU+3Pq8Qb647LuvaW+GBMGxaleExXUjUBkmMCMUvmwMnf//MjMmgdr8dL33ISG3aVyrr2+dGxqu84p1oC+JoFLJmaJGuYO/90LebRQ69h/C7jqKylqSaR4a2pSYof9nEp1Ur+zQOdkRDp/KapNfUOTPtzNqppRZdh1NQ7MGP5IVnHScWF+2Pe+M6qxAW1EuBXiSFIvSNC1rUvrTlGC9kN6OjJGry8Rt58n7Q7ItA3Qf5KwetRPAF8TALmp8bLmurwz70/4fOdp5UOibiJ9d+ewj/2lDl9HWPAgkfjVekKKV7irFFWxIU7P6ejtKIB8z7KUToc4mZ+n3EUP1Y4v1tHbAd/PH2/8sc/KZoASVGBmHq386+uOAfmrTpqyGM4yeXOVDXh+Q8OQ868xmnDohTfaU6xBDCJDAunJMg6oTF9ywnYDtBuzd7i2+yzsl5xm0SGRY/Ja2PNUSwBpt4dhe5W57Mzt6QWCzLzlAqDeIg3PjuOnBPOv+xIigrEFAXXkiiSANYwC54Z4Xz/zO7gePa9w7SViRdqaJIw+8MjsnahnjUqFtYwiyJxKJIA89PkPaH/ZVMR/lfofccTkfMOFlThvU1FTl/n5yPg9VRlpk27nADD+7ZH/67OH4uTf7oWb/+t0NXqiYdbtrEQuSXOL6q/Lbm1IssoXUoAi4+IFx/o5PR1Eud4YVUOGpqo6+PtGu0S5q46Iuugvt8/FOfS2RFwNQGeui9a1rztNdtKXD6PihhHVm4l1tpOOX1dx1BfPDk82qW6ZSeANcyCx2S88y+taMCiz/PlVksM6s3MPJw60+D0dY8Pi0JsB/mL6VlMmk3WVgsfP98DAz3kIDRibN9ln8GERQdkXSvrDjDutg7U+Inb6J8cinEy15s7nQCBfibMn6Ttyn1CbmT+pHhZ2+04nQCLpiS43SkfhPiYBCycnOD0dU63ZOr6EHclp206nQD+Lp7WToha5LRN6ssQw5DzOtPpBKilwyiIm6qT0TadToAdB+nUdeKe5LRNpxNgzsoc1NMcHuJm6pskzFnp/JJapxOgut6OMa/voyQgbqO+ScKY1/ehut75rXRkPQRnF1bh5pm7sHlPGT0TEN3U1juweU8Zbp65C9ky15XIngtEiBHQa1Di1SgBiFejBCBejRKAeDVKAOLVKAGIV6MEIF6NEoB4NUoA4tUoAYhXowQgXk0AmPPHdRBiDA0mANUANFvpHt4uCFFhQTCJdPMhv7A7JBSXVqKkrFLLaqtM4LwKTP0E8PUxYXRKEuKi2qhdFfFgucXl+MJ2GA2NmhyTWyWAoVqLmkYNosZPbiwuqg1GDUrSqDZWJYDhJ7WriWgfhC7R1PhJy3SJboOI9kEa1MTLBUj8qNrVRIUFq10FMRgt2gwHcgQwRofzEq8kMOQInEP1BCgupcMwiHO0aDNcYjkC40K22hWd/LESx4roHGDSMseKynHyR/Vfh4poyhYKVw/MB4fqp9Vt2H4YucWUBOT6covLsWH7YfUr4ijMyxhaZAIALmA740hTs76GRjs+/efBiwNhARYfNasjHqamrlHbgTCGLQBgAgBBgo0zdRPggpIyzUf7CLka49twYTKcHdIWgNNWb8RbOBjYLwlwIuOOkwDboXdUhGiBAdsK0lNO49Lp0Axsta5REaIRif3S1i8mQE0tzwRQo1tUhGijpq6Gb7jwj4sJUJaZUg3w9bqFRYg21p1v6+ddNimfMbaQHoaJgTlE7lh46RcuS4CC9JQjDOyvmodFiCb4+ryMIZdN/rxqWRYT+XyZ540R4s64g4l/vPKLVyVA/qrB+wGs1SwsQjTAgY9PpA88eOXXr7kwVzA7ngdQoUlkhKjvrFlqfOFa37hmAuR/OKSUM/YH1cMiRAMM7LfHV9/147W+1+zWDEU1P67gYLtVjYwQ9X1fELv9vea+ya53ZafUb6IdzLwP4Jptm0KIgiogCX0KVw/Mb+4Hrrs5T17G0CLOMIneChEPxMHZ5Os1frRka8Si9EFfcWCZoqERor4lhRmDNtzoh1q0PVtRbdlsAJ8rEhYhKuMMGwtry6751udKLdufMHO8I7C2bAJwfhUNIW5suwA8iMzxLTrB/boPwVfqNO2bYEeDyQagt+zwCFENyxJ9mwbnvT+0xVtKOJUAANBunC0wwB9fcGCo0/ERohaGHaKPfYQzjR9yzgcoy0ypNgXV3ceATGevJUQlXzpqfIc52/gh5w5w0bj1YrR/u8UMeMalcgiRjwNYUlhb9kJL+/xXcrnhWlO3jeBMWEWDZURj5zhjU4vSB7nUE1Hkk9s6yWblHJ8CuFWJ8gi5ge8Fk/RQ/so7XN7QTZFjWgrSUwoKY3f05+BpAGj7N6KWCs7xbGFt2e1KNH6o0XePfWxLmNQoLAJjj9CzAVEI5wwZZkfj3OZmdcqlWgONmmjrJjA+F4w9dGEHOkKcwyWAbYIgvVT40R1ZatSg+id07ORtCZJdmAvGHwAQoHZ9xBBqAKwTuWPhlWt4laZZFyVy3C6LENA4nHGeCuBuuiuQy3EJYN9z8AyL6PNpzqrbqrSoVZc+unWSrYMkYQgDSwHjgwFY9YiD6C4fwDYANsaw9cJ2hVpyi4fU2ClbY6QmsSsgJXGBxTOOBICFAggEEHL+b077qXsU1vjzGdQV5//m5ZzhqMBZDuc4IqIpOy9jaJHeUf4/Cwt69J1EFlYAAAAASUVORK5CYII=")
ICON_ICO = base64.b64decode(
    "AAABAAQAEBAAAAEAIABoBAAARgAAACAgAAABACAAqBAAAK4EAAAwMAAAAQAgAKglAABWFQAAQEAAAAEAIAAoQgAA/joAACgAAAAQAAAAIAAAAAEAIAAAAAAAAAQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAvl8fS8BfHsnAXx/5v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//AXx/5wF8eyb5gH0oAAAAAvl8fS79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//vmAfSr9fH8u/Xx//0n1F/9mHUf/Zh1H/2YdR/9mHUf/Zh1H/2YdR/9mHUf/Zh1H/2YdR/9mHUf/SfUT/v18f/8BfHsnAXx/5v18f/9J9Rf/Zh1H/2YdR/9mHUf/Zh1H/2YdR/9mHUf/Zh1H/2YdR/9mHUf/Zh1H/0n1E/79fH/+/Xx/4v18f/+nIsv/htZf/4bSW/+G0lv/htJb/4bSW/+G0lv/htJb/4bSW/+G0lv/htJb/4bSW/+G1l//pyLL/v18f/79fH//26N//7M+8/+rKtf/qyrX/6sq1/+rKtf/dqoj/3aqI/+rKtf/qyrX/6sq1/+rKtf/sz7z/9ujf/79fH/+/Xx//x3Q8//nx7P/dqoj/15tz/9ebc//Xm3P/v18f/79fH//Xm3P/15tz/9ebc//dqIb/+fHs/8h2P/+/Xx//v18f/79fH//Ynnj/9+zj/9CJWv/Xm3P/15tz/79fH/+/Xx//15tz/9ebc//QiVr/9+zj/9ieeP+/Xx//v18f/79fH/+/Xx//v18f/92qiP/05dr/3auJ/9ebc/+/Xx//v18f/9ebc//dq4n/9OXa/92qiP+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//2J54//ry7f/Ixbv/spp//7Kaf//Ixbv/+vLt/9ieeP+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//EbDH/csni/4aZj/+GmY//csni/8RsMf+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//sG48/1rF5f9N0///TdP//1rF5f+wbjz/v18f/79fH/+/Xx//v18f/79fH//AXx/5v18f/79fH/+/Xx//v18f/79fH/+UinP/T9H7/07S/P+Qjnr/v18f/79fH/+/Xx//v18f/79fH/+/Xx/4v18fy79fH/+/Xx//v18f/79fH/+/Xx//v18f/5uDZf+bg2X/v18f/79fH/+/Xx//v18f/79fH/+/Xx//wF8eyb9eHky/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79gIFAAAAAAv14eTL9fIMrAXx/5v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//AXx/5v18gyr5fH0sAAAAAgAEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgAEAACgAAAAgAAAAQAAAAAEAIAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAADCYSQVvl4fgsBfH82/Xx/zv18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f88BfH83AXyCBv1kaFAAAAAAAAAAAAAAAAAAAAAAAAAAAv14eVMBfH/G/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/wvmAfUgAAAAAAAAAAAAAAAL9eHlS/Xx/+v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/+vmAfUgAAAAC5XSMWv18f8r9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/wv1kaFL9fH4O/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//AXyCBv18fz79fH/+/Xx//v18f/9qJVf/uqHr/7qh6/+6oev/uqHr/7qh6/+6oev/uqHr/7qh6/+6oev/uqHr/7qh6/+6oev/uqHr/7qh6/+6oev/uqHr/7qh6/+6oev/uqHr/7qh6/+6oev/uqHr/2olV/79fH/+/Xx//v18f/79fH86/Xx/yv18f/79fH/+/Xx//2olV/+6oev/uqHr/7qh6/+6oev/uqHr/7qh6/+6oev/uqHr/7qh6/+6oev/uqHr/7qh6/+6oev/uqHr/7qh6/+6oev/uqHr/7qh6/+6oev/uqHr/7qh6/+6oev/aiVX/v18f/79fH/+/Xx//wF8f8b9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f//v28/////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////v28/+/Xx//v18f/79fH/+/Xx///Pj2/////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////Pj2/79fH/+/Xx//v18f/79fH//Ph1f///7+//359//IdD3/v18f/+/XyP/v18j/v18f/79fH//v18j/79fI/79fH/+/Xx//v18f/79fH/+/Xx//v18f/+/XyP/v18j/v18f/79fH//v18j/79fI/79fH//IdT7//fn3///+/v/Ph1b/v18f/79fH/+/Xx//v18f/79fH//nxKz///////Hd0P/AYiP/79fI/+/XyP+/Xx//v18f/+/XyP/v18j/v18f/79fH/+/Xx//v18f/79fH/+/Xx//79fI/+/XyP+/Xx//v18f/+/XyP/v18j/wGIj//Day///////58Or/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8NqLv/37OT//////+Cyk//v18j/79fI/79fH/+/Xx//79fI/+/XyP+/Xx//v18f/79fH/+/Xx//v18f/79fH//v18j/79fI/79fH/+/Xx//79fI/+/XyP/hs5X///////jt5v/EazD/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/86FVP/+/Pv///7+//Xm3P/v18j/v18f/79fH//v18j/79fI/79fH/+/Xx//v18f/79fH/+/Xx//v18f/+/XyP/v18j/v18f/79fH//v18j/9eXa//7+/f/+/fz/z4hY/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/9umgv///////fv5/9CIWf+/Xx//v18f/+/XyP/v18j/v18f/79fH/+/Xx//v18f/79fH/+/Xx//79fI/+/XyP+/Xx//v18f/9CJWv/9+/n//////9umgv+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/+O5nf///////fv5/9SUav+/Xx//79fI/+/XyP+/Xx//v18f/79fH/+/Xx//v18f/79fH//v18j/79fI/79fH//TkGT//fn3///////kvKL/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v2Ah/+S8of///////v38/+Cxkv/v2Mn/79fI/79fH/+/Xx//v18f/79fH/+/Xx//v18f/+/XyP/v2Mn/4LGS//79/P//////5Lug/79gIf+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/92rif/+/fz///////ju5v/kvKH/wGEi/79fH/+/Xx//v18f/79fH//AYSL/5Lyh//ju5////////v38/92rif+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/86EU//26eD//////9Dz//+e4vf/ls/c/6mTeP+pk3j/ls/c/57i9//Q8/////////bp4P/OhFP/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8FjJP/Ynnj/odzt/03T//9N0///v18f/79fH/9N0///TdP//6Hc7f/Ynnj/wWMk/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+GmY//TdP//03T//+/Xx//v18f/03T//9N0///hpmP/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/4aZj/9N0///TdP//03T//9N0///TdP//03T//+GmY//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+OkoH/TdL9/03T//9N0///TdP//03T//9N0///TdP//07S/v+KlYj/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+WiG//T9D6/03T//9N0///TdP//03T//9P0Pr/l4du/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/O/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+ifVn/U8zz/03T//9N0///Us71/56AX/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/yv14f0L9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+odkz/V8nr/1fJ6/+odkz/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH86/Xx+Ev18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+wbz7/sG8+/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//vl4fgrldIxa/Xx/yv18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8BfH/HCYSQVAAAAAMBgHlW/Xx/+v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/+v14eVAAAAAAAAAAAAAAAAMBgHlW/Xx/yv18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f8r9eHlQAAAAAAAAAAAAAAAAAAAAAAAAAALldIxa/Xx+Ev18fz79fH/S/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/0v18fzr9fH4O5XSMWAAAAAAAAAAAAAAAA4AAAB8AAAAOAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAACAAAABwAAAA+AAAAcoAAAAMAAAAGAAAAABACAAAAAAAAAkAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAvmIhL79fH4O/Xx/HwF8f5b9fH/y/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/zAXx/lv18fx75eH4K8XiEuAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAL1fHSPAXh+tv18f/r9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/+v18fq7xiHiIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAvl0gR79fH++/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/LAYB5NAAAAAAAAAAAAAAAAAAAAAAAAAAC+YB9Kv18f/L9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/8v2AgSAAAAAAAAAAAAAAAAMFgHCW/Xx/wv18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f77xiHiIAAAAAAAAAAL9fH66/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fIKoAAAAAv2AgML9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/68XiEuv18fg79fH/+/Xx//v18f/79fH/+/Xx//v18f/8ZqLf/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8ZqLf+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/YCCAwF8eyb9fH/+/Xx//v18f/79fH/+/Xx//24pV///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP/bilX/v18f/79fH/+/Xx//v18f/79fH/+/Xx/Hv18f5r9fH/+/Xx//v18f/79fH/+/Xx//24pV///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP/bilX/v18f/79fH/+/Xx//v18f/79fH/+/Xx/kv18f/L9fH/+/Xx//v18f/79fH/+/Xx//v18f/8ZqLf/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8hsMP/IbDD/yGww/8ZqLf+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/8v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//0Ila/+3Swf/lv6X/4bSW/+G0lv/htJb/4bSW/+G0lv/htJb/4bSW/+G0lv/htJb/4bSW/+G0lv/htJb/4bSW/+G0lv/htJb/4bSW/+G0lv/htJb/4bSW/+G0lv/htJb/4bSW/+G0lv/htJb/4bSW/+G0lv/htJb/4bSW/+G0lv/htJb/4bSW/+G0lv/htJb/4bSW/+G0lv/htJb/5b+l/+3Swf/QiVr/v18f/79fH/+/Xx//v18f/79fH/+/Xx///vz7///////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////+/Pv/v18f/79fH/+/Xx//v18f/79fH/+/Xx///vz7///////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////+/Pv/v18f/79fH/+/Xx//v18f/79fH/+/Xx//26SA/////////////v7+/+S8of/dqoj/3aqI/+G1l////////////+G1l//dqoj/3aqI/+G1l////////////+G1l//dqoj/3aqI/92qiP/dqoj/3aqI/92qiP/dqoj/3aqI/+G1l////////////+G1l//dqoj/3aqI/+G1l////////////+G1l//dqoj/3aqI/+S7oP/+/v3////////////ao3//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/+3SwP////////////Lf0v/AYSL/v18f/8dzO////////////8dzO/+/Xx//v18f/8dzO////////////8dzO/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8dzO////////////8dzO/+/Xx//v18f/8dzO////////////8dzO/+/Xx//wGEi//Lf0v///////////+3SwP+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8dyOv/8+PX////////////fr4//v18f/8dzO////////////8dzO/+/Xx//v18f/8dzO////////////8dzO/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8dzO////////////8dzO/+/Xx//v18f/8dzO////////////8dzO/+/Xx//37CQ/////////////fn3/8h1Pv+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//dqoj////////////+/fz/z4dW/8dzO////////////8dzO/+/Xx//v18f/8dzO////////////8dzO/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8dzO////////////8dzO/+/Xx//v18f/8dzO////////////8dzO//Ph1b//v38////////////3aqI/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/YCH/79bG////////////+O3m/8t+S////////////8dzO/+/Xx//v18f/8dzO////////////8dzO/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8dzO////////////8dzO/+/Xx//v18f/8dzO////////////8t+S//47uf////////////u1sX/v2Ah/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//xW0z//nw6v////////////Hd0P///////////8dzO/+/Xx//v18f/8dzO////////////8dzO/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8dzO////////////8dzO/+/Xx//v18f/8dzO/////////////Day/////////////ry7f/Gbzb/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/9KNYP/+/v3////////////05Nn/37CQ/8NpLf+/Xx//v18f/8dzO////////////8dzO/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8dzO////////////8dzO/+/Xx//v18f/8NpLf/fsJD/9eXa/////////////v79/9KNYP+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//cp4P/////////////////5Luf/79gIP+/Xx//v18f/8dzO////////////8dzO/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8dzO////////////8dzO/+/Xx//v18f/79gIP/ku6D/////////////////3KeD/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//47md/////////////////+jFrv/AYiP/v18f/8dzO////////////8dzO/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8dzO////////////8dzO/+/Xx//wGEi/+bBqP/////////////////kvKL/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v2Ah/+nIsv/////////////////s0b7/w2kt/8dzO////////////8dzO/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8dzO////////////8dzO//DaS3/7NG+/////////////////+nHsf+/YCH/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8BhIv/lvqT/////////////////+O3m/9WXbf///////////8dzO/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8dzO////////////9aXbv/47eb/////////////////58Kq/8BiI/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//36+P//////////////////7+/f/58Or/8d3P/8VuNP+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8VuNP/x3c//+fDq///+/v/////////////////fr4//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/9ORZf/68u3//////////////////vz7/+nHsf/UlGr/w2kt/79fH/+/Xx//v18f/79fH//DaS3/1ZVr/+nHsf/+/Pv/////////////////+fHs/9ORZP+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//FbTP/6866////////////3vf//3zf//983///fN7+/5Stp/+ufVP/rn1T/5Stp/983v7/fN///3zf///e9//////////////rzbr/xW0z/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/86EU//t0sD/0vT//03T//9N0///TdP//4aZj/+/Xx//v18f/4aZj/9N0///TdP//03T///S9P//7dLA/86DUv+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//qpF1/03T//9N0///TdP//4aZj/+/Xx//v18f/4aZj/9N0///TdP//03T//+qkXT/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//onxX/03T//9N0///TdP//4aZj/+/Xx//v18f/4aZj/9N0///TdP//03T//+ifFf/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//onxX/03T//9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//03T//+ifFf/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/7BuPP+CnZb/daqx/03T//9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//03T//91qrH/gp2W/7BuPP+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+UinP/T9H7/03T//9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//03T//9O0vz/kI56/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//nYNk/1HP9/9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//1DQ+f+ZhWr/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/L9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/6d5T/9Wye3/TdP//03T//9N0///TdP//03T//9N0///Vcvw/6N6Vf+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/8v18f6L9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+tckT/WsXl/03T//9N0///TdP//03T//9Yx+n/qnRI/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//AXx/lwF8eyb9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//tGs2/2K+1v9N0///TdP//1/A2v+ybTn/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/HwGAfhb9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/7dnLv9puMn/ZbnP/7ZpMf+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/++Xh+CwV4fMb9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+7Yyf/u2Mn/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/6+YiEvAAAAAMBfILG/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8BeH60AAAAAAAAAALxeIibAXx/xv18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f8L1fHSMAAAAAAAAAAAAAAAC+Xx9Lv18f/L9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/8wF4fSQAAAAAAAAAAAAAAAAAAAAAAAAAAv2AgSL9fH/C/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/K+Xx1OAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAALxeIia/YB6wv18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18frsFgHCUAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAv2AgMMBgH4XAXx7Jv18f5r9fH/y/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/y/Xx/mwF8eyb9fH4S+YiEvAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA/AAAAAA/AADwAAAAAA8AAOAAAAAABwAAwAAAAAADAACAAAAAAAEAAIAAAAAAAQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgAAAAAABAACAAAAAAAEAAMAAAAAAAwAA4AAAAAAHAADwAAAAAA8AAPwAAAAAPwAAKAAAAEAAAACAAAAAAQAgAAAAAAAAQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAMFeHzG/YCCAwF4fvb9fH9e/Xx/zv18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f879fH9fAXh+9v14ef79gIDAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAD/AAABvl8fU79fH9e/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f1r5gH1IAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAADBXR8hv18fxr9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18fxL9gICAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAC+Xx47wF8f6b9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/swF4fQQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAC+XSA/wF8f+b9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8BfH/nAYB09AAAAAAAAAAAAAAAAAAAAAAAAAAC/YCAgv18f6r9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f7L1fHSMAAAAAAAAAAAAAAAD/AAABv18fx79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/E/wAAAQAAAAAAAAAAv14eVL9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8BeH1EAAAAA/wAAAb9eH9i/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/WAAAAAL1hHzK/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/75iIS/AXyCBv18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79gIP/Wg0z/4ZRh/+GUYf/hlGH/4ZRh/+GUYf/hlGH/4ZRh/+GUYf/hlGH/4ZRh/+GUYf/hlGH/4ZRh/+GUYf/hlGH/4ZRh/+GUYf/hlGH/4ZRh/+GUYf/hlGH/4ZRh/+GUYf/hlGH/4ZRh/+GUYf/hlGH/4ZRh/+GUYf/hlGH/4ZRh/+GUYf/hlGH/4ZRh/+GUYf/hlGH/4ZRh/+GUYf/hlGH/4ZRh/+GUYf/hlGH/4ZRh/+GUYf/Wg0z/v2Ag/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/++Xx5+v18fvr9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//Wg03//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc/9aDTf+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//wF4fvcBfH9m/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//1oNN///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP//w5z//8Oc///DnP/Wg03/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH9e/Xx/yv18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79gIP/Wg0z/3Y5a/92OWv/djlr/3Y5a/92OWv/djlr/3Y5a/92OWv/djlr/3Y5a/92OWv/djlr/3Y5a/92OWv/djlr/3Y5a/92OWv/djlr/3Y5a/92OWv/djlr/3Y5a/92OWv/djlr/3Y5a/92OWv/djlr/3Y5a/92OWv/djlr/3Y5a/92OWv/djlr/3Y5a/92OWv/djlr/3Y5a/92OWv/djlr/3Y5a/92OWv/djlr/3Y5a/92OWv/Wg0z/v2Ag/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//AXx/xv18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//fsJH//v39///////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////+/f3/37CR/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx///v38//////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////79/P+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f//79/P/////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////+/fz/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//lvqT/////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////5b6k/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v2Ah//Hcz//////////////////26eD/wWUn/79fH/+/Xx//v18f/9+vj////////////9+vj/+/Xx//v18f/79fH/+/Xx//36+P////////////36+P/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/9+vj////////////9+vj/+/Xx//v18f/79fH/+/Xx//36+P////////////36+P/79fH/+/Xx//v18f/8FlJ//26eD/////////////////8t7R/8BhIv+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//Mf0z//v38/////////////////+Cyk/+/Xx//v18f/79fH//fr4/////////////fr4//v18f/79fH/+/Xx//v18f/9+vj////////////9+vj/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//fr4/////////////fr4//v18f/79fH/+/Xx//v18f/9+vj////////////9+vj/+/Xx//v18f/79fH//gspT//////////////////v38/8x+S/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/+O6nv/////////////////+/Pv/zoRT/79fH/+/Xx//36+P////////////36+P/79fH/+/Xx//v18f/79fH//fr4/////////////fr4//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//36+P////////////36+P/79fH/+/Xx//v18f/79fH//fr4/////////////fr4//v18f/79fH//Ngk///vz7/////////////////+O5nf+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//CZyr/+O7n//////////////////jt5v/EazD/v18f/9+vj////////////9+vj/+/Xx//v18f/79fH/+/Xx//36+P////////////36+P/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/9+vj////////////9+vj/+/Xx//v18f/79fH/+/Xx//36+P////////////36+P/79fH//DaS3/9+vj//////////////////nv6f/DaCz/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/9GMXv///v7/////////////////6sy3/79fH//fr4/////////////fr4//v18f/79fH/+/Xx//v18f/9+vj////////////9+vj/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//fr4/////////////fr4//v18f/79fH/+/Xx//v18f/9+vj////////////9+vj/+/Xx//6sy3///////////////////+/v/RjF7/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//4raZ///////////////////////ZoXv/36+P////////////36+P/79fH/+/Xx//v18f/79fH//fr4/////////////fr4//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//36+P////////////36+P/79fH/+/Xx//v18f/79fH//fr4/////////////fr4//2aF7///////////////////////itpj/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8BiI//x283//////////////////vz7/+jFrv///////////9+vj/+/Xx//v18f/79fH/+/Xx//36+P////////////36+P/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/9+vj////////////9+vj/+/Xx//v18f/79fH/+/Xx//36+P////////////58Or//37+f/////////////////y3tH/wWMk/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//yHQ9//v28v/////////////////9+/n////////////fr4//v18f/79fH/+/Xx//v18f/9+vj////////////9+vj/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//fr4/////////////fr4//v18f/79fH/+/Xx//v18f/9+vj/////////////36+P/////////////////89/T/yXdA/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//Uk2j//v79//////////////////jt5v/GcTj/v18f/79fH/+/Xx//v18f/79fH//fr4/////////////fr4//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//36+P////////////36+P/79fH/+/Xx//v18f/79fH/+/Xx//xnE4//jt5v/////////////////+/v3/1JNo/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/9ynhP//////////////////////9OTZ/8VvNf+/Xx//v18f/79fH/+/Xx//36+P////////////36+P/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/9+vj////////////9+vj/+/Xx//v18f/79fH/+/Xx//xW81//Tk2f//////////////////////3KeD/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//47md///////////////////////36+P/yXdA/79fH/+/Xx//v18f/9+vj////////////9+vj/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//fr4/////////////fr4//v18f/79fH/+/Xx//yHQ9//bo3///////////////////////5b2j/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79gIf/qyrX///////////////////////rz7v/Ng1H/v18f/79fH//fr4/////////////fr4//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//36+P////////////36+P/79fH/+/Xx//zH9M//nx7P//////////////////////6866/8BhIv+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//wWQm/+vNuv///////////////////////Pf0/9ebc/+/Xx//36+P////////////36+P/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/9+vj////////////9+vj/+/Xx//15x0//z39P//////////////////////6826/8FkJv+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//AYSL/5b+l////////////////////////////7NG+/+K3mv///////////9+vj/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//fr4/////////////itpj/68y4////////////////////////////58Os/8BiI/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79gIP/gspP////////////////////////////8+PX////////////fr4//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//36+P/////////////Pj1////////////////////////////4LKT/79gIP+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/9icdf/89/T////////////////////////////47eb/2qJ9/8JmKf+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//wmYp/9ieeP/15dv////////////////////////////89/T/2Jx1/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//yHY///Hbzf/////////////////////////////////8+fb/6sq1/9qifP/NglD/xW0z/8FjJP/BYyT/xW0z/82CUP/aon3/6su2//z59v/////////////////////////////////x283/yHY//79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//AYiP/3q2M//359/////////////////9N0///TdP//03T//9N0///TdP//79fH/+/Xx//v18f/79fH/9N0///TdP//03T//9N0///TdP///////////////////36+P/erIv/wGEi/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//FbjT/4reb//z49f//////TdP//03T//9N0///TdP//03T//+/Xx//v18f/79fH/+/Xx//TdP//03T//9N0///TdP//03T/////////vz7/+fDq//Hcjn/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//EbDH/4LKT/03T//9N0///TdP//03T//9N0///v18f/79fH/+/Xx//v18f/03T//9N0///TdP//03T//9N0///4bOV/8ZxOP+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/9N0///TdP//03T//9N0///TdP//79fH/+/Xx//v18f/79fH/9N0///TdP//03T//9N0///TdP//79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//TdP//03T//9N0///TdP//03T//+/Xx//v18f/79fH/+/Xx//TdP//03T//9N0///TdP//03T//+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/03T//9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//03T//9N0///v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//jpKB/03S/f9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//03T//9N0///TtL+/4qViP+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+WiG//T9D6/03T//9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//03T//9N0///T9D6/5eHbv+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/6J9Wf9TzPP/TdP//03T//9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//03T//9N0///Us71/56AX/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//qHZM/1fJ6/9N0///TdP//03T//9N0///TdP//03T//9N0///TdP//03T//9N0///V8nr/6h2TP+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f879fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+wbjz/XsLe/03T//9N0///TdP//03T//9N0///TdP//03T//9N0///XMTi/65wQP+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f879fHtq/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/7VpM/9kvNL/TdP//03T//9N0///TdP//03T//9N0///ZLzS/7VpM/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79eH9i/Xx+/v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//umQp/26yv/9N0///TdP//03T//9N0///arXF/7lmK/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//AXh+9v18fg79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+9YiT/dauw/03T//9N0///dqqv/71iJP+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v2AggL9dHTS/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/75gIP+CnZb/fqGe/75gIf+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/8FeHzH/AAABwF8f2b9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH9cAAAAAAAAAAL9eIFe/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/++Xx9TAAAAAAAAAAD/AAABwF8eyb9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/G/wAAAQAAAAAAAAAAAAAAAMFdHyG/Xx/qv18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/sv1wcJAAAAAAAAAAAAAAAAAAAAAAAAAAAwF4fQb9fH/q/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH//AXx/5vl0gPwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAC/Xh48wF8f6b9fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/svWEfQgAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAL1fHSPAXx7Jv18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx/HwV0fIQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA/wAAAb5fHlbAXx/Zv18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79eH9i/Xh5U/wAAAQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA/wAAAb5fHjO+Xh+Cv18fv79eH9i/Xx/0v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f/79fH/+/Xx//v18f9L9fH9e/Xx+/wF8ggb1hHzIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAD/gAAAAAAB//wAAAAAAAB/+AAAAAAAAB/wAAAAAAAAD+AAAAAAAAAHwAAAAAAAAAOAAAAAAAAAAYAAAAAAAAABAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABgAAAAAAAAAGAAAAAAAAAAcAAAAAAAAAD4AAAAAAAAAfwAAAAAAAAD/gAAAAAAAAf/AAAAAAAAD//AAAAAAAB/w==")
ICON_SVG = base64.b64decode("PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCA2NCA2NCI+PHJlY3Qgd2lkdGg9IjY0IiBoZWlnaHQ9IjY0IiByeD0iMTQiIGZpbGw9IiMxZjVmYmYiLz48cGF0aCBkPSJNNiA0NGM4LTE0IDE3LTIxIDI2LTIxczE4IDcgMjYgMjEiIGZpbGw9Im5vbmUiIHN0cm9rZT0iI2ZmZiIgc3Ryb2tlLXdpZHRoPSI0IiBzdHJva2UtbGluZWNhcD0icm91bmQiLz48cGF0aCBkPSJNNiA0NGg1MiIgc3Ryb2tlPSIjZmZmIiBzdHJva2Utd2lkdGg9IjQiIHN0cm9rZS1saW5lY2FwPSJyb3VuZCIvPjxwYXRoIGQ9Ik0xNiA0NFYzNE0yNCA0NFYyN000MCA0NFYyN000OCA0NFYzNCIgc3Ryb2tlPSIjZmZmIiBzdHJva2Utd2lkdGg9IjMiLz48cGF0aCBkPSJNMzIgOSAyMiAxOGgzdjdoMTR2LTdoM3oiIGZpbGw9IiNmZmQzNGQiLz48cmVjdCB4PSIzMCIgeT0iMjAiIHdpZHRoPSI0IiBoZWlnaHQ9IjUiIGZpbGw9IiMxZjVmYmYiLz48cGF0aCBkPSJNMTAgNTJoNDQiIHN0cm9rZT0iIzljYzNmZiIgc3Ryb2tlLXdpZHRoPSIzIiBzdHJva2UtbGluZWNhcD0icm91bmQiLz48L3N2Zz4K")


async def icon_get(req) -> web.Response:
    """The house icon. Public on purpose: it is a static picture and says nothing about the home."""
    name = req.path.rsplit("/", 1)[-1]
    body, ctype = (ICON_SVG, "image/svg+xml") if name.endswith(".svg") else \
        (ICON_ICO, "image/x-icon") if name.endswith(".ico") else (ICON_PNG, "image/png")
    return web.Response(body=body, content_type=ctype, headers={"Cache-Control": "public, max-age=86400"})


CLAUDE_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{title}</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer">
<link rel="icon" href="/favicon.svg" type="image/svg+xml"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>body{{font:16px system-ui,sans-serif;max-width:420px;margin:40px auto;padding:0 16px;background:#fff;color:#111}}
input{{font:inherit;width:100%;box-sizing:border-box;padding:10px;margin:8px 0}}button{{font:inherit;padding:10px 20px}}
@media (prefers-color-scheme:dark){{body{{background:#111;color:#eee}}}}</style></head><body>{body}</body></html>"""


def claude_html(title: str, body: str, status: int = 200) -> web.Response:
    return web.Response(status=status, content_type="text/html", text=CLAUDE_PAGE.format(title=html.escape(title), body=body),
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                 "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; form-action 'self' https:"})


def make_claude_app() -> web.Application:
    app = web.Application(client_max_size=256 * 1024)

    def deny() -> web.Response:
        return web.json_response({"error": "forbidden"}, status=403)

    def guarded(req) -> bool:
        cfg = load_config()
        if not claude_cfg(cfg).get("enabled"):
            return False
        ok = claude_ip_allowed(req, cfg)
        if not ok:
            log.warning("[claude] refused %s %s from %s", req.method, req.path, claude_client_ip(req))
        return ok

    async def prm(req):
        if not guarded(req):
            return deny()
        base = claude_public_url(req, load_config())
        return web.json_response({"resource": base + "/mcp", "authorization_servers": [base],
                                  "bearer_methods_supported": ["header"]})

    async def asm(req):
        if not guarded(req):
            return deny()
        base = claude_public_url(req, load_config())
        return web.json_response({
            "issuer": base, "authorization_endpoint": base + "/authorize", "token_endpoint": base + "/token",
            "registration_endpoint": base + "/register", "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": ["smartthings"]})

    async def register(req):
        if not guarded(req):
            return deny()
        try:
            j = await req.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"error": "invalid_client_metadata"}, status=400)
        uris = [str(u) for u in (j.get("redirect_uris") or [])]
        if not uris or not all(claude_redirect_ok(u) for u in uris):
            log.warning("[claude] registration refused: redirect %s", uris[:2])
            return web.json_response({"error": "invalid_redirect_uri"}, status=400)
        t = claude_tokens()
        if len(t.get("clients", {})) >= 50:
            return web.json_response({"error": "too many clients"}, status=429)
        cid = "c_" + secrets.token_urlsafe(18)
        t.setdefault("clients", {})[cid] = {"redirect_uris": uris, "name": str(j.get("client_name") or "")[:80],
                                            "t": int(time.time())}
        claude_save_tokens(t)
        log.info("[claude] client registered: %s", str(j.get("client_name") or "?")[:40])
        return web.json_response({"client_id": cid, "client_id_issued_at": int(time.time()), "redirect_uris": uris,
                                  "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
                                  "response_types": ["code"], "client_name": j.get("client_name")}, status=201)

    def client_redirect_ok(cid: str, uri: str) -> bool:
        if not claude_redirect_ok(uri):
            return False
        c = claude_tokens().get("clients", {}).get(cid)
        if c:
            return uri in c["redirect_uris"]
        # Claude's published client identity (a metadata URL on claude.ai / claude.com)
        return claude_redirect_ok(cid)

    def too_many_fails() -> bool:
        now = time.time()
        CLAUDE_STATE["fails"] = [t for t in CLAUDE_STATE["fails"] if now - t < 900]
        return len(CLAUDE_STATE["fails"]) >= 5

    def auth_form(p: dict, msg: str = "") -> web.Response:
        hidden = "".join(f'<input type="hidden" name="{k}" value="{html.escape(str(p.get(k, "")))}">'
                         for k in ("client_id", "redirect_uri", "state", "code_challenge", "code_challenge_method",
                                   "scope", "resource"))
        return claude_html("Stoeckie Bridge sign in", (
            "<h2>Connect Claude to your home</h2><p>Claude asks to control your SmartThings home through the "
            "Stoeckie Bridge. Enter the bridge password for Claude to allow it.</p>"
            + (f"<p><b>{html.escape(msg)}</b></p>" if msg else "") +
            f'<form method="post">{hidden}<input type="password" name="password" autocomplete="current-password" '
            'autofocus required><button type="submit">Allow</button></form>'))

    async def authorize_get(req):
        cfg = load_config()
        c = claude_cfg(cfg)
        if not c.get("enabled") or not c.get("password_hash"):
            return claude_html("Not available", "<p>Claude access is not switched on in the bridge.</p>", 403)
        p = dict(req.query)
        if p.get("response_type") != "code" or p.get("code_challenge_method") != "S256" or not p.get("code_challenge"):
            return claude_html("Error", "<p>Invalid request (code flow with PKCE S256 required).</p>", 400)
        if not client_redirect_ok(p.get("client_id", ""), p.get("redirect_uri", "")):
            return claude_html("Error", "<p>Unknown client or redirect address.</p>", 400)
        return auth_form(p)

    async def authorize_post(req):
        cfg = load_config()
        c = claude_cfg(cfg)
        if not c.get("enabled") or not c.get("password_hash"):
            return claude_html("Not available", "<p>Claude access is not switched on in the bridge.</p>", 403)
        f = await req.post()
        p = {k: str(f.get(k, "")) for k in ("client_id", "redirect_uri", "state", "code_challenge",
                                             "code_challenge_method", "scope", "resource")}
        if p["code_challenge_method"] != "S256" or not p["code_challenge"] or \
                not client_redirect_ok(p["client_id"], p["redirect_uri"]):
            return claude_html("Error", "<p>Invalid request.</p>", 400)
        if too_many_fails():
            log.warning("[claude] sign in blocked: too many wrong passwords (from %s)", claude_client_ip(req))
            return auth_form(p, "Too many wrong passwords. Try again in 15 minutes.")
        if not claude_check_password(str(f.get("password", "")), c["password_hash"]):
            CLAUDE_STATE["fails"].append(time.time())
            log.warning("[claude] wrong password (from %s)", claude_client_ip(req))
            await asyncio.sleep(2)
            return auth_form(p, "Wrong password.")
        code = secrets.token_urlsafe(32)
        CLAUDE_STATE["codes"] = {k: v for k, v in CLAUDE_STATE["codes"].items() if v["exp"] > time.time()}
        CLAUDE_STATE["codes"][_h(code)] = {"client_id": p["client_id"], "redirect_uri": p["redirect_uri"],
                                           "challenge": p["code_challenge"], "exp": time.time() + 300}
        log.info("[claude] sign in allowed (from %s)", claude_client_ip(req))
        from urllib.parse import urlencode
        q = {"code": code}
        if p["state"]:
            q["state"] = p["state"]
        sep = "&" if "?" in p["redirect_uri"] else "?"
        raise web.HTTPFound(p["redirect_uri"] + sep + urlencode(q))

    def issue(t: dict, cid: str) -> dict:
        at, rt = secrets.token_urlsafe(32), secrets.token_urlsafe(40)
        now = time.time()
        t.setdefault("access", {})[_h(at)] = {"client_id": cid, "exp": now + 3600}
        t.setdefault("refresh", {})[_h(rt)] = {"client_id": cid, "exp": now + 90 * 86400}
        claude_save_tokens(t)
        return {"access_token": at, "token_type": "Bearer", "expires_in": 3600, "refresh_token": rt, "scope": "smartthings"}

    async def token(req):
        if not guarded(req):
            return deny()
        f = await req.post()
        gt = str(f.get("grant_type", ""))
        err = lambda e, s=400: web.json_response({"error": e}, status=s, headers={"Cache-Control": "no-store"})  # noqa: E731
        if gt == "authorization_code":
            x = CLAUDE_STATE["codes"].pop(_h(str(f.get("code", ""))), None)
            if not x or x["exp"] < time.time():
                return err("invalid_grant")
            if str(f.get("client_id", "")) not in ("", x["client_id"]) or str(f.get("redirect_uri", "")) != x["redirect_uri"]:
                return err("invalid_grant")
            ver = str(f.get("code_verifier", ""))
            chal = base64.urlsafe_b64encode(hashlib.sha256(ver.encode()).digest()).decode().rstrip("=")
            if not ver or not hmac.compare_digest(chal, x["challenge"]):
                return err("invalid_grant")
            log.info("[claude] Claude connected")
            return web.json_response(issue(claude_tokens(), x["client_id"]), headers={"Cache-Control": "no-store"})
        if gt == "refresh_token":
            t = claude_tokens()
            x = t.get("refresh", {}).pop(_h(str(f.get("refresh_token", ""))), None)
            if not x or x["exp"] < time.time():
                claude_save_tokens(t)
                return err("invalid_grant")
            return web.json_response(issue(t, x["client_id"]), headers={"Cache-Control": "no-store"})
        return err("unsupported_grant_type")

    def bearer_ok(req) -> bool:
        a = req.headers.get("Authorization", "")
        if not a.startswith("Bearer "):
            return False
        x = claude_tokens().get("access", {}).get(_h(a[7:].strip()))
        return bool(x and x["exp"] > time.time())

    async def mcp(req):
        if not guarded(req):
            return deny()
        base = claude_public_url(req, load_config())
        if not bearer_ok(req):
            return web.json_response({"error": "invalid_token"}, status=401, headers={
                "WWW-Authenticate": f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'})
        if req.method == "GET":
            return web.Response(status=405, headers={"Allow": "POST"})
        if req.method == "DELETE":
            return web.Response(status=200)
        try:
            body = await req.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status=400)
        msgs = body if isinstance(body, list) else [body]
        out = [r for r in [await claude_rpc(m) for m in msgs if isinstance(m, dict)] if r is not None]
        if not out:
            return web.Response(status=202)
        for m in msgs:
            if isinstance(m, dict) and m.get("method") == "tools/call":
                log.info("[claude] tool %s", (m.get("params") or {}).get("name"))
        return web.json_response(out if isinstance(body, list) else out[0])

    async def st_callback(req):
        """SmartThings OAuth app: the browser comes back here after signing in at Samsung."""
        state = req.query.get("state", "")
        exp = CLAUDE_STATE["st_states"].pop(state, 0)
        if not state or exp < time.time():
            return claude_html("Error", "<p>Expired or unknown request. Start again on the bridge setup page.</p>", 400)
        code = req.query.get("code", "")
        cfg = load_config()
        s = cfg.setdefault("claude", {}).setdefault("st", {})
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                async with session.post(ST_OAUTH + "/token", auth=aiohttp.BasicAuth(s["client_id"], s["client_secret"]),
                                        data={"grant_type": "authorization_code", "code": code, "client_id": s["client_id"],
                                              "redirect_uri": s["redirect_uri"]}) as r:
                    j = await r.json(content_type=None)
            if "access_token" not in j:
                raise RuntimeError(f"HTTP {r.status} {str(j.get('error') if isinstance(j, dict) else '')[:80]}")
        except Exception as ex:  # noqa: BLE001
            log.warning("[claude] SmartThings sign in failed: %s", ex)
            return claude_html("Error", f"<p>SmartThings sign in failed: {html.escape(str(ex))}</p>", 502)
        cfg = load_config()
        s = cfg.setdefault("claude", {}).setdefault("st", {})
        s.update(access_token=j["access_token"], refresh_token=j.get("refresh_token"),
                 expires=time.time() + float(j.get("expires_in", 86400)), installed_app_id=j.get("installed_app_id"))
        save_config(cfg)
        ST_CLOUD.cache["t"] = 0
        log.info("[claude] SmartThings connected")
        return claude_html("SmartThings connected", "<h2>SmartThings connected</h2><p>You can close this page.</p>")

    app.router.add_get("/.well-known/oauth-protected-resource", prm)
    app.router.add_get("/.well-known/oauth-protected-resource/mcp", prm)
    app.router.add_get("/.well-known/oauth-authorization-server", asm)
    app.router.add_get("/.well-known/oauth-authorization-server/mcp", asm)
    app.router.add_post("/register", register)
    app.router.add_get("/authorize", authorize_get)
    app.router.add_post("/authorize", authorize_post)
    app.router.add_post("/token", token)
    app.router.add_route("*", "/mcp", mcp)
    app.router.add_get("/st/callback", st_callback)
    for icon in ("/favicon.ico", "/favicon.png", "/favicon.svg", "/apple-touch-icon.png", "/icon.png"):
        app.router.add_get(icon, icon_get)

    async def public_root(req):
        """A blank page with the name and the icon, so icon lookups of the public address find it. No home data."""
        return claude_html("Stoeckie Bridge", "<p>Stoeckie Bridge</p>")
    app.router.add_get("/", public_root)
    return app


def claude_setup_summary(cfg: dict[str, Any]) -> tuple[str, bool]:
    """The Claude line in the setup overview: (summary, needs attention)."""
    c = claude_cfg(cfg)
    st_up = staged_update()
    if st_up and st_up.get("state") in ("waiting", "failed"):
        return "Bridge update waiting for your approval", True
    return ("access on" if c.get("enabled") else "access off") + (", admin tools on" if admin_enabled(cfg) else ""), False


def claude_setup_html(cfg: dict[str, Any]) -> str:
    c = claude_cfg(cfg)
    s = c.get("st") or {}
    t = claude_tokens()
    st_state = (("connected (CLI login)" if not s.get("client_secret") else "connected") if STCloud.configured(cfg) else
                "app ready, not signed in yet" if s.get("client_id") else "no SmartThings app yet")
    rows = [
        ("Claude access", "on" if c.get("enabled") else "off"),
        ("Password", "set" if c.get("password_hash") else "not set"),
        ("Public address", html.escape(str(c.get("public_url") or "not set")) + ("/mcp" if c.get("public_url") else "")),
        ("SmartThings", st_state),
        ("Claude sessions", f"{len(t.get('refresh', {}))} active"),
        ("Locks", html.escape(str(c.get("locks") or "full"))),
        ("Admin tools", "on" if admin_enabled(cfg) else "off"),
        ("Proxmox", (html.escape(f"{pve_cfg(cfg).get('token_id')} on {pve_cfg(cfg).get('host')}")
                     if pve_cfg(cfg).get("secret") else "not set")),
    ]
    kv = "".join(f'<div class="kv"><span>{k}</span><b>{v}</b></div>' for k, v in rows)
    st_up = staged_update()
    upd = ""
    if st_up:
        ch = "".join(f"<li>{html.escape(str(c['package']))}: {html.escape(str(c['from'] or 'new'))} &rarr; "
                     f"{html.escape(str(c['to'] or 'removed'))}"
                     f"{'' if c.get('age_days') is None else ' (released ' + str(c['age_days']) + ' days ago)'}</li>"
                     for c in st_up.get("changes") or [])
        if st_up.get("run_tail_new"):
            ch += ("<li>run.cmd, what runs after the bridge stops. Now:"
                   f"<pre>{html.escape(st_up.get('run_tail_old') or '')}</pre>New:"
                   f"<pre>{html.escape(st_up['run_tail_new'])}</pre></li>")
        busy = st_up.get("state") not in ("waiting", "failed")
        upd = (f'<div class="card warn"><h3>Bridge update waiting for your approval</h3>'
               f"<p>{html.escape(st_up['from'])} &rarr; {html.escape(st_up['to'])} (commit "
               f"{html.escape(st_up['ref'][:12])}), changes:</p><ul>{ch}</ul>"
               f"<p>State: <b>{html.escape(st_up.get('state', ''))}</b> {html.escape(st_up.get('detail', ''))}</p>"
               f'<form method="post"><button name="act" value="update_ok" {"disabled" if busy else ""}>'
               f'Approve and install</button> <button class="sec" name="act" value="update_no">Reject</button>'
               f"</form></div>")
    lock_opts = "".join(f'<option value="{v}"{" selected" if (c.get("locks") or "full") == v else ""}>{l}</option>'
                        for v, l in (("full", "lock and unlock"), ("lock", "lock only"), ("read", "read only")))
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Claude access</title>
<style>{SETUP_CSS}</style></head><body>
<p class="intro"><a href="/setup">&#x2039; Stoeckie Bridge setup</a></p>
<h1 id="top">Claude <small>version {VERSION}</small></h1>
<p class="intro">Claude on web and phone controls SmartThings through this bridge. Everything here is stored only
locally, in config.json on this computer.</p>
{upd}
<h2 class="g">Status</h2>
<div class="list">{kv}</div>
<h2 class="g">Access</h2>
<div class="card"><h3>Password for Claude</h3>
<form method="post"><input type="hidden" name="act" value="password">
<label>Password</label><input type="password" name="pw" minlength="12" autocomplete="new-password" required
placeholder="at least 12 characters">
<label>Again</label><input type="password" name="pw2" minlength="12" autocomplete="new-password" required>
<button type="submit">Save password and switch Claude access on</button></form></div>
<div class="card"><h3>SmartThings</h3><p>{html.escape(st_state[:1].upper() + st_state[1:])}.</p>
<form method="post"><input type="hidden" name="act" value="st">
<button type="submit" {'disabled' if not s.get('client_id') else ''}>Sign in at SmartThings</button></form></div>
<h2 class="g">What Claude may do</h2>
<div class="card"><h3>Locks</h3>
<form method="post"><input type="hidden" name="act" value="locks"><select name="locks">{lock_opts}</select>
<button type="submit">Save</button></form></div>
<div class="card"><h3>Admin tools</h3><p>Hub log, update Edge drivers, capabilities and this bridge from a GitHub
commit of {html.escape(", ".join(ADMIN_OWNERS))}, bridge log, and Proxmox VMs when a Proxmox token is saved below.</p>
<form method="post"><input type="hidden" name="act" value="admin"><select name="admin">
<option value="off"{" selected" if not admin_enabled(cfg) else ""}>off</option>
<option value="on"{" selected" if admin_enabled(cfg) else ""}>on</option></select>
<button type="submit">Save</button></form></div>
<div class="card"><h3>Proxmox</h3><p>An API token of Proxmox (user claude@pve, role ClaudeVM) for the admin
tools: VM status, start/stop, snapshots and commands inside a VM through the guest agent. Not the Proxmox host
itself. The certificate is pinned when you save.</p>
<form method="post"><input type="hidden" name="act" value="proxmox">
<label>Address</label><input name="host" value="{html.escape(str(pve_cfg(cfg).get('host') or '192.168.2.10'))}">
<label>Node</label><input name="node" value="{html.escape(str(pve_cfg(cfg).get('node') or 'Stoeck'))}">
<label>Token ID</label><input name="token_id" type="text" autocomplete="username" autocapitalize="none" value="{html.escape(str(pve_cfg(cfg).get('token_id') or 'claude@pve!connector'))}">
<label>Secret</label><input type="password" name="secret" autocomplete="current-password" required
placeholder="{'saved; paste again to replace' if pve_cfg(cfg).get('secret') else 'the secret Proxmox shows once'}">
<button type="submit">Save Proxmox token</button></form>
<form method="post"><input type="hidden" name="act" value="proxmox_off">
<button class="sec" type="submit">Remove Proxmox token</button></form></div>
<h2 class="g">Sign out</h2>
<div class="card"><form method="post"><input type="hidden" name="act" value="revoke">
<button type="submit">End all Claude sessions</button></form>
<form method="post"><input type="hidden" name="act" value="off">
<button class="sec" type="submit">Switch Claude access off</button></form>
<p class="top"><a href="/setup">Back to the bridge setup</a></p></div>
</body></html>"""


async def claude_setup_post(form, cfg: dict[str, Any]) -> str | None:
    """Handles the Claude part of the setup page; returns a URL to send the browser to, or None."""
    act = str(form.get("act", ""))
    c = cfg.setdefault("claude", {})
    if act == "password":
        pw, pw2 = str(form.get("pw", "")), str(form.get("pw2", ""))
        if len(pw) >= 12 and pw == pw2:
            c["password_hash"] = claude_hash_password(pw)
            c["enabled"] = True
            save_config(cfg)
            log.info("[setup] Claude password saved, Claude access on")
    elif act == "locks":
        v = str(form.get("locks", "full"))
        c["locks"] = v if v in ("full", "lock", "read") else "full"
        save_config(cfg)
        log.info("[setup] Claude locks: %s", c["locks"])
    elif act == "update_ok":
        st_up = staged_update()
        if st_up and st_up.get("state") in ("waiting", "failed"):
            log.info("[setup] bridge update to %s approved", st_up.get("to"))
            asyncio.get_running_loop().create_task(apply_staged_update())
    elif act == "update_no":
        import shutil
        shutil.rmtree(STAGED, ignore_errors=True)
        log.info("[setup] staged bridge update rejected")
    elif act == "admin":
        c.setdefault("admin", {})["enabled"] = str(form.get("admin")) == "on"
        save_config(cfg)
        log.info("[setup] Claude admin tools %s", "on" if c["admin"]["enabled"] else "off")
    elif act == "proxmox":
        host = str(form.get("host", "")).strip()
        node = str(form.get("node", "")).strip()
        tid = str(form.get("token_id", "")).strip()
        sec = str(form.get("secret", "")).strip()
        ok = (re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}|[A-Za-z0-9.-]{1,253}", host)
              and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}", node)
              and re.fullmatch(r"[A-Za-z0-9._-]+@[A-Za-z0-9._-]+![A-Za-z0-9._-]+", tid)
              and re.fullmatch(r"[0-9a-fA-F-]{36}", sec))
        if ok:
            try:
                pin = await asyncio.get_running_loop().run_in_executor(None, unifi_fetch_pin, host, 8006)
                c.setdefault("admin", {})["proxmox"] = {"host": host, "port": 8006, "node": node, "token_id": tid,
                                                        "secret": sec, "pin": pin}
                save_config(cfg)
                log.info("[setup] Proxmox token %s on %s saved, certificate pinned", tid, host)
            except Exception as ex:  # noqa: BLE001
                log.warning("[setup] Proxmox token not saved: %s", safe_err(ex))
        else:
            log.warning("[setup] Proxmox token not saved: check address, node, token ID and secret")
    elif act == "proxmox_off":
        (c.setdefault("admin", {})).pop("proxmox", None)
        save_config(cfg)
        log.info("[setup] Proxmox token removed")
    elif act == "revoke":
        t = claude_tokens()
        t["access"], t["refresh"] = {}, {}
        claude_save_tokens(t)
        log.info("[setup] all Claude sessions ended")
    elif act == "off":
        c["enabled"] = False
        save_config(cfg)
        log.info("[setup] Claude access off")
    elif act == "st":
        s = c.get("st") or {}
        if s.get("client_id") and s.get("redirect_uri"):
            from urllib.parse import urlencode
            state = secrets.token_urlsafe(24)
            CLAUDE_STATE["st_states"][state] = time.time() + 600
            return ST_OAUTH + "/authorize?" + urlencode({"client_id": s["client_id"], "response_type": "code",
                                                         "redirect_uri": s["redirect_uri"], "scope": ST_SCOPES,
                                                         "state": state})
    return None


async def claude_start() -> None:
    cfg = load_config()
    c = claude_cfg(cfg)
    port = int(c.get("port") or CLAUDE_DEFAULT_PORT)
    runner = web.AppRunner(make_claude_app(), access_log=None)
    await runner.setup()
    # only this pc (the tunnel forwards to it); behind a reverse proxy on another machine STBRIDGE_CLAUDE_BIND sets the
    # address (e.g. the LAN address of the VM); the address filter then needs that proxy in STBRIDGE_TRUSTED_PROXIES
    bind = os.environ.get("STBRIDGE_CLAUDE_BIND", "127.0.0.1").strip() or "127.0.0.1"
    await web.TCPSite(runner, bind, port).start()
    log.info("[claude] MCP server on %s:%d (%s)", bind, port, "on" if c.get("enabled") else "off until a password is set")

    async def keep_st_login():
        # a SmartThings refresh token expires after 29 days without use: read the locations twice a day, which
        # renews the access token (and with it the refresh token) whenever it is due, also when Claude is not used
        while True:
            await asyncio.sleep(60)
            try:
                if STCloud.configured():
                    await ST_CLOUD.call("GET", "/locations")
            except Exception as ex:  # noqa: BLE001
                log.warning("[claude] SmartThings keep-alive: %s", str(ex)[:160])
            await asyncio.sleep(12 * 3600)

    for name, coro in (("st login", keep_st_login()), ("new devices", new_devices_loop()), ("history", history_loop()),
                       ("mirror to Home Assistant", mirror_loop()), ("control from Home Assistant", control_loop()),
                       ("local devices to Home Assistant", local_loop()),
                       ("heat plan", heatplan_loop()), ("weather boost", wb_loop())):
        task = asyncio.create_task(coro, name=name)
        BACKGROUND.append(task)                               # the event loop itself only keeps a weak reference
        task.add_done_callback(background_done)



ECHO_NOW: Any = None
NETPROFILE: dict[str, Any] = {"public": None, "names": [], "checked": 0.0, "pushed": 0.0, "error": ""}
NET_CATEGORY = {0: "Public", 1: "Private", 2: "Domain"}
NET_FIX_TASK = "Stoeckie Bridge network private"
NET_CONN = {0: "Disconnected", 1: "NoTraffic", 2: "Subnet", 3: "LocalNetwork", 4: "Internet"}


def netprofile_parse(raw: str) -> list[dict[str, str]]:
    """Get-NetConnectionProfile as JSON (Windows PowerShell 5 writes enums as numbers)."""
    j = json.loads(raw or "[]")
    if isinstance(j, dict):
        j = [j]
    out = []
    for p in j or []:
        cat, conn = p.get("NetworkCategory"), p.get("IPv4Connectivity")
        out.append({"name": str(p.get("Name") or p.get("InterfaceAlias") or "?"),
                    "category": NET_CATEGORY.get(cat, str(cat)) if isinstance(cat, int) else str(cat),
                    "ipv4": NET_CONN.get(conn, str(conn)) if isinstance(conn, int) else str(conn)})
    return out


async def _run_cmd(args: list[str], timeout: int = 30) -> tuple[int, str, str]:
    """A command in a thread (the Windows event loop of the bridge has no asyncio subprocesses)."""
    import subprocess

    def run() -> tuple[int, str, str]:
        r = subprocess.run(args, capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")
    return await asyncio.get_running_loop().run_in_executor(None, run)


async def netprofile_once() -> None:
    rc, out, err = await _run_cmd([
        "powershell", "-NoProfile", "-NonInteractive", "-Command",
        "Get-NetConnectionProfile | Select-Object Name,InterfaceAlias,NetworkCategory,IPv4Connectivity | "
        "ConvertTo-Json -Compress"])
    if rc != 0:
        raise RuntimeError("Get-NetConnectionProfile: " + (err or out).strip()[:160])
    profiles = netprofile_parse(out)
    public = [p["name"] for p in profiles if p["category"] == "Public" and p["ipv4"] != "Disconnected"]
    was = NETPROFILE["public"]
    NETPROFILE.update(public=bool(public), names=public or [p["name"] for p in profiles if p["ipv4"] != "Disconnected"],
                      checked=time.time(), error="")
    if public and was is not True:
        log.warning("[net] Windows network %s is Public: the firewall blocks the hub and the setup page (ports 8787, "
                    "8443). Set it to Private (Settings > Network > the network > Private).", ", ".join(public))
    elif not public and was:
        log.info("[net] Windows network is Private again")
    if public and time.time() - NETPROFILE.get("fixed", 0.0) > 240:
        # the SYSTEM task "Stoeckie Bridge network private" (install-remote) puts the known networks back on Private;
        # the bridge may only start it, the command in it is fixed
        NETPROFILE["fixed"] = time.time()
        frc, fo, fe = await _run_cmd(["schtasks", "/Run", "/TN", NET_FIX_TASK])
        if frc == 0:
            log.info("[net] asked Windows to put the network back on Private (task %s)", NET_FIX_TASK)
            await asyncio.sleep(15)
            return await netprofile_once()
        log.warning("[net] task %s could not start (%s); run install-remote once to make it", NET_FIX_TASK,
                    (fe or fo).strip()[:160])
    if public and time.time() - NETPROFILE["pushed"] > 6 * 3600 and ECHO_NOW is not None:
        try:
            if await ECHO_NOW.push_to_phone(
                    "Stoeckie Bridge", f"Windows network {', '.join(public)} is set to Public on the bridge pc: "
                    "SmartThings can not reach the bridge. Set the network to Private."):
                NETPROFILE["pushed"] = time.time()
                log.info("[net] warning sent to the Alexa app")
        except Exception as ex:  # noqa: BLE001
            log.warning("[net] Alexa app notification failed: %s", str(ex)[:160])
    if not public:
        NETPROFILE["pushed"] = 0.0


async def netprofile_loop() -> None:
    """Windows can put the network on Public (after an update, a new network); the firewall rules of the bridge are
    for Private and Domain only, so the hub then loses the bridge. Check every 5 minutes and warn."""
    if os.name != "nt":
        return
    await asyncio.sleep(20)
    try:
        # when Windows itself started: a bridge start right after it means a pc restart (an update), not a crash
        rc, out, _ = await _run_cmd(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                                     "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToString('yyyy-MM-dd HH:mm:ss')"])
        boot = out.strip()
        if rc == 0 and boot:
            NETPROFILE["boot"] = boot
            log.info("[bridge] Windows started %s", boot)
    except Exception as ex:  # noqa: BLE001
        log.info("[bridge] Windows start time unknown: %s", (str(ex) or type(ex).__name__)[:120])
    while True:
        try:
            await netprofile_guard()
        except Exception as ex:  # noqa: BLE001
            log.info("[net] firewall check failed: %s", (str(ex) or type(ex).__name__)[:120])
        try:
            await netprofile_once()
        except Exception as ex:  # noqa: BLE001
            NETPROFILE["error"] = (str(ex) or type(ex).__name__)[:160]
            log.warning("[net] network profile check failed: %s", NETPROFILE["error"])
        await asyncio.sleep(300)


async def netprofile_guard() -> None:
    """Read only: do the bridge firewall rules hold on the Public profile too, and does the network-private task
    exist (both made by install-remote or network-fix.cmd, which need admin once)."""
    rc, out, _ = await _run_cmd([
        "powershell", "-NoProfile", "-NonInteractive", "-Command",
        "@(Get-NetFirewallRule -DisplayName 'Stoeckie Bridge*' -ErrorAction SilentlyContinue | "
        "Where-Object { $_.Enabled -eq 'True' } | ForEach-Object { 'rule|' + $_.DisplayName + '|' + $_.Profile }) -join [char]10"])
    rules = {}
    if rc == 0:
        for line in out.splitlines():
            parts = line.strip().split("|")
            if len(parts) == 3 and parts[0] == "rule":
                rules[parts[1]] = parts[2]
    trc, _, _ = await _run_cmd(["schtasks", "/Query", "/TN", NET_FIX_TASK])
    public_ok = bool(rules) and all(v == "Any" or "Public" in v for v in rules.values())
    state = (public_ok, trc == 0)
    if NETPROFILE.get("guard") != state:
        log.info("[net] firewall rules also on Public: %s; task %s: %s", "yes" if public_ok else "no",
                 NET_FIX_TASK, "present" if trc == 0 else "missing")
    NETPROFILE["guard"] = state


def netprofile_summary() -> tuple[str, list[str]]:
    if NETPROFILE["public"] is None:
        return ("not checked yet" if not NETPROFILE["error"] else "check failed: " + NETPROFILE["error"]), []
    if NETPROFILE["public"]:
        return (f"NOT private: {', '.join(NETPROFILE['names'])} is Public, the hub can not reach the bridge",
                ["Windows Settings > Network and internet > the network > Network profile type: Private"])
    lines = [f"Windows started {NETPROFILE['boot']}"] if NETPROFILE.get("boot") else []
    if NETPROFILE.get("guard"):
        rules_ok, task_ok = NETPROFILE["guard"]
        lines.append("Protected if Windows sets Public: " + ("yes" if rules_ok and task_ok else
                     "no, run network-fix.cmd on this pc once (admin)"))
    return f"Private ({', '.join(NETPROFILE['names'])})", lines


async def serve(args) -> None:
    cfg = load_config()
    seed_from_env(cfg)
    bridge_id = cfg.get("bridge_id")
    if not bridge_id:
        bridge_id = cfg["bridge_id"] = uuid.uuid4().hex[:12]
        save_config(cfg)
    port = int(cfg.get("port", 8787))
    protect_restore(cfg)
    pve_note_restore(cfg)
    sources = {"aeg": Electrolux, "fglair": FGLair, "skoda": Skoda, "irobot": IRobotCloud, "velux": VeluxCloud,
               "buienradar": Buienradar, "homeconnect": HomeConnect,
               "samsung": Samsung, "samsungtv": SamsungTV, "tuya": TuyaLocal, "echo": EchoCloud,
               "unifi": UnifiFirewall}
    tasks: dict[str, asyncio.Task] = {}

    def start(section: str) -> None:
        if section not in sources:
            return
        if tasks.get(section):
            tasks[section].cancel()
        for dev_id in [d for d in REG.devices if d.startswith(section + "-")]:
            REG.devices.pop(dev_id, None)
            REG.handlers.pop(dev_id, None)
        tasks[section] = asyncio.create_task(guarded(section, sources[section](load_config()).run))

    https_port = int(cfg.get("https_port", 8443))
    tls, fp = (None, "demo") if args.demo else setup_tls(DATA)
    runner = web.AppRunner(make_app(bridge_id, None if args.demo else start, https_port if tls else None),
                           access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Stoeckie Bridge %s listening on port %d (id %s)", VERSION, port, bridge_id)
    if SETUP_GATEWAY is not None:
        log.info("[setup] running in a container: a browser that comes from the Docker gateway (%s) needs the setup "
                 "key %s (also in data/setup-key.txt)", SETUP_GATEWAY, setup_key())
    if not api_paired():
        log.warning("[api] no SmartThings hub paired: the LAN API is closed until you open the setup page, press "
                    "Pair and Allow your hub (driver 2026-11-02b or newer)")
    if tls:
        await web.TCPSite(runner, "0.0.0.0", https_port, ssl_context=tls).start()
        log.info("[https] setup page on https://<this pc>:%d/setup, certificate SHA-256 %s", https_port, fp)
    elif not args.demo:
        log.warning("[https] not available (%s); the setup page only opens on this computer (localhost)", fp)

    async def guarded(name, coro):
        while True:
            try:
                await coro()
                return
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("[%s] crashed, restart in 60 s", name)
                await asyncio.sleep(60)

    async def memory_log():
        # one line an hour, so a slow leak shows in bridge.log (reported on a small Docker host, 2026-11-09)
        while True:
            await asyncio.sleep(3600)
            m = memory_mb()
            if m:
                log.info("[bridge] memory %.0f MB (highest %.0f MB), %d tasks", m[0], m[1], len(asyncio.all_tasks()))

    asyncio.create_task(memory_log())
    asyncio.create_task(netprofile_loop())
    if not args.demo:
        asyncio.get_running_loop().call_later(60, admin_mark_update_ok)
        try:
            await claude_start()
        except OSError as ex:
            log.warning("[claude] MCP server not started: %s", ex)
    if args.demo:
        asyncio.create_task(demo_devices())
    else:
        for section in sources:
            start(section)
    await asyncio.Event().wait()


def memory_mb() -> tuple[float, float] | None:
    """Current and highest memory use of the bridge in MB (Linux /proc; Windows via psutil when installed)."""
    try:
        with open("/proc/self/status", encoding="ascii") as f:
            st = dict(line.split(":", 1) for line in f if ":" in line)
        return int(st["VmRSS"].split()[0]) / 1024, int(st["VmHWM"].split()[0]) / 1024
    except (OSError, KeyError, ValueError):
        pass
    try:
        import psutil  # type: ignore
        info = psutil.Process().memory_info()
        return info.rss / 1048576, getattr(info, "peak_wset", info.rss) / 1048576
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- CLI

async def check_fglair() -> None:
    """Quick test of the FGLair login in config.json."""
    cfg = load_config()
    if not fglair_configured(cfg.get("fglair") or {}):
        print("FGLair: not set up yet.")
        return
    import aiohttp
    fg = FGLair(cfg)
    async with aiohttp.ClientSession() as session:
        fg.api = fg._new_api(session)
        await fg.api.async_sign_in()
        await fg._sync()
    print(f"FGLair OK, {len(fg.devices)} air conditioner(s):")
    for d in REG.devices.values():
        if d["type"] == "aircon":
            s = d["state"]
            print(f"  {d['name']} model={s.get('model')} online={d['online']} mode={s.get('mode')} "
                  f"setpoint={s.get('setpoint')} indoor={s.get('temperature')} outdoor={s.get('outdoorTemperature')} "
                  f"fan={s.get('fan')} modes={s.get('supportedModes')}")


async def check_all() -> None:
    for name, fn in (("AEG", check_aeg), ("FGLair", check_fglair)):
        try:
            await fn()
        except Exception as ex:  # noqa: BLE001
            print(f"{name} ERROR: {ex}")


async def check_aeg() -> None:
    """Quick test of the Electrolux credentials in config.json."""
    e = (load_config().get("electrolux") or {})
    if not aeg_configured(e):
        print("AEG: not set up yet.")
        return
    from electrolux_group_developer_sdk.auth.token_manager import TokenManager
    from electrolux_group_developer_sdk.client.appliance_client import ApplianceClient
    cfg = load_config()
    holder = Electrolux(cfg)
    tm = TokenManager(e["access_token"], e["refresh_token"], e["api_key"], on_token_update=holder._on_tokens)
    client = ApplianceClient(tm, external_user_agent=f"StoeckieBridge/{VERSION}")
    apps = await client.get_appliances()
    print(f"AEG OK, {len(apps)} appliance(s):")
    for a in apps:
        st = await client.get_appliance_state(a.applianceId)
        rep = (st.properties or {}).get("reported", {}) or {}
        print(f"  {a.applianceName} type={a.applianceType} connection={st.connectionState} "
              f"status={rep.get('applianceState')} phase={rep.get('cyclePhase')} timeToEnd={rep.get('timeToEnd')}")


def setup_logging(verbose: bool) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    # one file per day, a week kept (bridge.log.2026-11-14, ...), so a problem can still be looked up days later
    fh = logging.handlers.TimedRotatingFileHandler(LOG_FILE, when="midnight", backupCount=LOG_DAYS, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if sys.stdout is not None:  # pythonw has no console
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)
    # httpx logs every request (the Echo live events ping twice a minute), alexapy every retry (its "Giving up" stays)
    for noisy in ("aiohttp.access", "tinytuya", "httpx", "alexapy.alexaapi"):  # tinytuya debug lines can carry a local key
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main() -> None:
    p = argparse.ArgumentParser(description="Stoeckie Bridge")
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--demo", action="store_true", help="fake devices, for testing the driver")
    p.add_argument("--check", action="store_true", help="test the AEG and FGLair logins, list appliances and exit")
    p.add_argument("--samsung-probe", metavar="IP", help="check if a Samsung appliance accepts a local session")
    args = p.parse_args()
    if args.samsung_probe:
        sys.exit(samsung_probe(args.samsung_probe))
    setup_logging(args.verbose)
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    if args.check:
        asyncio.run(check_all())
    else:
        asyncio.run(serve(args))


if __name__ == "__main__":
    main()
