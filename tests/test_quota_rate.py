import json
import time
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from monitor.config import ConfigManager
from monitor.db import MonitorDB
from monitor.engine import MonitorEngine
from monitor.quota_rate import compute_quota_burn_rate
from monitor.server import create_app


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def _codex_record(ts: float, p_used: float, s_used: float, p_reset: float, s_reset: float) -> str:
    return json.dumps(
        {
            "timestamp": _iso(ts),
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "rate_limits": {
                    "limit_id": "codex",
                    "plan_type": "plus",
                    "primary": {"used_percent": p_used, "window_minutes": 300, "resets_at": p_reset},
                    "secondary": {"used_percent": s_used, "window_minutes": 10080, "resets_at": s_reset},
                },
            },
        }
    )


def test_burn_rate_active_eta_and_runs_out_before_reset():
    now = 1_800_000_000.0
    # 5h window: dropped 10% in 10 minutes -> 1.0%/min, 30% left -> 30 min ETA; resets in 120 min -> runs out before reset!
    res = compute_quota_burn_rate(
        [
            (now - 660, 40.0, now + 7200),
            (now - 360, 35.0, now + 7200),
            (now - 60, 30.0, now + 7200),
        ],
        now=now,
        window_key="primary",
        window_minutes=300,
        current_remaining=30.0,
        current_resets_at=now + 7200,
        current_observed_at=now - 60,
    )
    assert res["status"] == "active"
    assert res["pct_per_min"] == 1.0
    assert res["delta_pct"] == 10.0
    assert res["span_minutes"] == 10.0
    assert res["eta_minutes"] == 30.0
    assert res["runs_out_before_reset"] is True

    # Slower rate: 1% in 10 min -> 0.1%/min, 80% left -> 800 min ETA; resets in 120 min -> safe until reset
    res_safe = compute_quota_burn_rate(
        [
            (now - 660, 81.0, now + 7200),
            (now - 60, 80.0, now + 7200),
        ],
        now=now,
        window_key="Five Hour",
        current_remaining=80.0,
        current_resets_at=now + 7200,
        current_observed_at=now - 60,
    )
    assert res_safe["status"] == "active"
    assert res_safe["pct_per_min"] == 0.1
    assert res_safe["eta_minutes"] == 800.0
    assert res_safe["runs_out_before_reset"] is False


def test_burn_rate_ignores_previous_cycle_across_reset_and_handles_idle_and_short_span():
    now = 1_800_000_000.0
    # Old cycle ended at 12% remaining with old reset; new cycle started at 100% -> 94% in 6 min -> 1.0%/min
    res = compute_quota_burn_rate(
        [
            (now - 1200, 12.0, now - 900),
            (now - 420, 100.0, now + 10000),
            (now - 60, 94.0, now + 10000),
        ],
        now=now,
        window_key="Five Hour",
        current_remaining=94.0,
        current_resets_at=now + 10000,
        current_observed_at=now - 60,
    )
    assert res["status"] == "active"
    assert res["pct_per_min"] == 1.0
    assert res["delta_pct"] == 6.0

    # Idle (> 30 min since latest sample) preserves last rate under status="idle"
    res_idle = compute_quota_burn_rate(
        [
            (now - 4200, 50.0, now + 10000),
            (now - 3600, 44.0, now + 10000),
        ],
        now=now,
        window_key="primary",
        window_minutes=300,
        current_remaining=44.0,
        current_resets_at=now + 10000,
        current_observed_at=now - 3600,
    )
    assert res_idle["status"] == "idle"
    assert res_idle["pct_per_min"] == 0.6
    assert res_idle["eta_minutes"] is None

    # Too close (< 30s span) -> insufficient
    res_short = compute_quota_burn_rate(
        [
            (now - 20, 95.0, now + 10000),
            (now - 5, 94.0, now + 10000),
        ],
        now=now,
        window_key="primary",
        window_minutes=300,
        current_remaining=94.0,
        current_resets_at=now + 10000,
        current_observed_at=now - 5,
    )
    assert res_short["status"] == "insufficient"
    assert res_short["pct_per_min"] is None


