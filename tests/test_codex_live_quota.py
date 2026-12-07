import time
from pathlib import Path

from fastapi.testclient import TestClient

from monitor.collectors.codex_live_quota import parse_codex_app_server_rate_limits
from monitor.config import ConfigManager
from monitor.db import MonitorDB
from monitor.engine import MonitorEngine
from monitor.server import create_app


def test_parse_codex_app_server_rate_limits_camelcase_and_by_limit_id():
    now = 1_800_000_000.0
    result = {
        "rateLimits": {
            "limitId": "other",
            "planType": "plus",
            "primary": {"usedPercent": 99, "windowDurationMins": 300, "resetsAt": int(now + 1000)},
        },
        "rateLimitsByLimitId": {
            "codex": {
                "limitId": "codex",
                "planType": "plus",
                "primary": {"usedPercent": 30, "windowDurationMins": 300, "resetsAt": int(now + 7200)},
                "secondary": {"usedPercent": 81, "windowDurationMins": 10080, "resetsAt": int(now + 400000)},
            }
        },
    }
    obs = parse_codex_app_server_rate_limits(result, observed_at=now)
    assert obs is not None
    assert obs["source"] == "codex_cli"
    assert obs["plan_type"] == "plus"
    assert obs["observed_at"] == now
    assert [w["key"] for w in obs["windows"]] == ["primary", "secondary"]
    assert [w["remaining_pct"] for w in obs["windows"]] == [70.0, 19.0]
    assert [w["window_minutes"] for w in obs["windows"]] == [300, 10080]


def test_refresh_codex_quota_endpoint_updates_live_quota_and_rates(tmp_path: Path, monkeypatch):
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
    now = time.time()

    # Pre-seed an earlier observation 10 minutes ago
    db.save_codex_quota(
        {
            "source": "codex_cli",
            "observed_at": now - 600,
            "plan_type": "plus",
            "windows": [
                {"key": "primary", "window_minutes": 300, "remaining_pct": 75.0, "resets_at": now + 10000},
                {"key": "secondary", "window_minutes": 10080, "remaining_pct": 20.0, "resets_at": now + 400000},
            ],
        }
    )

    def fake_live_read(codex_home):
        return (
            "current",
            {
                "source": "codex_cli",
                "observed_at": now,
                "plan_type": "plus",
                "windows": [
                    {"key": "primary", "window_minutes": 300, "remaining_pct": 70.0, "resets_at": now + 10000},
                    {"key": "secondary", "window_minutes": 10080, "remaining_pct": 19.0, "resets_at": now + 400000},
                ],
            },
        )

    monkeypatch.setattr("monitor.engine.read_codex_live_quota", fake_live_read)
    engine = MonitorEngine(cfg, db)
    engine._probe_snapshot = {"offline_history_mode": False}

    with TestClient(create_app(cfg, db, engine, start_background=False)) as client:
        resp = client.post("/api/actions/refresh-codex-quota")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["live_status"] == "current"
        assert body["codex_quota"]["source"] == "codex_cli"
        assert [w["remaining_pct"] for w in body["codex_quota"]["windows"]] == [70.0, 19.0]

        snap = client.get("/api/snapshot").json()
        assert snap["quota_rates"]["codex"]["primary"]["status"] == "active"
        assert snap["quota_rates"]["codex"]["primary"]["pct_per_min"] == 0.5
        assert snap["quota_rates"]["codex"]["secondary"]["pct_per_min"] == 0.1
    db.close()
