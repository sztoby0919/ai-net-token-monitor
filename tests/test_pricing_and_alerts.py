import time
from pathlib import Path

from monitor.alerts import AlertEngine
from monitor.config import ConfigManager
from monitor.db import MonitorDB


def test_alert_engine_cooldown_and_resolution(tmp_path: Path):
    cfg_mgr = ConfigManager(data_dir=tmp_path / "data")
    cfg = cfg_mgr.update({"alerts": {"cooldown_sec": 600, "daily_token_threshold": 1000}})
    db = MonitorDB(tmp_path / "data" / "monitor.db")

    notifications: list[tuple[str, str, str]] = []
    engine = AlertEngine(db, notify_cb=lambda sev, title, detail: notifications.append((sev, title, detail)))

    proxy_audit = {
        "conflicts": [
            {
                "id": "MSIX_PROXY_DRIFT:chatgpt_codex",
                "severity": "critical",
                "title": "Codex MSIX 代理漂移",
                "detail": "7897 失效",
                "action": "sync_msix_proxy",
                "suggested_port": 7890,
            }
        ]
    }
    probe_snap = {
        "primary_channel": "proxy:7890",
        "channels": {
            "proxy:7890": {
                "label": "代理 127.0.0.1:7890",
                "exit_ip": {"ok": True, "ip": "1.2.3.4", "country": "HK", "city": "Hong Kong", "isp": "Test", "is_risky": True},
                "endpoints": [{"target_id": "openai_auth", "target_name": "OpenAI Auth", "ok": True}],
            }
        },
    }

    res1 = engine.evaluate(cfg, proxy_audit, probe_snap, {"total_tokens": 5000, "cost_usd": 0.1})
    assert res1["status"] == "critical"
    assert res1["active_count"] == 3  # MSIX drift + Risky HK IP + Daily token threshold
    assert len(notifications) == 3

    # Second evaluate immediately within cooldown -> no duplicate toast spam!
    res2 = engine.evaluate(cfg, proxy_audit, probe_snap, {"total_tokens": 6000, "cost_usd": 0.1})
    assert res2["active_count"] == 3
    assert len(notifications) == 3

    # Clear all issues -> status returns to healthy & alerts resolved in DB
    clean_probe = {
        "primary_channel": "proxy:7890",
        "channels": {
            "proxy:7890": {
                "label": "代理 127.0.0.1:7890",
                "exit_ip": {"ok": True, "ip": "5.6.7.8", "country": "US", "city": "LA", "isp": "Test", "is_risky": False},
                "endpoints": [{"target_id": "openai_auth", "target_name": "OpenAI Auth", "ok": True}],
            }
        },
    }
    res3 = engine.evaluate(cfg, {"conflicts": []}, clean_probe, {"total_tokens": 100, "cost_usd": 0.01})
    assert res3["status"] == "healthy"
    assert res3["active_count"] == 0
    history = db.get_alerts()
    assert len(history) == 3
    assert all(h["resolved_at"] is not None for h in history)
    db.close()


def test_db_30_day_retention_pruning(tmp_path: Path):
    db = MonitorDB(tmp_path / "monitor.db")
    old_ts = time.time() - 40 * 86400
    fresh_ts = time.time() - 2 * 86400
    db.record_exit_ip_event("proxy:7890", None, "1.1.1.1", None, "US", "LA", "ISP", False, ts=old_ts)
    db.record_exit_ip_event("proxy:7890", "1.1.1.1", "2.2.2.2", "US", "JP", "Tokyo", "ISP", False, ts=fresh_ts)

    deleted = db.prune_old_data(retention_days=30)
    assert deleted["exit_ip_events"] == 1
    hist = db.get_network_history(days=30)
    assert len(hist["exit_ip_events"]) == 1
    assert hist["exit_ip_events"][0]["new_ip"] == "2.2.2.2"
    db.close()


def test_proxy_audit_ignores_idle_helper_service(tmp_path: Path):
    from monitor.collectors.proxy_audit import ProxyAuditor

    cfg = ConfigManager(data_dir=tmp_path / "data").get()
    auditor = ProxyAuditor()

    # Idle service only (no core, no ports) should NOT trigger multi-proxy conflict
    conflicts_idle = auditor._detect_conflicts(
        config=cfg,
        wininet={"enabled": False, "server": ""},
        envs={"user": {}, "machine": {}},
        running_daemons=[
            {"name": "FlClash", "running": True, "proxy_ports": [7890], "process_names": ["FlClashCore.exe"]},
            {"name": "Clash Verge", "running": True, "proxy_ports": [], "process_names": ["clash-verge-service.exe"]},
        ],
        msix_map={},
        proc_snapshot={"apps": []},
        probe_snapshot=None,
        primary_port=7890,
    )
    assert not any(c["id"] == "MULTI_PROXY_CONFLICT" for c in conflicts_idle)

    # Two active proxy cores MUST trigger multi-proxy conflict
    conflicts_both = auditor._detect_conflicts(
        config=cfg,
        wininet={"enabled": False, "server": ""},
        envs={"user": {}, "machine": {}},
        running_daemons=[
            {"name": "FlClash", "running": True, "proxy_ports": [7890], "process_names": ["FlClashCore.exe"]},
            {"name": "Clash Verge", "running": True, "proxy_ports": [7897], "process_names": ["verge-mihomo.exe"]},
        ],
        msix_map={},
        proc_snapshot={"apps": []},
        probe_snapshot=None,
        primary_port=7890,
    )
    assert any(c["id"] == "MULTI_PROXY_CONFLICT" for c in conflicts_both)


