"""Incremental non-invasive parser for local Codex/ChatGPT sessions (~/.codex/sessions)."""

from __future__ import annotations

import datetime
import json
import math
import sqlite3
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

from ..codex_quota import normalize_codex_quota, quota_timestamp
from ..config import MonitorConfig, expand_path
from ..db import MonitorDB
from .pricing import PricingEngine


def parse_iso_ts(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def _load_codex_thread_titles(codex_home: Path) -> dict[str, str]:
    db_file = codex_home / "state_5.sqlite"
    if not db_file.exists():
        return {}
    titles: dict[str, str] = {}
    try:
        uri_path = urllib.parse.quote(db_file.resolve().as_posix(), safe="/:")
        conn = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True, timeout=2.0)
        try:
            for tid, title in conn.execute("SELECT id, title FROM threads"):
                if tid and title:
                    titles[str(tid)] = str(title).strip()
        finally:
            conn.close()
    except Exception:
        pass
    return titles


def _finite_json_float(raw: str) -> float | None:
    value = float(raw)
    return value if math.isfinite(value) else None


def _read_json(raw: str) -> Any:
    return json.loads(raw, parse_constant=lambda _value: None, parse_float=_finite_json_float)


def read_codex_rate_limits(config: MonitorConfig) -> dict[str, Any]:
    """Read latest Codex plan & quota rate-limit info from local cache."""
    tt_home = expand_path(config.tokens.tokentracker_home)
    cache_file = tt_home / "tracker" / "codex-usage-limits-cache.json"
    if not cache_file.exists():
        return {}
    try:
        data = _read_json(cache_file.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


class CodexTokenCollector:
    """Incrementally parses ~/.codex/sessions/**/*.jsonl and ~/.codex/archived_sessions/**/*.jsonl."""

    def __init__(self, pricing: PricingEngine) -> None:
        self.pricing = pricing
        self.latest_rate_limits: dict[str, Any] = {}

    def sync(self, config: MonitorConfig, db: MonitorDB) -> dict[str, Any]:
        now = time.time()
        saved = db.get_codex_quota()
        latest_ts = saved["observed_at"] if saved is not None else 0.0
        latest_legacy_ts = self.latest_rate_limits.get("ts", 0.0)
        codex_home = expand_path(config.tokens.codex_home)
        titles = _load_codex_thread_titles(codex_home)
        jsonl_files: list[Path] = []
        for sub in ("sessions", "archived_sessions"):
            root = codex_home / sub
            if root.exists():
                jsonl_files.extend(root.rglob("*.jsonl"))

        files_scanned = 0
        total_upserted = 0
        for fpath in sorted(jsonl_files, key=lambda p: p.stat().st_mtime if p.exists() else 0):
            try:
                st = fpath.stat()
            except OSError:
                continue
            key_path = str(fpath.resolve())
            cursor = db.get_cursor(key_path)
            extra = dict(cursor.get("extra") or {}) if cursor else {}
            needs_quota_backfill = cursor is not None and not extra.get("codex_quota_checked")
            if (cursor and not needs_quota_backfill
                    and cursor["mtime_ns"] == st.st_mtime_ns and cursor["file_size"] == st.st_size):
                continue

            previous_offset = 0
            if cursor and cursor["file_size"] <= st.st_size:
                previous_offset = int(cursor["byte_offset"])
            else:
                extra = {}
            offset = 0 if needs_quota_backfill else previous_offset

            turn_models: dict[str, str] = dict(extra.get("turn_models") or {})
            last_model: str = str(extra.get("last_model") or "unknown")
            session_id: str = str(extra.get("session_id") or fpath.stem)

            batch: list[dict[str, Any]] = []
            quota_samples: list[tuple[str, str, str, float, float, float | None]] = []
            quota_candidate = None
            legacy_candidate = None
            candidate_ts = latest_ts
            legacy_ts = latest_legacy_ts
            new_offset = offset
            recent_cutoff = now - 7 * 86400
            try:
                with open(fpath, "rb") as f:
                    f.seek(offset)
                    while True:
                        raw_line = f.readline()
                        if not raw_line:
                            break
                        if not raw_line.endswith(b"\n"):
                            # Incomplete line currently being written; wait for next poll
                            break
                        new_offset = f.tell()
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        try:
                            obj = _read_json(line)
                        except Exception:
                            continue
                        if not isinstance(obj, dict):
                            continue

                        rec_type = obj.get("type")
                        payload = obj.get("payload")
                        if not isinstance(payload, dict):
                            continue

                        if rec_type == "session_meta":
                            sid = payload.get("session_id") or payload.get("id")
                            if sid:
                                session_id = str(sid)
                        elif rec_type == "turn_context":
                            tid = payload.get("turn_id")
                            mdl = payload.get("model")
                            if mdl:
                                last_model = str(mdl)
                                if tid:
                                    turn_models[str(tid)] = last_model
                        elif rec_type == "event_msg" and payload.get("type") == "token_count":
                            rl = payload.get("rate_limits")
                            ts = quota_timestamp(obj.get("timestamp"))
                            if not isinstance(rl, dict) or ts is None or ts > now:
                                continue
                            if ts >= legacy_ts:
                                legacy_ts = ts
                                info = payload.get("info")
                                legacy_candidate = {
                                    "ts": ts,
                                    "rate_limits": rl,
                                    "model_context_window": info.get("model_context_window") if isinstance(info, dict) else None,
                                }
                            if rl.get("limit_id") in (None, "codex"):
                                candidate = normalize_codex_quota(rl, ts, "codex_session")
                                if candidate is not None:
                                    if ts >= recent_cutoff:
                                        for w in candidate.get("windows") or []:
                                            if w.get("key") and w.get("remaining_pct") is not None:
                                                quota_samples.append(
                                                    ("codex", "codex", str(w["key"]), float(ts), float(w["remaining_pct"]), w.get("resets_at"))
                                                )
                                    if ts > candidate_ts:
                                        candidate_ts = ts
                                        quota_candidate = candidate
                        elif rec_type == "token_usage_record" and new_offset > previous_offset:
                            usage = payload.get("usage")
                            if not isinstance(usage, dict):
                                continue
                            ts = parse_iso_ts(obj.get("timestamp"))
                            if ts is None:
                                continue
                            sid = str(payload.get("session_id") or payload.get("thread_id") or session_id)
                            tid = str(payload.get("turn_id") or "")
                            resp_id = str(payload.get("response_id") or f"{sid}:{obj.get('ordinal', new_offset)}")
                            model = str(payload.get("model") or turn_models.get(tid) or last_model or "unknown")

                            raw_in = int(usage.get("input_tokens") or 0)
                            cached_in = int(usage.get("cached_input_tokens") or 0)
                            cache_write = int(usage.get("cache_write_input_tokens") or 0)
                            out_tok = int(usage.get("output_tokens") or 0)
                            reasoning = int(usage.get("reasoning_output_tokens") or 0)

                            # Standardize: Codex raw_in includes cached_in + cache_write
                            uncached_in = max(0, raw_in - cached_in - cache_write)
                            total_tok = uncached_in + cached_in + cache_write + out_tok
                            cost_usd, estimated = self.pricing.compute_cost(
                                model=model,
                                uncached_input=uncached_in,
                                cached_input=cached_in,
                                cache_write=cache_write,
                                output_tokens=out_tok,
                                config=config,
                            )
                            batch.append(
                                {
                                    "dedup_key": f"codex:{resp_id}",
                                    "ts": ts,
                                    "source": "codex",
                                    "app_group": "chatgpt_codex",
                                    "session_id": sid,
                                    "session_title": titles.get(sid),
                                    "model": model,
                                    "input_tokens": uncached_in,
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
                continue

            if batch:
                total_upserted += db.upsert_token_events(batch)
            if quota_samples:
                db.record_quota_samples(quota_samples)
            if quota_candidate is not None:
                # Commit the observation before advancing the cursor so a retry can recover it.
                db.save_codex_quota(quota_candidate)
                latest_ts = candidate_ts
            if legacy_candidate is not None:
                latest_legacy_ts = legacy_ts
                self.latest_rate_limits = legacy_candidate
            # Keep turn_models bounded to latest 100 turns in cursor extra
            if len(turn_models) > 100:
                turn_models = dict(list(turn_models.items())[-100:])
            db.set_cursor(
                key_path,
                mtime_ns=st.st_mtime_ns,
                file_size=st.st_size,
                byte_offset=new_offset,
                extra={
                    "turn_models": turn_models,
                    "last_model": last_model,
                    "session_id": session_id,
                    "codex_quota_checked": True,
                },
            )
            files_scanned += 1

        # Backfill titles for sessions whose title appeared in state_5.sqlite after initial parse
        if titles:
            db.backfill_session_titles("chatgpt_codex", titles)

        # One-time fast backfill of recent Codex quota samples when upgrading an existing DB
        if not db.has_quota_history("codex") and jsonl_files:
            backfill_samples: list[tuple[str, str, str, float, float, float | None]] = []
            recent_cutoff = now - 7 * 86400
            newest_files = sorted(jsonl_files, key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)[:6]
            for fpath in newest_files:
                try:
                    st = fpath.stat()
                    with open(fpath, "rb") as f:
                        if st.st_size > 2 * 1024 * 1024:
                            f.seek(st.st_size - 2 * 1024 * 1024)
                            f.readline()
                        for raw_line in f:
                            if b"rate_limits" not in raw_line:
                                continue
                            try:
                                obj = _read_json(raw_line.decode("utf-8", errors="replace").strip())
                            except Exception:
                                continue
                            if not isinstance(obj, dict) or obj.get("type") != "event_msg":
                                continue
                            payload = obj.get("payload")
                            if not isinstance(payload, dict) or payload.get("type") != "token_count":
                                continue
                            rl = payload.get("rate_limits")
                            ts = quota_timestamp(obj.get("timestamp"))
                            if not isinstance(rl, dict) or ts is None or ts > now or ts < recent_cutoff:
                                continue
                            if rl.get("limit_id") not in (None, "codex"):
                                continue
                            cand = normalize_codex_quota(rl, ts, "codex_session")
                            if cand is not None:
                                for w in cand.get("windows") or []:
                                    if w.get("key") and w.get("remaining_pct") is not None:
                                        backfill_samples.append(
                                            ("codex", "codex", str(w["key"]), float(ts), float(w["remaining_pct"]), w.get("resets_at"))
                                        )
                except OSError:
                    continue
            if backfill_samples:
                db.record_quota_samples(backfill_samples)

        # Merge cached quota info if available
        cached_limits = read_codex_rate_limits(config)
        block = cached_limits.get("codex", cached_limits.get("rate_limits"))
        cache_quota = normalize_codex_quota(
            block,
            block.get("cached_at", cached_limits.get("ts")) if isinstance(block, dict) else None,
            "tokentracker_cache",
        )
        if cache_quota is not None and cache_quota["observed_at"] is not None:
            if cache_quota["observed_at"] <= now:
                db.save_codex_quota(cache_quota)
        return {
            "files_scanned": files_scanned,
            "events_upserted": total_upserted,
            "rate_limits": self.latest_rate_limits or cached_limits,
            "limits_cache": cached_limits,
            "codex_quota": db.get_codex_quota() or cache_quota,
        }
