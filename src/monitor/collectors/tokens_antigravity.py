"""Incremental non-invasive parser for local Antigravity transcripts (~/.gemini/antigravity/brain)."""

from __future__ import annotations

import json
import sqlite3
import urllib.parse
from pathlib import Path
from typing import Any

from ..config import MonitorConfig, expand_path
from ..db import MonitorDB
from .pricing import PricingEngine
from .tokens_codex import parse_iso_ts


def _load_antigravity_titles(agy_home: Path) -> dict[str, str]:
    db_file = agy_home / "conversation_summaries.db"
    if not db_file.exists():
        return {}
    titles: dict[str, str] = {}
    try:
        uri_path = urllib.parse.quote(db_file.resolve().as_posix(), safe="/:")
        conn = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True, timeout=2.0)
        try:
            for cid, title in conn.execute("SELECT conversation_id, title FROM conversation_summaries"):
                if cid and title:
                    titles[str(cid)] = str(title).strip()
        finally:
            conn.close()
    except Exception:
        pass
    return titles


class AntigravityTokenCollector:
    """Incrementally parses ~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl."""

    def __init__(self, pricing: PricingEngine) -> None:
        self.pricing = pricing

    def sync(self, config: MonitorConfig, db: MonitorDB) -> dict[str, Any]:
        agy_home = expand_path(config.tokens.antigravity_home)
        brain_dir = agy_home / "brain"
        if not brain_dir.exists():
            return {"files_scanned": 0, "events_upserted": 0}

        titles = _load_antigravity_titles(agy_home)
        transcripts = list(brain_dir.glob("*/.system_generated/logs/transcript.jsonl"))

        files_scanned = 0
        total_upserted = 0

        for fpath in transcripts:
            try:
                st = fpath.stat()
            except OSError:
                continue
            conv_id = fpath.parents[2].name
            key_path = str(fpath.resolve())
            cursor = db.get_cursor(key_path)
            if cursor and cursor["mtime_ns"] == st.st_mtime_ns and cursor["file_size"] == st.st_size:
                continue

            offset = int(cursor["byte_offset"]) if (cursor and cursor["file_size"] <= st.st_size) else 0
            new_offset = offset
            batch: list[dict[str, Any]] = []

            try:
                with open(fpath, "rb") as f:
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

                        in_tok = int(obj.get("input_tokens") or 0)
                        out_tok = int(obj.get("output_tokens") or 0)
                        cache_read = int(obj.get("cache_read_tokens") or 0)
                        if in_tok == 0 and out_tok == 0 and cache_read == 0:
                            continue

                        ts = parse_iso_ts(obj.get("created_at"))
                        if ts is None:
                            continue
                        step_idx = obj.get("step_index")
                        if step_idx is None:
                            step_idx = new_offset
                        model = str(obj.get("model") or "antigravity-unknown")

                        # In Antigravity transcripts, input_tokens is uncached new input; cache_read_tokens is separate.
                        total_tok = in_tok + cache_read + out_tok
                        cost_usd, estimated = self.pricing.compute_cost(
                            model=model,
                            uncached_input=in_tok,
                            cached_input=cache_read,
                            cache_write=0,
                            output_tokens=out_tok,
                            config=config,
                        )
                        batch.append(
                            {
                                "dedup_key": f"agy:{conv_id}:{step_idx}",
                                "ts": ts,
                                "source": "antigravity",
                                "app_group": "antigravity",
                                "session_id": conv_id,
                                "session_title": titles.get(conv_id) or f"Antigravity {conv_id[:8]}",
                                "model": model,
                                "input_tokens": in_tok,
                                "cached_input_tokens": cache_read,
                                "cache_write_tokens": 0,
                                "output_tokens": out_tok,
                                "reasoning_tokens": 0,
                                "total_tokens": total_tok,
                                "cost_usd": cost_usd,
                                "cost_estimated": estimated,
                            }
                        )
            except OSError:
                continue

            if batch:
                total_upserted += db.upsert_token_events(batch)
            db.set_cursor(key_path, mtime_ns=st.st_mtime_ns, file_size=st.st_size, byte_offset=new_offset)
            files_scanned += 1

        if titles:
            db.backfill_session_titles("antigravity", titles)

        return {"files_scanned": files_scanned, "events_upserted": total_upserted}