def test_config_manager_persists_thresholds_and_reloads(tmp_path: Path):
    mgr1 = ConfigManager(data_dir=tmp_path / "data")
    cfg = mgr1.get()
    cfg.alerts.daily_token_threshold = 50_000_000
    cfg.alerts.daily_cost_threshold_usd = 35.5
    mgr1.save(cfg)

    # Fresh ConfigManager reading from disk must retain saved thresholds
    mgr2 = ConfigManager(data_dir=tmp_path / "data")
    loaded = mgr2.get()
    assert loaded.alerts.daily_token_threshold == 50_000_000
    assert loaded.alerts.daily_cost_threshold_usd == 35.5


def test_msix_not_blamed_on_transient_probe_failure(tmp_path: Path, monkeypatch):
    from monitor.collectors import proxy_audit as pa

    cfg = ConfigManager(data_dir=tmp_path / "data").get()
    auditor = pa.ProxyAuditor()
    monkeypatch.setattr(pa, "is_local_port_open", lambda port, host="127.0.0.1", timeout=0.4: port == 7890)

    # Port matches primary (7890) & is open -> transient auth_ok=False must NOT trigger MSIX_PROXY_DRIFT
    conflicts_ok = auditor._detect_conflicts(
        config=cfg,
        wininet={"enabled": False, "server": ""},
        envs={"user": {}, "machine": {}},
        running_daemons=[{"name": "FlClash", "running": True, "proxy_ports": [7890], "process_names": ["FlClashCore.exe"]}],
        msix_map={"chatgpt_codex": {"installed": True, "package": "OpenAI.Codex", "enabled": True, "server": "127.0.0.1:7890", "port": 7890}},
        proc_snapshot={"apps": []},
        probe_snapshot={"channels": {"proxy:7890": {"auth_ok": False}}},
        primary_port=7890,
    )
    assert not any(c["id"].startswith("MSIX_PROXY_DRIFT") for c in conflicts_ok)

    # Port drifted to 7897 while primary is 7890 -> MUST trigger MSIX_PROXY_DRIFT
    conflicts_drift = auditor._detect_conflicts(
        config=cfg,
        wininet={"enabled": False, "server": ""},
        envs={"user": {}, "machine": {}},
        running_daemons=[{"name": "FlClash", "running": True, "proxy_ports": [7890], "process_names": ["FlClashCore.exe"]}],
        msix_map={"chatgpt_codex": {"installed": True, "package": "OpenAI.Codex", "enabled": True, "server": "127.0.0.1:7897", "port": 7897}},
        proc_snapshot={"apps": []},
        probe_snapshot={"channels": {"proxy:7890": {"auth_ok": True}}},
        primary_port=7890,
    )
    assert any(c["id"] == "MSIX_PROXY_DRIFT:chatgpt_codex" for c in conflicts_drift)


def test_point_in_time_alerts_title_backfill_and_endpoint_stats(tmp_path: Path):
    cfg = ConfigManager(data_dir=tmp_path / "data").get()
    db = MonitorDB(tmp_path / "data" / "monitor.db")
    engine = AlertEngine(db)

    # Point-in-time EXIT_IP_CHANGED must be stored with resolved_at == ts (not stuck ACTIVE)
    engine.evaluate(
        cfg,
        {"conflicts": []},
        None,
        {"total_tokens": 0, "cost_usd": 0.0},
        ip_change_events=[{"channel": "proxy:7890", "old_ip": "1.1.1.1", "new_ip": "2.2.2.2", "old_country": "US", "new_country": "JP", "city": "Tokyo", "is_risky": False}],
    )
    alerts = db.get_alerts()
    assert len(alerts) == 1
    assert alerts[0]["resolved_at"] == alerts[0]["ts"]

    # Backfill placeholder Antigravity title once real title arrives
    db.upsert_token_events([
        {
            "dedup_key": "agy:conv-1:1",
            "ts": time.time(),
            "source": "antigravity",
            "app_group": "antigravity",
            "session_id": "conv-1",
            "session_title": "Antigravity conv-1",
            "model": "gemini-4-neon-xhigh",
            "input_tokens": 1000,
            "output_tokens": 200,
            "total_tokens": 1200,
            "cost_usd": 0.005,
        }
    ])
    assert db.backfill_session_titles("antigravity", {"conv-1": "Real Conversation Title"}) == 1
    sessions = db.get_token_sessions(app_filter="antigravity")
    assert sessions[0]["session_title"] == "Real Conversation Title"

    # Endpoint stats aggregation
    db.record_endpoint_probes([
        {"channel": "proxy:7890", "target_id": "openai_auth", "target_name": "OpenAI Auth", "url": "https://auth.openai.com/oauth/token", "ok": True, "status_code": 405, "latency_ms": 800.0},
        {"channel": "proxy:7890", "target_id": "openai_auth", "target_name": "OpenAI Auth", "url": "https://auth.openai.com/oauth/token", "ok": True, "status_code": 405, "latency_ms": 1200.0},
        {"channel": "proxy:7890", "target_id": "openai_auth", "target_name": "OpenAI Auth", "url": "https://auth.openai.com/oauth/token", "ok": False, "status_code": None, "latency_ms": 5000.0, "error": "ConnectTimeout"},
    ])
    stats = db.get_endpoint_stats(days=7)
    assert len(stats) == 1
    assert stats[0]["total_checks"] == 3
    assert stats[0]["ok_checks"] == 2
    assert stats[0]["success_rate"] == 66.7
    assert stats[0]["avg_latency_ms"] == 1000.0
    assert stats[0]["max_latency_ms"] == 1200.0
    db.close()



