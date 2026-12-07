"""Read shared model quotas from Antigravity's official non-interactive CLI."""

from __future__ import annotations

import datetime
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ..codex_quota import quota_timestamp

logger = logging.getLogger(__name__)

POLL_SECONDS = 300
RETRY_SECONDS = 20
PRINT_TIMEOUT = "45s"
COMMAND_TIMEOUT = 120
_PERCENT = re.compile(r"[0-9]+(?:\.[0-9]+)?\s*%")
_RE_CLI_AUTH_EMAIL = re.compile(
    r"(?:applyAuthResult:\s*email=|OAuth:\s*authenticated successfully as\s+)([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"
)
_RE_DESKTOP_VALIDATED_LOGIN = re.compile(
    r"I(\d{2})(\d{2})\s+(\d{2}):(\d{2}):(\d{2})\.\d+.*\[auth-login\].*done.*last_step=validated"
)
_DESKTOP_LOGIN_CACHE: dict[str, tuple[int, int, float | None]] = {}


def _hidden_startupinfo() -> Any:
    if sys.platform != "win32":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return si


def _find_cli() -> Path | None:
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            return None
        installed = Path(local_app_data) / "agy" / "bin" / "agy.exe"
        return installed if installed.is_absolute() and installed.is_file() else None

    if sys.platform == "darwin":
        home = Path.home()
        candidates = [
            home / ".local" / "bin" / "agy",
            home / "Library" / "Application Support" / "agy" / "bin" / "agy",
            Path("/opt/homebrew/bin/agy"),
            Path("/usr/local/bin/agy"),
            Path("/Applications/Antigravity.app/Contents/Resources/bin/agy"),
        ]
        for cand in candidates:
            if cand.is_file() and os.access(cand, os.X_OK):
                return cand
        found = shutil.which("agy")
        return Path(found) if found else None

    found = shutil.which("agy")
    return Path(found) if found else None


def read_cli_account_email(
    started_at: float | None = None,
    cli_log_path: Path | None = None,
) -> str | None:
    """Read non-secret authenticated email logged by the latest `agy.exe` run (never reads credentials)."""
    path = cli_log_path or (Path.home() / ".gemini" / "antigravity-cli" / "cli.log")
    try:
        st = path.stat()
    except OSError:
        return None
    if started_at is not None and st.st_mtime < started_at - 2.0:
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    matches = _RE_CLI_AUTH_EMAIL.findall(text)
    if not matches:
        return None
    return matches[-1].strip().lower()


def read_desktop_last_login_ts(log_path: Path | None = None) -> float | None:
    """Read timestamp of latest validated Antigravity Desktop login from language_server.log (cached by mtime/size)."""
    if log_path is None:
        if sys.platform == "win32":
            appdata = os.environ.get("APPDATA", "")
            if not appdata:
                return None
            log_path = Path(appdata) / "Antigravity" / "logs" / "language_server.log"
        elif sys.platform == "darwin":
            log_path = Path.home() / "Library" / "Application Support" / "Antigravity" / "logs" / "language_server.log"
        else:
            log_path = Path.home() / ".config" / "Antigravity" / "logs" / "language_server.log"
    try:
        st = log_path.stat()
    except OSError:
        return None
    key = str(log_path)
    cached = _DESKTOP_LOGIN_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]

    latest_ts: float | None = None
    try:
        with log_path.open("rb") as fh:
            if st.st_size > 8 * 1024 * 1024:
                fh.seek(st.st_size - 8 * 1024 * 1024)
                fh.readline()
            tail_text = fh.read().decode("utf-8", errors="replace")
        file_dt = datetime.datetime.fromtimestamp(st.st_mtime)
        for m in _RE_DESKTOP_VALIDATED_LOGIN.finditer(tail_text):
            mo, dy, hh, mm, ss = (int(m.group(i)) for i in range(1, 6))
            yr = file_dt.year
            try:
                cand = datetime.datetime(yr, mo, dy, hh, mm, ss)
                if cand.timestamp() > st.st_mtime + 86400:
                    cand = datetime.datetime(yr - 1, mo, dy, hh, mm, ss)
                ts = cand.timestamp()
                if latest_ts is None or ts > latest_ts:
                    latest_ts = ts
            except ValueError:
                continue
    except OSError:
        return None

    _DESKTOP_LOGIN_CACHE[key] = (st.st_mtime_ns, st.st_size, latest_ts)
    return latest_ts


