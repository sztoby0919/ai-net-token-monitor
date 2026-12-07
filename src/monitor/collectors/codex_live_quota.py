"""Read live Codex subscription rate limits via official `codex app-server --stdio`."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from ..codex_quota import normalize_codex_quota

logger = logging.getLogger(__name__)

POLL_SECONDS = 300
RETRY_SECONDS = 20
COMMAND_TIMEOUT = 35


def _hidden_startupinfo() -> Any:
    if sys.platform != "win32":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return si


def _resolve_npm_native_codex(base_dir: Path) -> list[str] | None:
    """Resolve native codex.exe or [node.exe, codex.js] under an npm prefix dir without cmd.exe."""
    pkg_root = base_dir / "node_modules" / "@openai" / "codex"
    native_candidates = [
        pkg_root / "node_modules" / "@openai" / "codex-win32-x64" / "vendor" / "x86_64-pc-windows-msvc" / "bin" / "codex.exe",
        pkg_root / "node_modules" / "@openai" / "codex-win32-arm64" / "vendor" / "aarch64-pc-windows-msvc" / "bin" / "codex.exe",
        base_dir / "node_modules" / "@openai" / "codex-win32-x64" / "vendor" / "x86_64-pc-windows-msvc" / "bin" / "codex.exe",
    ]
    for exe in native_candidates:
        if exe.is_file():
            return [str(exe)]
    codex_js = pkg_root / "bin" / "codex.js"
    if codex_js.is_file():
        node_exe = base_dir / "node.exe"
        if node_exe.is_file():
            return [str(node_exe), str(codex_js)]
        found_node = shutil.which("node")
        if found_node:
            return [found_node, str(codex_js)]
    return None


def find_codex_command() -> list[str] | None:
    """Locate the official Codex CLI executable without relying on cmd.exe wrappers."""
    which_codex = shutil.which("codex")
    if which_codex:
        p = Path(which_codex)
        low_suf = p.suffix.lower()
        if low_suf in (".cmd", ".bat", ".ps1"):
            resolved = _resolve_npm_native_codex(p.parent)
            if resolved:
                return resolved
        elif p.is_file():
            return [str(p)]

    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "")
        candidates = [Path(appdata) / "npm"] if appdata else []
        node_path = shutil.which("node")
        if node_path:
            candidates.append(Path(node_path).parent)
        for base in candidates:
            resolved = _resolve_npm_native_codex(base)
            if resolved:
                return resolved
    return None


def _camel_window_to_snake(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    used = raw.get("usedPercent", raw.get("used_percent"))
    if used is not None:
        out["used_percent"] = used
    mins = raw.get("windowDurationMins", raw.get("window_minutes"))
    if mins is not None:
        out["window_minutes"] = mins
    secs = raw.get("limitWindowSeconds", raw.get("limit_window_seconds"))
    if secs is not None:
        out["limit_window_seconds"] = secs
    resets = raw.get("resetsAt", raw.get("resets_at", raw.get("resetAt", raw.get("reset_at"))))
    if resets is not None:
        out["resets_at"] = resets
    return out or None


def parse_codex_app_server_rate_limits(
    result_obj: Any, observed_at: float
) -> dict[str, Any] | None:
    """Convert `account/rateLimits/read` JSON-RPC result into a standard Codex quota observation."""
    if not isinstance(result_obj, dict):
        return None
    by_id = result_obj.get("rateLimitsByLimitId")
    rl = None
    if isinstance(by_id, dict) and isinstance(by_id.get("codex"), dict):
        rl = by_id["codex"]
    elif isinstance(result_obj.get("rateLimits"), dict):
        cand = result_obj["rateLimits"]
        if cand.get("limitId", cand.get("limit_id")) in (None, "codex"):
            rl = cand
    if not isinstance(rl, dict):
        return None

    snake_raw = {
        "plan_type": rl.get("planType", rl.get("plan_type")),
        "primary": _camel_window_to_snake(rl.get("primary")),
        "secondary": _camel_window_to_snake(rl.get("secondary")),
    }
    return normalize_codex_quota(snake_raw, observed_at, "codex_cli")


def read_codex_live_quota(
    codex_home: Path | None = None,
    timeout_sec: float = COMMAND_TIMEOUT,
) -> tuple[str, dict[str, Any] | None]:
    """Query live Codex rate limits via official `codex app-server --stdio` without consuming tokens."""
    cmd_prefix = find_codex_command()
    if not cmd_prefix:
        return "cli_missing", None

    env = os.environ.copy()
    if codex_home is not None:
        env["CODEX_HOME"] = str(codex_home)

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            [*cmd_prefix, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            startupinfo=_hidden_startupinfo(),
            creationflags=creationflags,
        )
    except OSError as exc:
        logger.warning("Codex app-server launch error: %s", exc)
        return "unavailable", None

    timed_out = threading.Event()

    def _watchdog() -> None:
        timed_out.set()
        try:
            proc.kill()
        except Exception:
            pass

    timer = threading.Timer(max(1.0, float(timeout_sec)), _watchdog)
    timer.daemon = True
    timer.start()

    try:
        assert proc.stdin is not None and proc.stdout is not None
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "ai-net-token-monitor", "version": "1.0.0"},
                "capabilities": {},
            },
        }
        proc.stdin.write((json.dumps(init_req) + "\n").encode("utf-8"))
        proc.stdin.flush()

        # Wait for initialize response (id=1)
        got_init = False
        for _ in range(30):
            raw = proc.stdout.readline()
            if not raw:
                break
            try:
                msg = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                continue
            if isinstance(msg, dict) and msg.get("id") == 1:
                got_init = "error" not in msg
                break
        if not got_init or timed_out.is_set():
            logger.warning("Codex app-server initialize %s", "timed out" if timed_out.is_set() else "failed")
            return "unavailable", None

        initialized_notif = {"jsonrpc": "2.0", "method": "initialized", "params": {}}
        read_req = {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}}
        proc.stdin.write(
            (json.dumps(initialized_notif) + "\n" + json.dumps(read_req) + "\n").encode("utf-8")
        )
        proc.stdin.flush()

        result_payload = None
        for _ in range(40):
            raw = proc.stdout.readline()
            if not raw:
                break
            try:
                msg = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                continue
            if isinstance(msg, dict) and msg.get("id") == 2:
                if "error" not in msg:
                    result_payload = msg.get("result")
                break
        if timed_out.is_set() or result_payload is None:
            logger.warning("Codex app-server account/rateLimits/read %s", "timed out" if timed_out.is_set() else "failed")
            return "unavailable", None

        obs = parse_codex_app_server_rate_limits(result_payload, time.time())
        return ("current", obs) if obs is not None else ("unavailable", None)
    except Exception:
        return "unavailable", None
    finally:
        timer.cancel()
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
