import json
import sqlite3
from pathlib import Path

from monitor.collectors.pricing import PricingEngine
from monitor.collectors.tokens_codex import CodexTokenCollector
from monitor.config import ConfigManager
from monitor.db import MonitorDB


def test_codex_incremental_parsing_and_dedup(tmp_path: Path):
    codex_home = tmp_path / ".codex"
    sess_dir = codex_home / "sessions" / "2026" / "11" / "27"
    sess_dir.mkdir(parents=True)

    # Seed state_5.sqlite with thread title
    s5 = codex_home / "state_5.sqlite"
    conn = sqlite3.connect(str(s5))
    conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT)")
    conn.execute("INSERT INTO threads VALUES ('sess-1', 'Fix MSIX Proxy Bug')")
    conn.commit()
    conn.close()

    rollout = sess_dir / "rollout-1.jsonl"
    lines = [
        {"timestamp": "2026-11-27T05:00:00.000Z", "type": "session_meta", "payload": {"session_id": "sess-1"}},
        {"timestamp": "2026-11-27T05:00:01.000Z", "type": "turn_context", "payload": {"turn_id": "turn-1", "model": "gpt-6.2-sol"}},
        {
            "timestamp": "2026-11-27T05:00:05.000Z",
            "type": "token_usage_record",
            "payload": {
                "session_id": "sess-1",
                "turn_id": "turn-1",
                "response_id": "resp-1",
                "usage": {
                    "input_tokens": 20000,
                    "cached_input_tokens": 12000,
                    "cache_write_input_tokens": 0,
                    "output_tokens": 500,
                    "reasoning_output_tokens": 100,
                    "total_tokens": 20500,
                },
            },
        },
    ]
    rollout.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    # Seed pricing.json
    tt_home = tmp_path / ".tokentracker"
    (tt_home / "cache").mkdir(parents=True)
    (tt_home / "cache" / "pricing.json").write_text(
        json.dumps(
            {
                "gpt-6.2-sol": {
                    "input_cost_per_token": 2e-6,
                    "output_cost_per_token": 1e-5,
                    "cache_read_input_token_cost": 1e-7,
                }
            }
        ),
        encoding="utf-8",
    )

    cfg_mgr = ConfigManager(data_dir=tmp_path / "data")
    cfg = cfg_mgr.update({"tokens": {"codex_home": str(codex_home), "tokentracker_home": str(tt_home)}})
    db = MonitorDB(tmp_path / "data" / "monitor.db")
    collector = CodexTokenCollector(PricingEngine())

    r1 = collector.sync(cfg, db)
    assert r1["events_upserted"] == 1

    # Re-sync unchanged file -> 0 scanned
    r2 = collector.sync(cfg, db)
    assert r2["files_scanned"] == 0
    assert r2["events_upserted"] == 0

    # Append second turn using same model + duplicate resp-1
    more = [
        lines[2],  # duplicate response_id must stay idempotent
        {
            "timestamp": "2026-11-27T05:01:00.000Z",
            "type": "token_usage_record",
            "payload": {
                "session_id": "sess-1",
                "turn_id": "turn-1",
                "response_id": "resp-2",
                "usage": {
                    "input_tokens": 10000,
                    "cached_input_tokens": 8000,
                    "cache_write_input_tokens": 0,
                    "output_tokens": 1000,
                    "reasoning_output_tokens": 0,
                    "total_tokens": 11000,
                },
            },
        },
    ]
    with open(rollout, "a", encoding="utf-8") as f:
        for m in more:
            f.write(json.dumps(m) + "\n")

    r3 = collector.sync(cfg, db)
    assert r3["files_scanned"] == 1

    summary = db.get_token_summary(range_key="all")
    t = summary["totals"]
    # Standardized uncached input: (20000-12000) + (10000-8000) = 10000
    assert t["input_tokens"] == 10000
    assert t["cached_input_tokens"] == 20000
    assert t["output_tokens"] == 1500
    assert t["total_tokens"] == 31500
    assert t["event_count"] == 2
    assert round(t["cache_hit_rate"], 1) == 66.7

    sessions = db.get_token_sessions()
    assert len(sessions) == 1
    assert sessions[0]["session_title"] == "Fix MSIX Proxy Bug"
    db.close()
