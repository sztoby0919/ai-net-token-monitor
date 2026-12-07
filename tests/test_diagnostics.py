from pathlib import Path

from monitor.config import ConfigManager
from monitor.diagnostics import evaluate_diagnostics


def test_diagnostics_separates_confirmed_issues_and_suspected_clues(tmp_path: Path):
    cfg = ConfigManager(data_dir=tmp_path / "data").get()

    proxy_audit = {
        "conflicts": [
            {
                "id": "MSIX_PROXY_DRIFT:chatgpt_codex",
                "severity": "critical",
                "title": "chatgpt_codex MSIX 异常",
                "detail": "包内仍指向 7897",
                "current_port": 7897,
                "suggested_port": 7890,
            },
            {
                "id": "MULTI_PROXY_CONFLICT",
                "severity": "warning",
                "title": "检测到多个代理内核同时运行",
                "detail": "FlClash(7890), Clash Verge(7897)",
            },
        ],
        "msix_proxies": {"chatgpt_codex": {"installed": True, "package": "OpenAI.Codex_2p2nqsd0c76g0", "enabled": True, "port": 7897}},
        "active_proxy_ports": [7890],
        "has_active_tun": True,
        "primary_proxy_port": 7890,
    }
    probe_snap = {
        "primary_channel": "proxy:7890",
        "offline_history_mode": False,
        "clock_skew_sec": 300.0,
        "channels": {
            "proxy:7890": {
                "label": "代理 127.0.0.1:7890",
                "exit_ip": {"ok": True, "ip": "1.2.3.4", "country": "HK", "city": "Hong Kong", "isp": "Test", "is_risky": True},
                "endpoints": [
                    {
                        "target_id": "openai_auth",
                        "target_name": "OpenAI Auth",
                        "ok": False,
                        "error_kind": "ssl_tls",
                        "error": "SSLError: certificate verify failed",
                    }
                ],
            }
        },
    }

    diag = evaluate_diagnostics(cfg, proxy_audit, probe_snap, {"connected": False, "status": "not_configured"}, [{"running": True}])
    confirmed_codes = {i["code"] for i in diag["confirmed_issues"]}
    clue_codes = {i["code"] for i in diag["suspected_clues"]}

    assert "MSIX_PROXY_DRIFT" in confirmed_codes
    assert "CLOCK_SKEW" in confirmed_codes
    assert "RISKY_EXIT_REGION" in confirmed_codes
    assert "ENDPOINT_UNREACHABLE" in confirmed_codes

    # Suspected clues must be strictly separated from confirmed issues
    assert "MULTI_PROXY_CLUE" in clue_codes
    assert "TLS_CERT_OR_MITM_CLUE" in clue_codes
    assert "MULTI_PROXY_CLUE" not in confirmed_codes
    assert "TLS_CERT_OR_MITM_CLUE" not in confirmed_codes
    assert diag["severity"] == "critical"

    # Manual MSIX guidance must be read-only instructions (not auto-write action)
    msix_item = next(i for i in diag["confirmed_issues"] if i["code"] == "MSIX_PROXY_DRIFT")
    assert any("Invoke-CommandInDesktopPackage" in s for s in msix_item["manual_steps"])


def test_diagnostics_domestic_relay_mode_does_not_false_alarm_cn_exit(tmp_path: Path):
    mgr = ConfigManager(data_dir=tmp_path / "data")
    cfg = mgr.update({"network_mode": "domestic_relay"})

    probe_snap = {
        "primary_channel": "direct",
        "offline_history_mode": False,
        "clock_skew_sec": 1.0,
        "channels": {
            "direct": {
                "label": "直连 / TUN",
                "exit_ip": {"ok": True, "ip": "114.114.114.114", "country": "CN", "city": "Nanjing", "isp": "CT", "is_risky": False},
                "endpoints": [{"target_id": "relay1", "target_name": "国内中转", "ok": True, "status_code": 200, "error_kind": "", "error": ""}],
            }
        },
    }
    diag = evaluate_diagnostics(cfg, {"conflicts": [], "active_proxy_ports": [], "has_active_tun": False}, probe_snap, {"connected": False}, [{"running": True}])
    assert diag["severity"] == "healthy"
    assert diag["confirmed_issues"] == []
    assert "国内直连 / 中转模式正常" in diag["headline"]
