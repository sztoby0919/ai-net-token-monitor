import json
import subprocess
from pathlib import Path

from monitor.collectors import proxy_audit


def test_inspect_msix_proxy_prefers_win32_without_spawning_subprocess(tmp_path: Path, monkeypatch):
    pkg = "OpenAI.Codex_testpkg"
    (tmp_path / "Packages" / pkg / "SystemAppData" / "Helium").mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(proxy_audit.sys, "platform", "win32")
    monkeypatch.setattr(
        proxy_audit,
        "_read_msix_hive_win32",
        lambda _p: {"enabled": True, "server": "127.0.0.1:7890", "host": "127.0.0.1", "port": 7890, "method": "win32_appkey"},
    )

    def _forbid_subprocess(*_a, **_kw):
        raise AssertionError("subprocess.run must not be called when Win32 RegLoadAppKeyW succeeds")

    monkeypatch.setattr(proxy_audit.subprocess, "run", _forbid_subprocess)

    res = proxy_audit.inspect_msix_proxy(pkg)
    assert res["installed"] is True
    assert res["enabled"] is True
    assert res["port"] == 7890
    assert res["method"] == "win32_appkey"


def test_inspect_msix_proxy_windowless_fallback_never_uses_cmd_exe(tmp_path: Path, monkeypatch):
    pkg = "OpenAI.Codex_testpkg"
    (tmp_path / "Packages" / pkg / "SystemAppData" / "Helium").mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(proxy_audit.sys, "platform", "win32")
    monkeypatch.setattr(proxy_audit, "_read_msix_hive_win32", lambda _p: None)
    monkeypatch.setattr(
        proxy_audit,
        "_resolve_windowless_wininet_helper",
        lambda: (r"C:\Tools\pythonw.exe", [r"C:\Tools\launch.pyw", "--dump-wininet"]),
    )

    seen: list[tuple[list[str], dict]] = []

    def _fake_run(cmd, **kwargs):
        seen.append((cmd, kwargs))
        ps_script = cmd[-1]
        assert "cmd.exe" not in ps_script.lower()
        assert "pythonw.exe" in ps_script
        assert "--dump-wininet" in ps_script
        # Extract output path from "$out = '...';"
        out_str = ps_script.split("$out = '", 1)[1].split("';", 1)[0]
        Path(out_str).write_text(
            json.dumps({"ProxyEnable": 1, "ProxyServer": "http://user:pass@127.0.0.1:7897"}),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(proxy_audit.subprocess, "run", _fake_run)

    res = proxy_audit.inspect_msix_proxy(pkg)
    assert len(seen) == 1
    assert seen[0][1]["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
    assert res["enabled"] is True
    assert res["port"] == 7897
    assert "pass" not in res["server"]
    assert res["method"] == "Invoke-CommandInDesktopPackage(windowless)"