def test_snapshot_exposes_codex_and_antigravity_quota_rates_and_backfills(tmp_path: Path):
    cfg = ConfigManager(data_dir=tmp_path / "data")
    cfg.update(
        {
            "tokens": {
                "codex_home": str(tmp_path / "codex"),
                "antigravity_home": str(tmp_path / "agy"),
                "tokentracker_home": str(tmp_path / "tt"),
            }
        }
    )
    db = MonitorDB(tmp_path / "data" / "monitor.db")
    now = int(time.time())
    session_file = tmp_path / "codex" / "sessions" / "active.jsonl"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    # 5h used: 40 -> 46 in 10 min (0.6%/min); 7d used: 20 -> 21 in 10 min (0.1%/min)
    session_file.write_text(
        "\n".join(
            [
                _codex_record(now - 660, 40.0, 20.0, now + 7200, now + 400000),
                _codex_record(now - 60, 46.0, 21.0, now + 7200, now + 400000),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # Simulate an upgraded DB whose cursor already has codex_quota_checked=True
    st = session_file.stat()
    db.set_cursor(
        str(session_file.resolve()),
        mtime_ns=st.st_mtime_ns,
        file_size=st.st_size,
        byte_offset=st.st_size,
        extra={"codex_quota_checked": True},
    )
    db.save_codex_quota(
        {
            "source": "codex_session",
            "observed_at": now - 60,
            "plan_type": "plus",
            "windows": [
                {"key": "primary", "window_minutes": 300, "remaining_pct": 54.0, "resets_at": now + 7200},
                {"key": "secondary", "window_minutes": 10080, "remaining_pct": 79.0, "resets_at": now + 400000},
            ],
        }
    )
    # Clear quota_history to verify one-time backfill populates it from recent session tails
    with db._lock:
        db._conn.execute("DELETE FROM quota_history WHERE provider = 'codex'")
        db._conn.commit()

    # Also seed two Antigravity observations 10 minutes apart
    db.save_antigravity_quota(
        {
            "source": "antigravity_cli",
            "observed_at": now - 660,
            "groups": [
                {
                    "name": "Gemini Models",
                    "windows": [
                        {"period": "Weekly", "remaining_pct": 98.0, "resets_at": now + 500000},
                        {"period": "Five Hour", "remaining_pct": 95.0, "resets_at": now + 10000},
                    ],
                }
            ],
        }
    )
    db.save_antigravity_quota(
        {
            "source": "antigravity_cli",
            "observed_at": now - 60,
            "groups": [
                {
                    "name": "Gemini Models",
                    "windows": [
                        {"period": "Weekly", "remaining_pct": 97.0, "resets_at": now + 500000},
                        {"period": "Five Hour", "remaining_pct": 90.0, "resets_at": now + 10000},
                    ],
                }
            ],
        }
    )

    engine = MonitorEngine(cfg, db)
    engine._probe_snapshot = {"offline_history_mode": False}
    engine._antigravity_quota_status = "current"

    with TestClient(create_app(cfg, db, engine, start_background=False)) as client:
        client.post("/api/actions/refresh-tokens").raise_for_status()
        snap = client.get("/api/snapshot").json()
        rates = snap["quota_rates"]

        assert rates["codex"]["primary"]["status"] == "active"
        assert rates["codex"]["primary"]["pct_per_min"] == 0.6
        assert rates["codex"]["primary"]["runs_out_before_reset"] is True
        assert rates["codex"]["secondary"]["status"] == "active"
        assert rates["codex"]["secondary"]["pct_per_min"] == 0.1

        gem = rates["antigravity"]["gemini models"]
        assert gem["Five Hour"]["status"] == "active"
        assert gem["Five Hour"]["pct_per_min"] == 0.5
        assert gem["Weekly"]["status"] == "active"
        assert gem["Weekly"]["pct_per_min"] == 0.1
    db.close()
