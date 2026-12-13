"""Proxmox notifications: webhook -> one device "Proxmox Alerts" with a button per severity."""
import stoeckie_bridge as sb


def test_kind():
    for sev, kind in [("error", "error"), ("warning", "warning"), ("notice", "info"), ("unknown", "warning"), ("info", "info"), (None, "info")]:
        assert sb.pve_note_kind(sev) == kind


def test_fire_and_restore(monkeypatch):
    cfg = {"pve_notify": {"token": "x"}}
    monkeypatch.setattr(sb, "load_config", lambda: cfg)
    monkeypatch.setattr(sb, "REG", sb.Registry())
    dev = sb.pve_note_fire({"title": "vzdump backup status:\n failed", "severity": "error"})
    d = sb.REG.devices[dev]
    assert dev == "proxmox-alerts" and d["type"] == "proxmox_alerts" and d["name"] == "Proxmox Alerts"
    assert d["state"]["kind"] == "error" and "backup status: failed" in d["state"]["last"]
    monkeypatch.setattr(sb, "REG", sb.Registry())
    sb.pve_note_restore(cfg)
    assert sb.REG.devices[dev]["state"]["at"] == 0
