import json
import logging
from pathlib import Path

from monitor.config import ConfigManager
from monitor.diagnostics import build_redacted_diagnostic_report
from monitor.privacy import (
    RedactingLogFilter,
    dpapi_decrypt,
    dpapi_encrypt,
    is_dpapi_encrypted,
    mask_ip,
    redact_proxy_url,
    redact_text,
)


def test_proxy_url_and_text_redaction():
    assert redact_proxy_url("http://alice:SuperSecret123@proxy.corp.cn:8080") == "http://***:***@proxy.corp.cn:8080"
    assert redact_proxy_url("https=bob:pw99@10.0.0.1:3128;http=bob:pw99@10.0.0.1:3128") == "https=***:***@10.0.0.1:3128;http=***:***@10.0.0.1:3128"
    assert redact_proxy_url("http://127.0.0.1:7890") == "http://127.0.0.1:7890"

    sample = (
        r"Error for C:\Users\zhangsan\.codex auth Bearer eyJhbGciOiJIUzI1NiJ9.abc "
        "key=sk-proj-1234567890abcdef proxy=http://u1:p2@10.0.0.2:8080"
    )
    redacted = redact_text(sample)
    assert "zhangsan" not in redacted
    assert "C:\\Users\\<USER>" in redacted
    assert "eyJhbGciOiJIUzI1NiJ9" not in redacted
    assert "sk-proj-1234567890abcdef" not in redacted
    assert "u1:p2" not in redacted

    assert mask_ip("14.10.65.64") == "14.10.*.*"
    assert mask_ip("240b:250:4140:c600::1") == "240b:250:*:*"


def test_dpapi_roundtrip_and_config_secret_protection(tmp_path: Path):
    secret = "my-super-mihomo-secret-2026"
    enc = dpapi_encrypt(secret)
    assert is_dpapi_encrypted(enc)
    assert secret not in enc
    assert dpapi_decrypt(enc) == secret

    mgr = ConfigManager(data_dir=tmp_path / "data")
    cfg = mgr.get()
    cfg.mihomo.secret = secret
    mgr.save(cfg)

    # On-disk config.json must NOT contain plaintext secret
    disk_raw = (tmp_path / "data" / "config.json").read_text(encoding="utf-8")
    assert secret not in disk_raw
    disk_json = json.loads(disk_raw)
    assert is_dpapi_encrypted(disk_json["mihomo"]["secret"])

    # Safe API dict must NOT expose plaintext secret
    safe = mgr.to_safe_dict()
    assert safe["mihomo"]["secret"] == ""
    assert safe["mihomo"]["secret_configured"] is True

    # Reloaded runtime config decrypts transparently for internal collector use
    mgr2 = ConfigManager(data_dir=tmp_path / "data")
    assert mgr2.get().mihomo.secret == secret

    # Saving with empty secret + preserve_empty_secret=True keeps existing encrypted secret
    c2 = mgr2.get()
    c2.mihomo.secret = ""
    mgr2.save(c2, preserve_empty_secret=True)
    assert mgr2.get().mihomo.secret == secret


def test_redacting_log_filter_and_diagnostic_report(tmp_path: Path):
    flt = RedactingLogFilter()
    rec = logging.LogRecord("test", logging.INFO, "x.py", 1, "Failed with sk-secret1234567890 at C:\\Users\\wangwu\\a", (), None)
    assert flt.filter(rec) is True
    assert "sk-secret1234567890" not in rec.getMessage()
    assert "wangwu" not in rec.getMessage()

    cfg = ConfigManager(data_dir=tmp_path / "data").get()
    snap = {
        "diagnostics": {
            "headline": "发现 1 项已确认故障",
            "confirmed_issues": [{"severity": "critical", "title": "出口位于受限地区", "detail": "代理 http://user:pass@127.0.0.1:7890"}],
            "suspected_clues": [{"severity": "warning", "title": "疑似抓包", "detail": "路径 C:\\Users\\wangwu\\app"}],
            "clock_skew_sec": 3.2,
        },
        "proxy_audit": {
            "wininet": {"enabled": True, "server": "http://user:pass@127.0.0.1:7890"},
            "msix_proxies": {"chatgpt_codex": {"installed": True, "enabled": True, "server": "127.0.0.1:7890"}},
            "has_active_tun": True,
            "env_vars": {"user": {"HTTPS_PROXY": "http://u:p@127.0.0.1:7890"}, "machine": {}},
        },
        "probes": {
            "channels": {
                "proxy:7890": {
                    "label": "代理 127.0.0.1:7890",
                    "exit_ip": {"ok": True, "ip": "14.10.65.64", "country": "JP", "isp": "KDDI"},
                    "endpoints": [{"target_name": "OpenAI Auth", "ok": True, "status_code": 405, "latency_ms": 420}],
                }
            }
        },
        "apps": [{"name": "ChatGPT / Codex", "support_level": "verified_full", "running": True, "process_count": 2, "external_conn_count": 1, "listening_ports": []}],
        "proxy_daemons": [{"name": "FlClash", "running": True, "proxy_ports": [7890]}],
    }
    report = build_redacted_diagnostic_report(
        snap,
        cfg,
        recent_log_lines=["2026-11-28 ERROR Bearer abcdefghijklmnop C:\\Users\\wangwu\\x"],
    )
    assert "14.10.*.*" in report
    assert "14.10.65.64" not in report
    assert "user:pass" not in report
    assert "wangwu" not in report
    assert "abcdefghijklmnop" not in report
    assert "## 一、已确认故障" in report
    assert "## 二、待排查线索" in report
