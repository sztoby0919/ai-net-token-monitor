import plistlib
from pathlib import Path
from types import SimpleNamespace

from monitor import actions
from monitor.collectors import antigravity_quota, mihomo, processes, proxy_audit
from monitor.config import MonitorConfig


SCUTIL_SAMPLE_HTTPS = """<dictionary> {
  ExceptionsList : <array> {
    0 : 127.0.0.1
    1 : localhost
    2 : *.local
  }
  HTTPEnable : 1
  HTTPPort : 7890
  HTTPProxy : 127.0.0.1
  HTTPSEnable : 1
  HTTPSPort : 7890
  HTTPSProxy : 127.0.0.1
  ProxyAutoConfigEnable : 0
  SOCKSEnable : 1
  SOCKSPort : 7891
  SOCKSProxy : 127.0.0.1
}
"""

SCUTIL_SAMPLE_SOCKS_ONLY = """<dictionary> {
  HTTPEnable : 0
  HTTPSEnable : 0
  SOCKSEnable : 1
  SOCKSPort : 10808
  SOCKSProxy : 127.0.0.1
}
"""


def test_parse_scutil_proxy_output():
    res = proxy_audit.parse_scutil_proxy_output(SCUTIL_SAMPLE_HTTPS)
    assert res["source"] == "macos_scutil"
    assert res["enabled"] is True
    assert res["server"] == "127.0.0.1:7890"
    assert res["host"] == "127.0.0.1"
    assert res["port"] == 7890
    assert "127.0.0.1;localhost;*.local" == res["override"]

    socks = proxy_audit.parse_scutil_proxy_output(SCUTIL_SAMPLE_SOCKS_ONLY)
    assert socks["enabled"] is True
    assert socks["host"] == "127.0.0.1"
    assert socks["port"] == 10808

    disabled = proxy_audit.parse_scutil_proxy_output("<dictionary> {\n  HTTPEnable : 0\n  HTTPSEnable : 0\n}\n")
    assert disabled["enabled"] is False
    assert disabled["port"] is None


def test_macos_launchagent_startup_toggle(tmp_path: Path, monkeypatch):
    plist_file = tmp_path / "Library" / "LaunchAgents" / "com.ainettokenmonitor.agent.plist"
    monkeypatch.setattr(actions.sys, "platform", "darwin")
    monkeypatch.setattr(actions, "_macos_launchagent_path", lambda: plist_file)
    monkeypatch.setattr(actions.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))

    assert actions.is_startup_enabled() is False
    en = actions.set_startup_enabled(True)
    assert en["ok"] is True
    assert en["enabled"] is True
    assert plist_file.exists()
    data = plistlib.loads(plist_file.read_bytes())
    assert data["Label"] == actions.MACOS_LAUNCHAGENT_LABEL
    assert data["RunAtLoad"] is True
    assert "--background" in data["ProgramArguments"]
    assert actions.is_startup_enabled() is True

    dis = actions.set_startup_enabled(False)
    assert dis["ok"] is True
    assert dis["enabled"] is False
    assert not plist_file.exists()


def test_macos_mihomo_and_antigravity_cli_discovery(tmp_path: Path, monkeypatch):
    # macOS Mihomo config discovery under ~/Library/Application Support
    fl_cfg = tmp_path / "Library" / "Application Support" / "com.follow" / "clash" / "config.yaml"
    fl_cfg.parent.mkdir(parents=True)
    fl_cfg.write_text("external-controller: 127.0.0.1:9090\nsecret: test-sec\n", encoding="utf-8")

    monkeypatch.setattr(mihomo.sys, "platform", "darwin")
    monkeypatch.setattr(mihomo.Path, "home", lambda: tmp_path)
    cands = mihomo.discover_mihomo_controllers(
        MonitorConfig(),
        [{"name": "FlClash", "running": True}],
    )
    assert len(cands) == 1
    assert cands[0]["url"] == "http://127.0.0.1:9090"
    assert cands[0]["secret"] == "test-sec"

    # macOS Antigravity CLI discovery
    mac_agy = tmp_path / ".local" / "bin" / "agy"
    mac_agy.parent.mkdir(parents=True)
    mac_agy.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(antigravity_quota.os, "name", "posix")
    monkeypatch.setattr(antigravity_quota.sys, "platform", "darwin")
    monkeypatch.setattr(antigravity_quota.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(antigravity_quota.os, "access", lambda p, mode: True)
    assert antigravity_quota._find_cli() == mac_agy


def test_process_matching_strips_exe_for_macos_names():
    assert processes._match_process_name("ChatGPT", ["ChatGPT.exe"]) is True
    assert processes._match_process_name("Antigravity", ["Antigravity.exe"]) is True
    assert processes._match_process_name("language_server_macos_arm64", ["language_server_macos_arm64"]) is True
    assert processes._match_process_name("FlClashCore", ["FlClashCore.exe"]) is True
    assert processes._match_process_name("mihomo", ["mihomo.exe"]) is True
