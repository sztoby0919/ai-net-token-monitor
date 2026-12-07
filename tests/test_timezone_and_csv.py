import datetime
from pathlib import Path

from fastapi.testclient import TestClient

from monitor.config import ConfigManager
from monitor.db import MonitorDB, beijing_buckets
from monitor.engine import MonitorEngine
from monitor.exporter import sanitize_csv_cell
from monitor.server import create_app


def test_beijing_timezone_day_rollover_and_cny_calculations(tmp_path: Path):
    # 2026-06-15 16:30:00 UTC == 2026-06-16 00:30:00 Asia/Shanghai (UTC+8)
    ts_utc = datetime.datetime(2026, 6, 15, 16, 30, 0, tzinfo=datetime.timezone.utc).timestamp()
    hour_b, day_b = beijing_buckets(ts_utc, "Asia/Shanghai")
    assert hour_b == "2026-06-16 00:00"
    assert day_b == "2026-06-16"

    db = MonitorDB(tmp_path / "monitor.db")
    db.upsert_token_events(
        [
            {
                "dedup_key": "ev:tz:1",
                "ts": ts_utc,
                "source": "codex",
                "app_group": "chatgpt_codex",
                "session_id": "sess-1",
                "session_title": "=CMD|' /C calc'!A0",
                "model": "gpt-5.4",
                "input_tokens": 1000,
                "cached_input_tokens": 500,
                "cache_write_tokens": 0,
                "output_tokens": 200,
                "reasoning_tokens": 50,
                "total_tokens": 1700,
                "cost_usd": 2.0,
                "cost_estimated": False,
            }
        ]
    )

    summary = db.get_token_summary(range_key="all", app_filter="all", usd_to_cny=7.25, tz_name="Asia/Shanghai")
    assert summary["totals"]["cost_usd"] == 2.0
    assert summary["totals"]["cost_cny"] == 14.5
    assert summary["series"][0]["bucket"] == "2026-06-16"
    assert summary["by_model"][0]["cost_cny"] == 14.5

    daily = db.get_daily_token_series(range_key="all", app_filter="all", usd_to_cny=7.25, tz_name="Asia/Shanghai")
    assert len(daily) == 1
    assert daily[0]["day_bucket"] == "2026-06-16"
    assert daily[0]["cost_cny"] == 14.5

    sessions = db.get_token_sessions(limit=10, usd_to_cny=7.25, tz_name="Asia/Shanghai")
    assert sessions[0]["cost_cny"] == 14.5
    db.close()


def test_csv_formula_injection_and_three_excel_export_endpoints(tmp_path: Path):
    assert sanitize_csv_cell("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert sanitize_csv_cell("+1+1") == "'+1+1"
    assert sanitize_csv_cell("-2+3") == "'-2+3"
    assert sanitize_csv_cell("@HYPERLINK") == "'@HYPERLINK"
    assert sanitize_csv_cell(12345) == 12345

    cfg_mgr = ConfigManager(data_dir=tmp_path / "data")
    db = MonitorDB(tmp_path / "data" / "monitor.db")
    ts_utc = datetime.datetime(2026, 6, 15, 16, 30, 0, tzinfo=datetime.timezone.utc).timestamp()
    db.upsert_token_events(
        [
            {
                "dedup_key": "ev:csv:1",
                "ts": ts_utc,
                "source": "codex",
                "app_group": "chatgpt_codex",
                "session_id": "s-danger",
                "session_title": "=CMD|' /C calc'!A0",
                "model": "+gpt-5.4",
                "input_tokens": 1000,
                "cached_input_tokens": 500,
                "output_tokens": 200,
                "total_tokens": 1700,
                "cost_usd": 1.0,
                "cost_estimated": True,
            }
        ]
    )

    engine = MonitorEngine(cfg_mgr, db)
    app = create_app(config_manager=cfg_mgr, db=db, engine=engine, start_background=False)

    with TestClient(app) as client:
        for kind in ("models", "daily", "sessions"):
            resp = client.get(f"/api/tokens/export?kind={kind}&range=all&app=all")
            assert resp.status_code == 200
            raw = resp.content
            # Must start with UTF-8 BOM for Windows Excel/WPS Chinese compatibility
            assert raw.startswith(b"\xef\xbb\xbf")
            text = raw.decode("utf-8-sig")
            assert "\r\n" in text
            assert "USD" in text and "CNY" in text
            assert "UTC+8" in text
            assert "7.25" in text or "参考估算" in text
            if kind == "models":
                assert "'+gpt-5.4" in text
            if kind == "daily":
                assert "2026-06-16" in text
            if kind == "sessions":
                assert "'=CMD|' /C calc'!A0" in text
                assert "2026-06-16 00:30:00" in text

    db.close()
