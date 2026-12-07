
import json
import time
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from monitor.config import ConfigManager
from monitor.db import MonitorDB
from monitor.engine import MonitorEngine
from monitor.server import create_app


def setup_monitor(path):
    config = ConfigManager(data_dir=path / "data")
    config.update({
        "tokens": {
            "codex_home": str(path / "codex"),
            "antigravity_home": str(path / "antigravity"),
            "tokentracker_home": str(path / "tokentracker"),
        }
    })
    db = MonitorDB(path / "data" / "monitor.db")
    return config, db


def connected_monitor(config, db, notify_cb=None):
    engine = MonitorEngine(config, db, notify_cb=notify_cb)
    engine._probe_snapshot = {"offline_history_mode": False}
    return engine


def iso(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat()


def record(observed, primary=None, secondary=None, limit_id="codex"):
    return json.dumps({
        "timestamp": iso(observed),
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "rate_limits": {
                "limit_id": limit_id, "plan_type": "plus",
                "primary": primary, "secondary": secondary,
            },
        },
    })


def write_session(path, *records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        for line in records:
            file.write(line + "\n")


def window(used, duration, reset):
    return {"used_percent": used, "window_minutes": duration, "resets_at": reset}


def test_dashboard_loads_quota_from_existing_log_cursor_and_keeps_it_on_restart(tmp_path: Path):
    cfg, db = setup_monitor(tmp_path)
    now = int(time.time())
    path = tmp_path / "codex" / "sessions" / "base.jsonl"
    primary = window(86, 300, now + 3600)
    secondary = window(75.5, 10080, now + 7200)
    write_session(path, record(now - 30, primary, secondary))
    db.set_cursor(str(path.resolve()), mtime_ns=path.stat().st_mtime_ns,
                  file_size=path.stat().st_size, byte_offset=path.stat().st_size, extra={})
    engine = connected_monitor(cfg, db)

    with TestClient(create_app(config_manager=cfg, db=db, engine=engine, start_background=False)) as client:
        assert client.get("/api/snapshot").json()["codex_quota"] is None
        assert client.post("/api/actions/refresh-tokens").status_code == 200
        quota = client.get("/api/snapshot").json()["codex_quota"]
        assert quota["observed_at"] == now - 30
        assert quota["source"] == "codex_session"
        assert [w["remaining_pct"] for w in quota["windows"]] == [14, 24.5]
        assert [w["is_low"] for w in quota["windows"]] == [True, False]
        assert [w["window_minutes"] for w in quota["windows"]] == [300, 10080]
        assert [w["resets_at"] for w in quota["windows"]] == [now + 3600, now + 7200]
        assert "codex_limits" in client.get("/api/tokens/summary").json()
    db.close()

    db = MonitorDB(tmp_path / "data" / "monitor.db")
    engine = connected_monitor(cfg, db)
    assert engine.get_snapshot()["codex_quota"] == quota
    write_session(
        path,
        record(now - 60, window(10, 300, now + 3600)),
        record(now - 20, window("invalid", 300, now + 3600)),
        record(now - 10, window(50, 300, now + 3600), limit_id="other-model"),
    )
    with TestClient(create_app(config_manager=cfg, db=db, engine=engine, start_background=False)) as client:
        assert client.post("/api/actions/refresh-tokens").status_code == 200
        assert client.get("/api/snapshot").json()["codex_quota"] == quota
    db.close()


def test_dashboard_explains_expired_and_missing_window_data(tmp_path: Path):
    cfg, db = setup_monitor(tmp_path)
    now = int(time.time())
    path = tmp_path / "codex" / "sessions" / "base.jsonl"
    write_session(path, record(now - 300, window(100, 300, now - 1)))
    engine = connected_monitor(cfg, db)
    with TestClient(create_app(config_manager=cfg, db=db, engine=engine, start_background=False)) as client:
        client.post("/api/actions/refresh-tokens").raise_for_status()
        quota = client.get("/api/snapshot").json()["codex_quota"]
        assert len(quota["windows"]) == 1
        assert quota["windows"][0]["status"] == "awaiting_update"
        assert quota["windows"][0]["remaining_pct"] == 0
        assert quota["windows"][0]["is_low"] is False
    db.close()


def test_dashboard_reads_real_tokentracker_cache_shape_without_inventing_capture_time(tmp_path: Path):
    cfg, db = setup_monitor(tmp_path)
    now = int(time.time())
    path = tmp_path / "tokentracker" / "tracker" / "codex-usage-limits-cache.json"
    path.parent.mkdir(parents=True)
    cache = {"plan_type": "plus", "primary_window": {
        "used_percent": 32, "limit_window_seconds": 18000,
        "reset_after_seconds": 7200, "reset_at": iso(now + 7140),
    }}
    path.write_text(json.dumps({"codex": cache}), encoding="utf-8")
    engine = connected_monitor(cfg, db)
    with TestClient(create_app(config_manager=cfg, db=db, engine=engine, start_background=False)) as client:
        client.post("/api/actions/refresh-tokens").raise_for_status()
        quota = client.get("/api/snapshot").json()["codex_quota"]
        assert quota["source"] == "tokentracker_cache"
        assert quota["observed_at"] is None
        assert quota["windows"][0]["status"] == "historical"

        cache["cached_at"] = iso(now - 60)
        path.write_text(json.dumps({"codex": cache}), encoding="utf-8")
        client.post("/api/actions/refresh-tokens").raise_for_status()
        quota = client.get("/api/snapshot").json()["codex_quota"]
        assert quota["observed_at"] == now - 60
        assert quota["windows"][0]["remaining_pct"] == 68
        assert quota["windows"][0]["window_minutes"] == 300
        assert quota["windows"][0]["resets_at"] == now + 7140
        assert quota["windows"][0]["status"] == "current"
    db.close()


def test_codex_quota_tray_is_opt_in_and_deduplicates_each_window_across_restart(tmp_path: Path):
    cfg, db = setup_monitor(tmp_path)
    now = int(time.time())
    path = tmp_path / "codex" / "sessions" / "live.jsonl"
    write_session(path, record(now - 50, window(85, 300, now + 4000),
                               window(85.1, 10080, now + 8000)))
    events = []
    def notify(level, title, detail):
        events.append((level, title, detail))

    def open_client(database):
        return TestClient(create_app(
            config_manager=cfg, db=database,
            engine=connected_monitor(cfg, database, notify_cb=notify),
            start_background=False,
        ))

    with open_client(db) as client:
        assert client.get("/api/config").json()["alerts"]["enable_codex_quota_tray_notifications"] is False
        client.post("/api/actions/refresh-tokens").raise_for_status()
        quota = client.get("/api/snapshot").json()["codex_quota"]
        assert [w["is_low"] for w in quota["windows"]] == [False, True]
        assert [w["remaining_pct"] for w in quota["windows"]] == [15, 14.9]
        assert events == []

        settings = client.get("/api/config").json()
        settings["alerts"].update({
            "enable_tray_notifications": False, "enable_codex_quota_tray_notifications": True,
        })
        client.put("/api/config", json=settings).raise_for_status()
        client.post("/api/actions/refresh-tokens").raise_for_status()
        assert events == []

        settings["alerts"]["enable_tray_notifications"] = True
        updated = client.put("/api/config", json=settings)
        updated.raise_for_status()
        assert updated.json()["alerts"]["enable_codex_quota_tray_notifications"] is True
        client.post("/api/actions/refresh-tokens").raise_for_status()
        assert len(events) == 1
        assert "14.9%" in events[0][2]

        write_session(path, record(now - 25, window(100, 300, now + 4000),
                                   window(90, 10080, now + 8000)))
        client.post("/api/actions/refresh-tokens").raise_for_status()
        assert len(events) == 2
        assert "0%" in events[1][2]
    db.close()

    db = MonitorDB(tmp_path / "data" / "monitor.db")
    with open_client(db) as client:
        client.post("/api/actions/refresh-tokens").raise_for_status()
        assert len(events) == 2
        write_session(path, record(now - 8, window(95, 300, now + 9000),
                                   window(90, 10080, now + 8000)))
        client.post("/api/actions/refresh-tokens").raise_for_status()
        assert len(events) == 3
        assert "5%" in events[2][2]
    db.close()


def test_upgrade_backfills_unchanged_files_after_first_observation_is_saved(tmp_path: Path):
    cfg, db = setup_monitor(tmp_path)
    now = int(time.time())
    base = tmp_path / "codex" / "sessions"
    write_session(base / "first.jsonl", record(now - 90, window(20, 300, now + 3600)))
    with TestClient(create_app(config_manager=cfg, db=db, engine=MonitorEngine(cfg, db),
                               start_background=False)) as client:
        client.post("/api/actions/refresh-tokens").raise_for_status()
        assert client.get("/api/snapshot").json()["codex_quota"]["observed_at"] == now - 90

    later = base / "legacy-second.jsonl"
    write_session(later, record(now - 30, window(86, 300, now + 3600)))
    stat = later.stat()
    db.set_cursor(str(later.resolve()), mtime_ns=stat.st_mtime_ns,
                  file_size=stat.st_size, byte_offset=stat.st_size, extra={})
    db.close()

    db = MonitorDB(tmp_path / "data" / "monitor.db")
    with TestClient(create_app(config_manager=cfg, db=db, engine=MonitorEngine(cfg, db),
                               start_background=False)) as client:
        client.post("/api/actions/refresh-tokens").raise_for_status()
        assert client.get("/api/snapshot").json()["codex_quota"]["observed_at"] == now - 30
    db.close()


def test_non_object_codex_log_entries_do_not_hide_later_quota(tmp_path: Path):
    cfg, db = setup_monitor(tmp_path)
    now = int(time.time())
    write_session(tmp_path / "codex" / "sessions" / "mixed.jsonl", "[]", "null", "0",
                  record(now - 20, window(50, 300, now + 3900), window(float("inf"), 10080, now + 8000)))
    with TestClient(create_app(config_manager=cfg, db=db, engine=MonitorEngine(cfg, db),
                               start_background=False)) as client:
        client.post("/api/actions/refresh-tokens").raise_for_status()
        windows = client.get("/api/snapshot").json()["codex_quota"]["windows"]
        assert windows[0]["remaining_pct"] == 50
        assert windows[1]["remaining_pct"] is None
    db.close()


def test_quota_stays_historical_until_connectivity_is_known(tmp_path: Path):
    cfg, db = setup_monitor(tmp_path)
    cfg.update({"alerts": {"enable_tray_notifications": True,
                           "enable_codex_quota_tray_notifications": True}})
    now = int(time.time())
    write_session(tmp_path / "codex" / "sessions" / "low.jsonl",
                  record(now - 10, window(95, 300, now + 3600)))
    events = []
    engine = MonitorEngine(cfg, db, notify_cb=lambda *args: events.append(args))
    with TestClient(create_app(config_manager=cfg, db=db, engine=engine, start_background=False)) as client:
        client.post("/api/actions/refresh-tokens").raise_for_status()
        quota = client.get("/api/snapshot").json()["codex_quota"]
        assert quota["windows"][0]["status"] == "historical"
        assert not events

        engine._probe_snapshot = {"offline_history_mode": True}
        client.post("/api/actions/refresh-tokens").raise_for_status()
        assert not events

        engine._probe_snapshot = {"offline_history_mode": False}
        client.post("/api/actions/refresh-tokens").raise_for_status()
        assert len(events) == 1
    db.close()


def test_metadata_only_rate_limit_record_still_updates_legacy_summary(tmp_path: Path):
    cfg, db = setup_monitor(tmp_path)
    now = int(time.time())
    path = tmp_path / "codex" / "sessions" / "quota.jsonl"
    write_session(path, record(now - 30, window(86, 300, now + 3600)))
    metadata = json.loads(record(now - 10))
    metadata["payload"]["rate_limits"]["reset_credits"] = {"available_count": 2}
    write_session(path, json.dumps(metadata))
    with TestClient(create_app(config_manager=cfg, db=db, engine=connected_monitor(cfg, db),
                               start_background=False)) as client:
        client.post("/api/actions/refresh-tokens").raise_for_status()
        snapshot = client.get("/api/snapshot").json()["codex_quota"]
        limits = client.get("/api/tokens/summary").json()["codex_limits"]["rate_limits"]
        assert snapshot["observed_at"] == now - 30
        assert limits["reset_credits"]["available_count"] == 2
    db.close()
