import json
from pathlib import Path

from monitor.collectors.pricing import PricingEngine
from monitor.collectors.tokens_codex import CodexTokenCollector
from monitor.collectors.tokens_tokentracker import TokenTrackerCollector
from monitor.config import ConfigManager
from monitor.db import MonitorDB


def test_tokentracker_merges_non_codex_and_avoids_codex_double_count(tmp_path: Path):
    codex_home = tmp_path / ".codex"
    sess_dir = codex_home / "sessions" / "2026" / "11" / "27"
    sess_dir.mkdir(parents=True)
    # Direct Codex session starts at 2026-11-27T05:10:00Z (hour floor = 05:00:00Z)
    (sess_dir / "r.jsonl").write_text(
        json.dumps(
            {
                "timestamp": "2026-11-27T05:10:00.000Z",
                "type": "token_usage_record",
                "payload": {
                    "session_id": "s1",
                    "response_id": "r1",
                    "model": "gpt-6.2-sol",
                    "usage": {"input_tokens": 5000, "cached_input_tokens": 1000, "output_tokens": 500},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    tt_home = tmp_path / ".tokentracker"
    (tt_home / "tracker").mkdir(parents=True)
    queue_entries = [
        # Historical Codex BEFORE 05:00Z -> MUST BE KEPT
        {
            "source": "codex",
            "model": "gpt-6.2-sol",
            "hour_start": "2026-11-26T10:00:00.000Z",
            "input_tokens": 1000,
            "cached_input_tokens": 2000,
            "output_tokens": 300,
            "total_tokens": 3300,
            "total_cost_usd": 0.05,
        },
        # Overlapping Codex AT 05:00Z -> MUST BE SKIPPED
        {
            "source": "codex",
            "model": "gpt-6.2-sol",
            "hour_start": "2026-11-27T05:00:00.000Z",
            "input_tokens": 999999,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 999999,
            "total_cost_usd": 9.99,
        },
        # Non-Codex tool (opencode) AT 05:00Z -> MUST BE KEPT
        {
            "source": "opencode",
            "model": "deepseek-v4-pro",
            "hour_start": "2026-11-27T05:00:00.000Z",
            "input_tokens": 2000,
            "cached_input_tokens": 0,
            "output_tokens": 400,
            "total_tokens": 2400,
            "total_cost_usd": 0.02,
        },
    ]
    (tt_home / "tracker" / "queue.jsonl").write_text(
        "\n".join(json.dumps(x) for x in queue_entries) + "\n",
        encoding="utf-8",
    )

    cfg_mgr = ConfigManager(data_dir=tmp_path / "data")
    cfg = cfg_mgr.update({"tokens": {"codex_home": str(codex_home), "tokentracker_home": str(tt_home)}})
    db = MonitorDB(tmp_path / "data" / "monitor.db")
    pricing = PricingEngine()

    CodexTokenCollector(pricing).sync(cfg, db)
    TokenTrackerCollector(pricing).sync(cfg, db)

    codex_sum = db.get_token_summary(range_key="all", app_filter="chatgpt_codex")
    # 5500 (direct) + 3300 (historical) = 8800, NOT 999999!
    assert codex_sum["totals"]["total_tokens"] == 8800

    oc_sum = db.get_token_summary(range_key="all", app_filter="tt:opencode")
    assert oc_sum["totals"]["total_tokens"] == 2400
    db.close()