def parse_antigravity_quota(report: str, observed_at: float) -> dict[str, Any] | None:
    groups: dict[str, dict[str, Any]] = {}
    for line in report.lstrip("\ufeff").splitlines():
        fields = [field.strip() for field in line.split("\t")]
        if len(fields) != 4:
            continue
        name, bucket, percent, reset = fields
        period = bucket.removesuffix(" Limit Remaining")
        if not name or not period or period == bucket or not _PERCENT.fullmatch(percent):
            continue
        remaining = float(percent[:-1])
        if not 0 <= remaining <= 100:
            continue
        windows = groups.setdefault(name, {})
        windows[period] = {
            "period": period,
            "remaining_pct": remaining,
            "resets_at": quota_timestamp(reset),
        }
    if not groups:
        return None
    return {
        "source": "antigravity_cli",
        "observed_at": observed_at,
        "groups": [{"name": name, "windows": list(windows.values())} for name, windows in groups.items()],
    }


def read_antigravity_quota() -> tuple[str, dict[str, Any] | None]:
    cli = _find_cli()
    if cli is None:
        return "cli_missing", None
    wall_start = time.time()
    t0 = time.monotonic()
    try:
        result = subprocess.run(
            [str(cli), "--print-timeout", PRINT_TIMEOUT, "--print", "/usage"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cli.parent,
            timeout=COMMAND_TIMEOUT,
            startupinfo=_hidden_startupinfo(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except subprocess.TimeoutExpired:
        logger.warning("Antigravity CLI /usage timed out after %.1fs (limit=%ss)", time.monotonic() - t0, COMMAND_TIMEOUT)
        return "unavailable", None
    except OSError as exc:
        logger.warning("Antigravity CLI /usage launch error: %s", exc)
        return "unavailable", None
    if result.returncode != 0:
        err_snip = (result.stderr or b"").decode("utf-8", errors="replace").strip()[:200]
        logger.warning(
            "Antigravity CLI /usage exited rc=%s after %.1fs%s",
            result.returncode,
            time.monotonic() - t0,
            f": {err_snip}" if err_snip else "",
        )
        return "unavailable", None
    observation = parse_antigravity_quota((result.stdout or b"").decode("utf-8", errors="replace"), time.time())
    if observation is None:
        logger.warning("Antigravity CLI /usage returned unparseable output after %.1fs", time.monotonic() - t0)
        return "unavailable", None
    account_email = read_cli_account_email(started_at=wall_start)
    if account_email:
        observation["account_email"] = account_email
    return "current", observation


def describe_antigravity_quota(
    status: str,
    observation: dict[str, Any] | None,
    *,
    now: float,
    offline: bool,
    desktop_login_ts: float | None = None,
) -> dict[str, Any]:
    if observation is None:
        return {"status": status, "observation": None}
    age = now - observation["observed_at"]
    historical = offline or status != "current" or not 0 <= age <= POLL_SECONDS + COMMAND_TIMEOUT
    groups = []
    for group in observation["groups"]:
        windows = []
        for window in group["windows"]:
            reset = window["resets_at"]
            if reset is not None and reset <= now:
                window_status = "awaiting_update"
            else:
                window_status = "historical" if historical else "current"
            windows.append({**window, "status": window_status})
        groups.append({**group, "windows": windows})
    out_obs: dict[str, Any] = {**observation, "historical": historical, "groups": groups}
    if desktop_login_ts is not None and observation.get("account_email"):
        first_seen = observation.get("account_first_seen_at") or observation.get("observed_at")
        if first_seen is not None and float(desktop_login_ts) > float(first_seen) + 60.0:
            out_obs["desktop_login_newer"] = True
            out_obs["desktop_login_ts"] = float(desktop_login_ts)
        else:
            out_obs["desktop_login_newer"] = False
    return {"status": status, "observation": out_obs}
