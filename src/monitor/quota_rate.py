"""Burn-rate (%/min) and ETA estimation for Codex and Antigravity quota windows."""

from __future__ import annotations

from typing import Any, Iterable


SHORT_LOOKBACK_SEC = 1800.0     # 30 minutes for 5h / daily windows
SHORT_FALLBACK_SEC = 3600.0     # 60 minutes fallback
WEEKLY_LOOKBACK_SEC = 7200.0    # 2 hours for weekly windows (coarser 1% ticks)
WEEKLY_FALLBACK_SEC = 86400.0   # 24 hours fallback for weekly windows
MIN_SPAN_SEC = 30.0             # Avoid noisy rates from sub-30s bursts
ACTIVE_IDLE_SEC = 1800.0        # Mark idle if no new observation for 30 min
RESET_DRIFT_TOLERANCE_SEC = 120.0


def _is_weekly_window(window_key: str, window_minutes: float | None = None) -> bool:
    if window_minutes is not None and window_minutes >= 2880:
        return True
    low = str(window_key or "").strip().lower()
    return low in ("secondary", "weekly") or "week" in low


def _extract_current_cycle(
    samples: list[tuple[float, float, float | None]],
    latest_resets_at: float | None,
) -> list[tuple[float, float, float | None]]:
    """Keep only the contiguous tail belonging to the latest quota cycle (no resets/refills)."""
    if not samples:
        return []
    ordered = sorted(samples, key=lambda s: s[0])
    cycle = [ordered[-1]]
    anchor_reset = latest_resets_at if latest_resets_at is not None else ordered[-1][2]
    next_rem = ordered[-1][1]

    for idx in range(len(ordered) - 2, -1, -1):
        ts, rem, r_at = ordered[idx]
        if anchor_reset is not None and r_at is not None and abs(r_at - anchor_reset) > RESET_DRIFT_TOLERANCE_SEC:
            break
        # If remaining_pct jumped up significantly, a reset/refill occurred between idx and idx+1
        if rem < next_rem - 0.5:
            break
        cycle.append((ts, rem, r_at))
        next_rem = rem
        if anchor_reset is None and r_at is not None:
            anchor_reset = r_at

    cycle.reverse()
    return cycle


