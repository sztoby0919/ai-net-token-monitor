import sys
from pathlib import Path

from monitor import config as cfg_mod


def test_frozen_data_dir_localappdata_portable_flag_and_legacy_migration(tmp_path: Path, monkeypatch):
    app_dir = tmp_path / "测试目录 AI 监控"
    app_dir.mkdir(parents=True)
    fake_exe = app_dir / "AI-Monitor.exe"
    fake_exe.write_bytes(b"exe")
    local_app = tmp_path / "LocalAppData"

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))

    # 1. Legacy data/ next to exe migrates seamlessly to %LOCALAPPDATA%\AINetTokenMonitor
    legacy = app_dir / "data"
    legacy.mkdir()
    (legacy / "monitor.db").write_bytes(b"sqlite-db-content")
    (legacy / "config.json").write_text('{"retention_days": 45}', encoding="utf-8")

    resolved = cfg_mod.get_default_data_dir()
    assert resolved == local_app / "AINetTokenMonitor"
    assert (resolved / "monitor.db").read_bytes() == b"sqlite-db-content"
    assert (resolved / "config.json").read_text(encoding="utf-8") == '{"retention_days": 45}'

    # 2. portable.flag overrides back to app_dir/data
    (app_dir / "portable.flag").write_text("", encoding="utf-8")
    assert cfg_mod.get_default_data_dir() == app_dir / "data"
