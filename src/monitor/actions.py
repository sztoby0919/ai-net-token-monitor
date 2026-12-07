"""Explicit user-confirmed self-management actions (Windows Startup shortcut & macOS LaunchAgent)."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any

from .config import APP_ROOT

STARTUP_LNK_NAME = "AI-Net-Token-Monitor.lnk"
MACOS_LAUNCHAGENT_LABEL = "com.ainettokenmonitor.agent"


def _startup_lnk_path() -> Path:
    appdata = os.environ.get("APPDATA", "")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / STARTUP_LNK_NAME


def _macos_launchagent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{MACOS_LAUNCHAGENT_LABEL}.plist"


def is_startup_enabled() -> bool:
    if sys.platform == "win32":
        return _startup_lnk_path().exists()
    if sys.platform == "darwin":
        return _macos_launchagent_path().exists()
    return False


def resolve_macos_startup_program_args() -> tuple[list[str], str, dict[str, str]]:
    """Return (ProgramArguments, WorkingDirectory, EnvironmentVariables) for macOS LaunchAgent."""
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        return [str(exe), "--background"], str(exe.parent), {}

    venv_py = APP_ROOT / ".venv" / "bin" / "python"
    py_exe = str(venv_py) if venv_py.exists() else sys.executable
    env: dict[str, str] = {}
    src_dir = APP_ROOT / "src"
    if src_dir.exists():
        env["PYTHONPATH"] = str(src_dir)
    return [py_exe, "-m", "monitor", "--background"], str(APP_ROOT), env


def _set_macos_startup_enabled(enabled: bool) -> dict[str, Any]:
    plist_path = _macos_launchagent_path()
    if not enabled:
        try:
            if plist_path.exists():
                subprocess.run(
                    ["launchctl", "unload", str(plist_path)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
            plist_path.unlink(missing_ok=True)
            return {"ok": True, "enabled": False, "path": str(plist_path), "message": "已关闭 macOS 开机自启。"}
        except OSError as e:
            return {"ok": False, "enabled": plist_path.exists(), "message": f"关闭失败：{e}"}

    prog_args, workdir, env_vars = resolve_macos_startup_program_args()
    plist_obj: dict[str, Any] = {
        "Label": MACOS_LAUNCHAGENT_LABEL,
        "ProgramArguments": prog_args,
        "WorkingDirectory": workdir,
        "RunAtLoad": True,
        "KeepAlive": False,
    }
    if env_vars:
        plist_obj["EnvironmentVariables"] = env_vars
    try:
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_path.write_bytes(plistlib.dumps(plist_obj))
        subprocess.run(
            ["launchctl", "load", str(plist_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            check=False,
        )
        return {"ok": True, "enabled": True, "path": str(plist_path), "message": "已开启 macOS 开机自启（LaunchAgent）。"}
    except Exception as e:
        return {"ok": False, "enabled": plist_path.exists(), "message": str(e)}


def resolve_startup_command() -> tuple[str, str, str]:
    """Return (target_path, arguments, working_dir) without relying on .vbs."""
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        return str(exe), "--background", str(exe.parent)

    pythonw = APP_ROOT / ".venv" / "Scripts" / "pythonw.exe"
    launcher = APP_ROOT / "launch.pyw"
    if pythonw.exists() and launcher.exists():
        return str(pythonw), f'"{launcher}" --background', str(APP_ROOT)
    return sys.executable, f'"{launcher}" --background', str(APP_ROOT)


def set_startup_enabled(enabled: bool) -> dict[str, Any]:
    """Create or remove only this app's startup entry (Windows Startup shortcut or macOS LaunchAgent)."""
    if sys.platform == "darwin":
        return _set_macos_startup_enabled(enabled)
    if sys.platform != "win32":
        return {"ok": False, "enabled": False, "message": "开机自启开关仅支持 Windows 与 macOS 系统。"}
    lnk = _startup_lnk_path()
    if not enabled:
        try:
            lnk.unlink(missing_ok=True)
            return {"ok": True, "enabled": False, "path": str(lnk), "message": "已关闭开机自启。"}
        except OSError as e:
            return {"ok": False, "enabled": lnk.exists(), "message": f"关闭失败：{e}"}

    target, args, workdir = resolve_startup_command()
    if not Path(target).exists():
        return {"ok": False, "enabled": False, "message": f"未找到启动程序：{target}"}

    def _ps_quote(s: str) -> str:
        return s.replace("'", "''")

    ps = (
        "$s = New-Object -ComObject WScript.Shell; "
        f"$sc = $s.CreateShortcut('{_ps_quote(str(lnk))}'); "
        f"$sc.TargetPath = '{_ps_quote(target)}'; "
        f"$sc.Arguments = '{_ps_quote(args)}'; "
        f"$sc.WorkingDirectory = '{_ps_quote(workdir)}'; "
        "$sc.Description = 'AI Net & Token Monitor'; "
        "$sc.Save()"
    )
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=creation_flags,
        )
        if proc.returncode != 0:
            return {"ok": False, "enabled": lnk.exists(), "message": proc.stderr.strip() or "创建快捷方式失败"}
        return {"ok": True, "enabled": True, "path": str(lnk), "message": "已开启开机自启（直连程序启动，不依赖 .vbs）。"}
    except Exception as e:
        return {"ok": False, "enabled": lnk.exists(), "message": str(e)}
