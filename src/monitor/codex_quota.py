"""Normalize local Codex quota observations and describe their current status."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

LOW_QUOTA_PERCENT = 15
MAX_TIMESTAMP = 253402214400  # Last full UTC day representable by datetime.


def _number(value: Any, low: float, high: float) -> float | None:
    if type(value) in (int, float) and low <= value <= high:
        return value
    return None


def quota_timestamp(value: Any) -> float | None:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                return None
            value = parsed.timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    return _number(value, 1, MAX_TIMESTAMP)


def normalize_codex_quota(
    raw: Any, observed_at: Any, source: str
) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    observed_at = quota_timestamp(observed_at)
    windows = []
    for key in ("primary", "secondary"):
        window = raw.get(key)
        if not isinstance(window, dict):
            window = raw.get(f"{key}_window")
        if not isinstance(window, dict):
            continue
        used = _number(window.get("used_percent"), 0, 100)
        remaining = float(Decimal(100) - Decimal(str(used))) if used is not None else None
        minutes = _number(window.get("window_minutes"), 1, 525600)
        seconds = _number(window.get("limit_window_seconds"), 1, 31536000)
        if minutes is None and seconds is not None:
            minutes = seconds / 60
        resets_at = quota_timestamp(window.get("resets_at")) or quota_timestamp(window.get("reset_at"))
        if remaining is not None or minutes is not None or resets_at is not None:
            windows.append({
                "key": key,
                "window_minutes": minutes,
                "remaining_pct": remaining,
                "resets_at": resets_at,
            })
    if not any(window["remaining_pct"] is not None for window in windows):
        return None
    plan = raw.get("plan_type")
    return {
        "source": source,
        "observed_at": observed_at,
        "plan_type": plan if isinstance(plan, str) else None,
        "windows": windows,
    }


def describe_codex_quota(
    observation: dict[str, Any] | None, *, now: float, offline: bool
) -> dict[str, Any] | None:
    if observation is None:
        return None
    observed_at = observation["observed_at"]
    windows = []
    for window in observation["windows"]:
        reset = window["resets_at"]
        remaining = window["remaining_pct"]
        if reset is not None and reset <= now:
            status = "awaiting_update"
        elif remaining is None:
            status = "unknown"
        elif offline or observed_at is None or observed_at > now or reset is None:
            status = "historical"
        else:
            status = "current"
        windows.append({
            **window,
            "status": status,
            "is_low": status == "current" and remaining < LOW_QUOTA_PERCENT,
        })
    return {**observation, "windows": windows}
