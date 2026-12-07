"""Incremental reader for TokenTracker (~/.tokentracker/tracker/queue.jsonl) without double-counting Codex."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..config import MonitorConfig, expand_path
from ..db import MonitorDB
from .pricing import PricingEngine
from .tokens_codex import parse_iso_ts


class TokenTrackerCollector:
    """Ingests non-Codex tools and pre-session historical Codex buckets from TokenTracker."""

    def __init__(self, pricing: PricingEngine) -> None:
        self.pricing = pricing

    def sync(self, config: MonitorConfig, db: MonitorDB) -> dict[str, Any]:
        if not config.tokens.include_tokentracker:
            return {"enabled": False, "events_upserted": 0}

        tt_home = expand_path(config.tokens.tokentracker_home)
        queue_file = tt_home / "tracker" / "queue.jsonl"
        if not queue_file.exists():
            return {"enabled": True, "found": False, "events_upserted": 0}

        # Find earliest direct codex event so TokenTracker codex buckets NEVER overlap direct sessions
        earliest_direct_codex = db.get_earliest_source_ts("codex")
        codex_cutoff_hour = float(int(earliest_direct_codex // 3600) * 3600) if earliest_direct_codex else None
        if earliest_direct_codex is not None:
            db.delete_tokentracker_codex_overlapping(earliest_direct_codex)

        try:
            st = queue_file.stat()
        except OSError:
            return {"enabled": True, "found": False, "events_upserted": 0}

        key_path = str(queue_file.resolve())
        cursor = db.get_cursor(key_path)
        if cursor and cursor["mtime_ns"] == st.st_mtime_ns and cursor["file_size"] == st.st_size:
            return {"enabled": True, "found": True, "events_upserted": 0, "skipped_unchanged": True}

        offset = int(cursor["byte_offset"]) if (cursor and cursor["file_size"] <= st.st_size) else 0
        new_offset = offset
        batch: list[dict[str, Any]] = []

        try:
            with open(queue_file, "rb") as f:
                f.seek(offset)
                while True:
                    raw_line = f.readline()
                    if not raw_line:
                        break
                    if not raw_line.endswith(b"\n"):
                        break
                    new_offset = f.tell()
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue

                    src = str(obj.get("source") or "other").strip().lower()
                    hour_start = obj.get("hour_start")
                    ts = parse_iso_ts(hour_start)
                    if ts is None:
                        continue

                    # Prevent double-counting Codex with direct session logs
                    if src == "codex":
                        if codex_cutoff_hour is not None and ts >= codex_cutoff_hour:
                            continue
                        app_group = "chatgpt_codex"
                        db_source = "tokentracker:codex"
                    else:
                        app_group = f"tt:{src}"
                        db_source = f"tokentracker:{src}"

                    model = str(obj.get("model") or "unknown")
                    in_tok = int(obj.get("input_tokens") or 0)
                    cached_in = int(obj.get("cached_input_tokens") or 0)
                    cache_write = int(obj.get("cache_creation_input_tokens") or 0)
                    out_tok = int(obj.get("output_tokens") or 0)
                    reasoning = int(obj.get("reasoning_output_tokens") or 0)
                    total_tok = int(obj.get("total_tokens") or (in_tok + cached_in + cache_write + out_tok))
                    raw_cost = float(obj.get("total_cost_usd") or 0.0)
                    if raw_cost > 0:
                        cost_usd, estimated = round(raw_cost, 6), False
                    else:
                        cost_usd, estimated = self.pricing.compute_cost(
                            model=model,
                            uncached_input=in_tok,
                            cached_input=cached_in,
                            cache_write=cache_write,
                            output_tokens=out_tok,
                            config=config,
                        )

                    batch.append(
                        {
                            "dedup_key": f"tt:{src}:{model}:{hour_start}",
                            "ts": ts,
                            "source": db_source,
                            "app_group": app_group,
                            "session_id": None,
                            "session_title": None,
                            "model": model,
                            "input_tokens": in_tok,
                            "cached_input_tokens": cached_in,
                            "cache_write_tokens": cache_write,
                            "output_tokens": out_tok,
                            "reasoning_tokens": reasoning,
                            "total_tokens": total_tok,
                            "cost_usd": cost_usd,
                            "cost_estimated": estimated,
                        }
                    )
        except OSError:
            return {"enabled": True, "found": True, "events_upserted": 0}

        upserted = db.upsert_token_events(batch) if batch else 0
        db.set_cursor(key_path, mtime_ns=st.st_mtime_ns, file_size=st.st_size, byte_offset=new_offset)
        return {"enabled": True, "found": True, "events_upserted": upserted}
