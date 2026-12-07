import json
import sqlite3
from pathlib import Path

from monitor.collectors.pricing import PricingEngine
from monitor.collectors.tokens_antigravity import _load_antigravity_titles
from monitor.collectors.tokens_codex import _load_codex_thread_titles
from monitor.config import MonitorConfig, PricingOverride


def test_builtin_pricing_works_without_tokentracker_cache(tmp_path: Path):
    cfg = MonitorConfig()
    cfg.tokens.tokentracker_home = str(tmp_path / "nonexistent_tokentracker")
    cfg.tokens.pricing_overrides = {}

    pe = PricingEngine()
    meta = pe.get_builtin_meta()
    assert meta["builtin_model_count"] >= 30

    for model in ("gpt-5", "gpt-5.4", "gemini-2.5-pro", "claude-sonnet-4-5", "deepseek-v3"):
        rates, _, tier = pe.lookup_with_source(model, cfg)
        assert rates is not None, f"missing builtin rate for {model}"
        assert tier == "builtin"
        cost, _ = pe.compute_cost(model, 100_000, 50_000, 0, 20_000, cfg)
        assert cost > 0.0


def test_pricing_priority_override_then_tokentracker_then_builtin(tmp_path: Path):
    tt_dir = tmp_path / "tt"
    (tt_dir / "cache").mkdir(parents=True)
    (tt_dir / "cache" / "pricing.json").write_text(
        json.dumps(
            {
                "gpt-5": {
                    "input_cost_per_token": 9.0e-6,
                    "output_cost_per_token": 2.0e-5,
                    "cache_read_input_token_cost": 1.0e-6,
                }
            }
        ),
        encoding="utf-8",
    )

    cfg = MonitorConfig()
    cfg.tokens.tokentracker_home = str(tt_dir)
    cfg.tokens.pricing_overrides = {
        "gpt-5": PricingOverride(
            input_cost_per_token=5.0e-6,
            output_cost_per_token=1.0e-5,
            cache_read_input_token_cost=5.0e-7,
            estimated=False,
        )
    }

    pe = PricingEngine()
    rates_ov, _, tier_ov = pe.lookup_with_source("gpt-5", cfg)
    assert tier_ov == "override"
    assert rates_ov["in"] == 5.0e-6

    # Without override, should pick tokentracker before builtin
    cfg.tokens.pricing_overrides = {}
    rates_tt, _, tier_tt = pe.lookup_with_source("gpt-5", cfg)
    assert tier_tt == "tokentracker"
    assert rates_tt["in"] == 9.0e-6

    # Model only in builtin still resolves from builtin
    rates_bi, _, tier_bi = pe.lookup_with_source("deepseek-v4", cfg)
    assert tier_bi == "builtin"
    assert rates_bi is not None and rates_bi["in"] > 0


def test_sqlite_readonly_uri_handles_chinese_and_space_and_hash_paths(tmp_path: Path):
    weird_dir = tmp_path / "测试用户 #1" / "AI 工具"
    weird_dir.mkdir(parents=True)

    # Codex state_5.sqlite
    codex_db = weird_dir / "state_5.sqlite"
    conn = sqlite3.connect(str(codex_db))
    conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT)")
    conn.execute("INSERT INTO threads VALUES ('t1', '修复中文路径读取')")
    conn.commit()
    conn.close()
    assert _load_codex_thread_titles(weird_dir) == {"t1": "修复中文路径读取"}

    # Antigravity conversation_summaries.db
    agy_db = weird_dir / "conversation_summaries.db"
    conn2 = sqlite3.connect(str(agy_db))
    conn2.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT)")
    conn2.execute("INSERT INTO conversation_summaries VALUES ('c1', '反重力中文会话标题')")
    conn2.commit()
    conn2.close()
    assert _load_antigravity_titles(weird_dir) == {"c1": "反重力中文会话标题"}