def compute_quota_burn_rate(
    samples: Iterable[tuple[float, float, float | None]],
    *,
    now: float,
    window_key: str,
    window_minutes: float | None = None,
    current_remaining: float | None = None,
    current_resets_at: float | None = None,
    current_observed_at: float | None = None,
) -> dict[str, Any]:
    """Compute consumption rate (%/min) and ETA for a single quota window."""
    if current_resets_at is not None and current_resets_at <= now:
        return {
            "status": "awaiting_update",
            "pct_per_min": None,
            "delta_pct": None,
            "span_minutes": None,
            "sample_count": 0,
            "latest_ts": current_observed_at,
            "eta_minutes": None,
            "runs_out_before_reset": False,
        }

    pts: list[tuple[float, float, float | None]] = [
        (float(ts), float(rem), float(rat) if rat is not None else None)
        for ts, rem, rat in samples
        if ts is not None and rem is not None and float(ts) <= now + 5.0
    ]
    if current_observed_at is not None and current_remaining is not None:
        if not pts or abs(pts[-1][0] - float(current_observed_at)) > 0.5:
            pts.append((float(current_observed_at), float(current_remaining), float(current_resets_at) if current_resets_at is not None else None))

    cycle = _extract_current_cycle(pts, current_resets_at)
    if len(cycle) < 2:
        return {
            "status": "insufficient",
            "pct_per_min": None,
            "delta_pct": None,
            "span_minutes": None,
            "sample_count": len(cycle),
            "latest_ts": cycle[-1][0] if cycle else current_observed_at,
            "eta_minutes": None,
            "runs_out_before_reset": False,
        }

    latest_ts, latest_rem, latest_reset = cycle[-1]
    effective_reset = current_resets_at if current_resets_at is not None else latest_reset
    effective_rem = float(current_remaining) if current_remaining is not None else latest_rem

    is_weekly = _is_weekly_window(window_key, window_minutes)
    primary_lb = WEEKLY_LOOKBACK_SEC if is_weekly else SHORT_LOOKBACK_SEC
    fallback_lb = WEEKLY_FALLBACK_SEC if is_weekly else SHORT_FALLBACK_SEC

    # Prefer oldest sample within primary lookback window that satisfies MIN_SPAN_SEC
    in_primary = [s for s in cycle[:-1] if (latest_ts - s[0]) <= primary_lb]
    base = next((s for s in in_primary if (latest_ts - s[0]) >= MIN_SPAN_SEC), None)
    if base is None:
        # Fallback: pick the newest sample within fallback_lb that satisfies MIN_SPAN_SEC
        in_fallback = [s for s in cycle[:-1] if MIN_SPAN_SEC <= (latest_ts - s[0]) <= fallback_lb]
        base = in_fallback[-1] if in_fallback else None

    if base is None:
        return {
            "status": "insufficient",
            "pct_per_min": None,
            "delta_pct": None,
            "span_minutes": round((latest_ts - cycle[0][0]) / 60.0, 2),
            "sample_count": len(cycle),
            "latest_ts": latest_ts,
            "eta_minutes": None,
            "runs_out_before_reset": False,
        }

    base_ts, base_rem, _ = base
    span_sec = latest_ts - base_ts
    span_min = span_sec / 60.0
    delta_pct = max(0.0, base_rem - effective_rem)
    pct_per_min = round(delta_pct / span_min, 4) if span_min > 0 else 0.0
    window_samples = sum(1 for s in cycle if s[0] >= base_ts)

    is_idle = (now - latest_ts) > ACTIVE_IDLE_SEC
    status = "idle" if is_idle else "active"

    eta_minutes: float | None = None
    runs_out_before_reset = False
    if status == "active" and pct_per_min > 0 and effective_rem > 0:
        eta_minutes = round(effective_rem / pct_per_min, 1)
        if effective_reset is not None and (now + eta_minutes * 60.0) < effective_reset:
            runs_out_before_reset = True

    return {
        "status": status,
        "pct_per_min": pct_per_min,
        "delta_pct": round(delta_pct, 2),
        "span_minutes": round(span_min, 1),
        "sample_count": window_samples,
        "latest_ts": latest_ts,
        "eta_minutes": eta_minutes,
        "runs_out_before_reset": runs_out_before_reset,
    }


def compute_all_quota_rates(
    db: Any,
    *,
    now: float,
    codex_observation: dict[str, Any] | None,
    antigravity_observation: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build structured burn-rate summary for Codex and Antigravity quota windows."""
    since_ts = now - WEEKLY_FALLBACK_SEC - 3600.0
    codex_rates: dict[str, Any] = {}
    if isinstance(codex_observation, dict):
        obs_at = codex_observation.get("observed_at")
        for w in codex_observation.get("windows") or []:
            wkey = str(w.get("key") or "")
            if not wkey:
                continue
            hist = db.get_quota_history("codex", "codex", wkey, since_ts=since_ts)
            codex_rates[wkey] = compute_quota_burn_rate(
                hist,
                now=now,
                window_key=wkey,
                window_minutes=w.get("window_minutes"),
                current_remaining=w.get("remaining_pct"),
                current_resets_at=w.get("resets_at"),
                current_observed_at=obs_at,
            )

    agy_rates: dict[str, dict[str, Any]] = {}
    if isinstance(antigravity_observation, dict):
        obs_at = antigravity_observation.get("observed_at")
        for group in antigravity_observation.get("groups") or []:
            gname = str(group.get("name") or "")
            gkey = gname.strip().lower()
            if not gkey:
                continue
            gmap: dict[str, Any] = {}
            for w in group.get("windows") or []:
                period = str(w.get("period") or "")
                if not period:
                    continue
                hist = db.get_quota_history("antigravity", gkey, period, since_ts=since_ts)
                gmap[period] = compute_quota_burn_rate(
                    hist,
                    now=now,
                    window_key=period,
                    current_remaining=w.get("remaining_pct"),
                    current_resets_at=w.get("resets_at"),
                    current_observed_at=obs_at,
                )
            if gmap:
                agy_rates[gkey] = gmap

    return {
        "codex": codex_rates,
        "antigravity": agy_rates,
    }
