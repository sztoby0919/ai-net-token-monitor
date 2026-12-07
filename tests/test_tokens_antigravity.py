import json
import sqlite3
from pathlib import Path

from monitor.collectors.pricing import PricingEngine
from monitor.collectors.tokens_antigravity import AntigravityTokenCollector
from monitor.config import ConfigManager
from monitor.db import MonitorDB


def test_antigravity_transcript_parsing_and_titles(tmp_path: Path):
    agy_home = tmp_path / ".gemini" / "antigravity"
    conv_id = "conv-abc-1234"
    log_dir = agy_home / "brain" / conv_id / ".system_generated" / "logs"
    log_dir.mkdir(parents=True)

    # Seed conversation_summaries.db
    sdb = agy_home / "conversation_summaries.db"
    conn = sqlite3.connect(str(sdb))
    conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT)")
    conn.execute("INSERT INTO conversation_summaries VALUES (?, ?)", (conv_id, "Build AI Monitor"))
    conn.commit()
    conn.close()

    transcript = log_dir / "transcript.jsonl"
    steps = [
        {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-11-27T15:08:50Z", "content": "hi"},
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-11-27T15:08:51Z",
            "model": "gemini-4-neon-xhigh",
            "input_tokens": 16000,
            "output_tokens": 2000,
            "cache_read_tokens": 0,
        },
        {
            "step_index": 3,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-11-27T15:11:09Z",
            "model": "gemini-4-neon-xhigh",
            "input_tokens": 2000,
            "output_tokens": 1000,
            "cache_read_tokens": 16000,
        },
    ]
    transcript.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")

    cfg_mgr = ConfigManager(data_dir=tmp_path / "data")
    cfg = cfg_mgr.update({"tokens": {"antigravity_home": str(agy_home), "tokentracker_home": str(tmp_path / "no_tt")}})
    db = MonitorDB(tmp_path / "data" / "monitor.db")
    collector = AntigravityTokenCollector(PricingEngine())

    res = collector.sync(cfg, db)
    assert res["events_upserted"] == 2

    summary = db.get_token_summary(range_key="all", app_filter="antigravity")
    t = summary["totals"]
    assert t["input_tokens"] == 18000
    assert t["cached_input_tokens"] == 16000
    assert t["output_tokens"] == 3000
    assert t["total_tokens"] == 37000
    assert t["cost_usd"] > 0

    sessions = db.get_token_sessions(app_filter="antigravity")
    assert len(sessions) == 1
    assert sessions[0]["session_title"] == "Build AI Monitor"
    db.close()
