"""SQLite persistence layer with 30-day retention and incremental cursor tracking."""

from __future__ import annotations

import datetime
import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable, Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]


BEIJING_TZ = datetime.timezone(datetime.timedelta(hours=8), name="CST")


def resolve_timezone(tz_name: str = "Asia/Shanghai") -> datetime.tzinfo:
    """Resolve timezone deterministically without requiring Windows tzdata for Beijing Time (UTC+8)."""
    key = (tz_name or "Asia/Shanghai").strip()
    if key in ("Asia/Shanghai", "Asia/Chongqing", "Asia/Harbin", "PRC", "UTC+8", "CST", "+08:00"):
        return BEIJING_TZ
    if key.upper() in ("UTC", "ETC/UTC", "GMT"):
        return datetime.timezone.utc
    if ZoneInfo is not None:
        try:
            return ZoneInfo(key)
        except Exception:
            pass
    return BEIJING_TZ


def tz_offset_modifier(tz_name: str = "Asia/Shanghai") -> str:
    tz = resolve_timezone(tz_name)
    offset = datetime.datetime.now(tz).utcoffset() or datetime.timedelta(hours=8)
    secs = int(offset.total_seconds())
    return f"{secs:+d} seconds"


def beijing_buckets(ts: float, tz_name: str = "Asia/Shanghai") -> tuple[str, str]:
    """Return (hour_bucket, day_bucket) strings in Beijing Time (UTC+8 by default)."""
    dt = datetime.datetime.fromtimestamp(ts, tz=resolve_timezone(tz_name))
    return dt.strftime("%Y-%m-%d %H:00"), dt.strftime("%Y-%m-%d")


def local_buckets(ts: float) -> tuple[str, str]:
    """Backward-compatible alias returning Beijing Time (UTC+8) buckets."""
    return beijing_buckets(ts, "Asia/Shanghai")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS network_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    sys_proxy_enabled INTEGER,
    sys_proxy_server TEXT,
    msix_proxy_server TEXT,
    primary_exit_ip TEXT,
    primary_country TEXT,
    conflict_count INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_net_snap_ts ON network_snapshots(ts);

CREATE TABLE IF NOT EXISTS exit_ip_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    channel TEXT NOT NULL,
    old_ip TEXT,
    new_ip TEXT NOT NULL,
    old_country TEXT,
    new_country TEXT,
    city TEXT,
    isp TEXT,
    is_risky INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_exit_ip_ts ON exit_ip_events(ts);
CREATE INDEX IF NOT EXISTS idx_exit_ip_channel ON exit_ip_events(channel, ts);

CREATE TABLE IF NOT EXISTS endpoint_probes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    channel TEXT NOT NULL,
    target_id TEXT NOT NULL,
    target_name TEXT,
    url TEXT NOT NULL,
    ok INTEGER NOT NULL,
    status_code INTEGER,
    latency_ms REAL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_ep_probes_ts ON endpoint_probes(ts);

CREATE TABLE IF NOT EXISTS token_events (
    dedup_key TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    hour_bucket TEXT NOT NULL,
    day_bucket TEXT NOT NULL,
    source TEXT NOT NULL,
    app_group TEXT NOT NULL,
    session_id TEXT,
    session_title TEXT,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    cost_estimated INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tok_ts ON token_events(ts);
CREATE INDEX IF NOT EXISTS idx_tok_day ON token_events(day_bucket, app_group);
CREATE INDEX IF NOT EXISTS idx_tok_hour ON token_events(hour_bucket, app_group);
CREATE INDEX IF NOT EXISTS idx_tok_source ON token_events(source, ts);
CREATE INDEX IF NOT EXISTS idx_tok_session ON token_events(session_id);

CREATE TABLE IF NOT EXISTS parser_cursors (
    file_path TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    file_size INTEGER NOT NULL,
    byte_offset INTEGER NOT NULL,
    extra_json TEXT,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS antigravity_quota_observation (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    observed_at REAL NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS codex_quota_observation (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    observed_at REAL NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS codex_quota_notifications (
    window_key TEXT NOT NULL,
    resets_at INTEGER NOT NULL,
    PRIMARY KEY (window_key, resets_at)
);

CREATE TABLE IF NOT EXISTS quota_history (
    provider TEXT NOT NULL,
    group_key TEXT NOT NULL,
    window_key TEXT NOT NULL,
    ts REAL NOT NULL,
    remaining_pct REAL NOT NULL,
    resets_at REAL,
    PRIMARY KEY (provider, group_key, window_key, ts)
);
CREATE INDEX IF NOT EXISTS idx_quota_hist_lookup ON quota_history(provider, group_key, window_key, ts DESC);

CREATE TABLE IF NOT EXISTS alert_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    dedup_key TEXT NOT NULL,
    severity TEXT NOT NULL,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL,
    resolved_at REAL
);
CREATE INDEX IF NOT EXISTS idx_alert_ts ON alert_history(ts);
CREATE INDEX IF NOT EXISTS idx_alert_dedup ON alert_history(dedup_key, resolved_at);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    status_locked INTEGER NOT NULL DEFAULT 0,
    resume_featured INTEGER NOT NULL DEFAULT 0,
    category TEXT NOT NULL DEFAULT '个人项目',
    role TEXT NOT NULL DEFAULT '独立开发',
    summary TEXT NOT NULL DEFAULT '',
    start_date TEXT NOT NULL DEFAULT '',
    end_date TEXT NOT NULL DEFAULT '',
    workspace_paths_json TEXT NOT NULL DEFAULT '[]',
    tech_stack_json TEXT NOT NULL DEFAULT '[]',
    highlights_json TEXT NOT NULL DEFAULT '[]',
    metrics_json TEXT NOT NULL DEFAULT '[]',
    links_json TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_projects_status ON projects(status, resume_featured, updated_at);

CREATE TABLE IF NOT EXISTS project_milestones (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    promoted_to_highlight INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    completed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_proj_ms_pid ON project_milestones(project_id, done, created_at);

CREATE TABLE IF NOT EXISTS ignored_project_paths (
    norm_path TEXT PRIMARY KEY,
    raw_path TEXT NOT NULL,
    ignored_at REAL NOT NULL
);
"""


class MonitorDB:
    """Thread-safe SQLite store for network snapshots, probes, token events, and alerts."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # Codex quota observation
    # ------------------------------------------------------------------
    def get_codex_quota(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM codex_quota_observation WHERE id = 1"
            ).fetchone()
            return json.loads(row["payload_json"]) if row is not None else None

    def save_codex_quota(self, observation: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO codex_quota_observation (id, observed_at, payload_json)
                VALUES (1, ?, ?)
                ON CONFLICT (id) DO UPDATE SET
                    observed_at = excluded.observed_at, payload_json = excluded.payload_json
                WHERE excluded.observed_at > codex_quota_observation.observed_at
                """,
                (observation["observed_at"], json.dumps(observation)),
            )
            obs_at = observation.get("observed_at")
            if obs_at is not None:
                rows = [
                    ("codex", "codex", str(w["key"]), float(obs_at), float(w["remaining_pct"]), w.get("resets_at"))
                    for w in (observation.get("windows") or [])
                    if w.get("key") and w.get("remaining_pct") is not None
                ]
                if rows:
                    self._conn.executemany(
                        """
                        INSERT OR REPLACE INTO quota_history (provider, group_key, window_key, ts, remaining_pct, resets_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        rows,
                    )
            self._conn.commit()

    # ------------------------------------------------------------------
    def get_antigravity_quota(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM antigravity_quota_observation WHERE id = 1"
            ).fetchone()
            return json.loads(row["payload_json"]) if row is not None else None

    def save_antigravity_quota(self, observation: dict[str, Any]) -> bool:
        """Persist latest Antigravity quota and isolate burn-rate history when CLI account changes."""
        switched = False
        with self._lock:
            prev_row = self._conn.execute(
                "SELECT observed_at, payload_json FROM antigravity_quota_observation WHERE id = 1"
            ).fetchone()
            prev_obs = json.loads(prev_row["payload_json"]) if prev_row is not None else None
            prev_email = str((prev_obs or {}).get("account_email") or "").strip().lower() or None
            new_email = str(observation.get("account_email") or "").strip().lower() or None

            to_save = dict(observation)
            obs_at = float(observation["observed_at"])
            if new_email:
                to_save["account_email"] = new_email
                if prev_email and prev_email != new_email:
                    switched = True
                    to_save["account_first_seen_at"] = obs_at
                    to_save["account_switched_at"] = obs_at
                    # Reset burn-rate history so the previous account's percentages don't mix in
                    self._conn.execute("DELETE FROM quota_history WHERE provider = 'antigravity'")
                elif prev_email == new_email:
                    first_seen = (prev_obs or {}).get("account_first_seen_at") or (prev_obs or {}).get("observed_at") or obs_at
                    to_save["account_first_seen_at"] = float(first_seen)
                    if (prev_obs or {}).get("account_switched_at"):
                        to_save["account_switched_at"] = float(prev_obs["account_switched_at"])
                else:
                    # First time capturing account_email on an existing DB: anchor first_seen to earliest history
                    min_row = self._conn.execute(
                        "SELECT MIN(ts) AS min_ts FROM quota_history WHERE provider = 'antigravity'"
                    ).fetchone()
                    earliest = min_row["min_ts"] if (min_row is not None and min_row["min_ts"] is not None) else None
                    prev_ts = (prev_obs or {}).get("observed_at")
                    cands = [float(x) for x in (earliest, prev_ts, obs_at) if x is not None]
                    to_save["account_first_seen_at"] = min(cands) if cands else obs_at

            if switched:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO antigravity_quota_observation (id, observed_at, payload_json)
                    VALUES (1, ?, ?)
                    """,
                    (obs_at, json.dumps(to_save)),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO antigravity_quota_observation (id, observed_at, payload_json)
                    VALUES (1, ?, ?)
                    ON CONFLICT (id) DO UPDATE SET
                        observed_at = excluded.observed_at, payload_json = excluded.payload_json
                    WHERE excluded.observed_at > antigravity_quota_observation.observed_at
                    """,
                    (obs_at, json.dumps(to_save)),
                )

            rows = []
            for g in to_save.get("groups") or []:
                gkey = str(g.get("name") or "").strip().lower()
                if not gkey:
                    continue
                for w in g.get("windows") or []:
                    period = str(w.get("period") or "")
                    if period and w.get("remaining_pct") is not None:
                        rows.append(
                            ("antigravity", gkey, period, obs_at, float(w["remaining_pct"]), w.get("resets_at"))
                        )
            if rows:
                self._conn.executemany(
                    """
                    INSERT OR REPLACE INTO quota_history (provider, group_key, window_key, ts, remaining_pct, resets_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
            self._conn.commit()
        return switched

    def record_quota_samples(
        self,
        samples: Iterable[tuple[str, str, str, float, float, float | None]],
    ) -> int:
        rows = list(samples)
        if not rows:
            return 0
        with self._lock:
            self._conn.executemany(
                """
                INSERT OR REPLACE INTO quota_history (provider, group_key, window_key, ts, remaining_pct, resets_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            self._conn.commit()
            return len(rows)

    def has_quota_history(self, provider: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM quota_history WHERE provider = ? LIMIT 1",
                (provider,),
            ).fetchone()
            return row is not None

    def get_quota_history(
        self,
        provider: str,
        group_key: str,
        window_key: str,
        *,
        since_ts: float,
        limit: int = 500,
    ) -> list[tuple[float, float, float | None]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT ts, remaining_pct, resets_at
                FROM quota_history
                WHERE provider = ? AND group_key = ? AND window_key = ? AND ts >= ?
                ORDER BY ts DESC
                LIMIT ?
                """,
                (provider, group_key, window_key, since_ts, limit),
            ).fetchall()
            return [(float(r["ts"]), float(r["remaining_pct"]), r["resets_at"]) for r in reversed(rows)]

    def claim_codex_quota_notification(self, window_key: str, resets_at: int) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO codex_quota_notifications (window_key, resets_at) VALUES (?, ?)",
                (window_key, resets_at),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def release_codex_quota_notification(self, window_key: str, resets_at: int) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM codex_quota_notifications WHERE window_key = ? AND resets_at = ?",
                (window_key, resets_at),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Parser cursors
    # ------------------------------------------------------------------
    def get_cursor(self, file_path: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT file_path, mtime_ns, file_size, byte_offset, extra_json, updated_at "
                "FROM parser_cursors WHERE file_path = ?",
                (file_path,),
            ).fetchone()
            if not row:
                return None
            return {
                "file_path": row["file_path"],
                "mtime_ns": row["mtime_ns"],
                "file_size": row["file_size"],
                "byte_offset": row["byte_offset"],
                "extra": json.loads(row["extra_json"]) if row["extra_json"] else {},
                "updated_at": row["updated_at"],
            }

    def set_cursor(
        self,
        file_path: str,
        mtime_ns: int,
        file_size: int,
        byte_offset: int,
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO parser_cursors (file_path, mtime_ns, file_size, byte_offset, extra_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_path) DO UPDATE SET
                    mtime_ns=excluded.mtime_ns,
                    file_size=excluded.file_size,
                    byte_offset=excluded.byte_offset,
                    extra_json=excluded.extra_json,
                    updated_at=excluded.updated_at
                """,
                (
                    file_path,
                    mtime_ns,
                    file_size,
                    byte_offset,
                    json.dumps(extra or {}, ensure_ascii=False),
                    time.time(),
                ),
            )
            self._conn.commit()

    def clear_cursors_by_prefix(self, prefix: str = "") -> None:
        with self._lock:
            if prefix:
                self._conn.execute("DELETE FROM parser_cursors WHERE file_path LIKE ?", (prefix + "%",))
            else:
                self._conn.execute("DELETE FROM parser_cursors")
            self._conn.commit()

    # ------------------------------------------------------------------
    # Token events
    # ------------------------------------------------------------------
    def upsert_token_events(self, events: Iterable[dict[str, Any]]) -> int:
        rows = []
        for e in events:
            ts = float(e["ts"])
            hour_b, day_b = local_buckets(ts)
            rows.append(
                (
                    str(e["dedup_key"]),
                    ts,
                    hour_b,
                    day_b,
                    str(e["source"]),
                    str(e["app_group"]),
                    e.get("session_id"),
                    e.get("session_title"),
                    str(e.get("model") or "unknown"),
                    int(e.get("input_tokens") or 0),
                    int(e.get("cached_input_tokens") or 0),
                    int(e.get("cache_write_tokens") or 0),
                    int(e.get("output_tokens") or 0),
                    int(e.get("reasoning_tokens") or 0),
                    int(e.get("total_tokens") or 0),
                    float(e.get("cost_usd") or 0.0),
                    1 if e.get("cost_estimated") else 0,
                )
            )
        if not rows:
            return 0
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO token_events (
                    dedup_key, ts, hour_bucket, day_bucket, source, app_group,
                    session_id, session_title, model,
                    input_tokens, cached_input_tokens, cache_write_tokens,
                    output_tokens, reasoning_tokens, total_tokens,
                    cost_usd, cost_estimated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dedup_key) DO UPDATE SET
                    ts=excluded.ts,
                    hour_bucket=excluded.hour_bucket,
                    day_bucket=excluded.day_bucket,
                    session_title=COALESCE(excluded.session_title, token_events.session_title),
                    model=excluded.model,
                    input_tokens=excluded.input_tokens,
                    cached_input_tokens=excluded.cached_input_tokens,
                    cache_write_tokens=excluded.cache_write_tokens,
                    output_tokens=excluded.output_tokens,
                    reasoning_tokens=excluded.reasoning_tokens,
                    total_tokens=excluded.total_tokens,
                    cost_usd=excluded.cost_usd,
                    cost_estimated=excluded.cost_estimated
                """,
                rows,
            )
            self._conn.commit()
        return len(rows)

    def get_earliest_source_ts(self, source: str) -> Optional[float]:
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(ts) AS min_ts FROM token_events WHERE source = ?",
                (source,),
            ).fetchone()
            return float(row["min_ts"]) if row and row["min_ts"] is not None else None

    def delete_tokentracker_codex_overlapping(self, min_direct_ts: float) -> int:
        """Remove any TokenTracker codex buckets that overlap direct codex session records."""
        # Floor min_direct_ts to start of its UTC hour so partial hours don't double count
        cutoff = float(int(min_direct_ts // 3600) * 3600)
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM token_events WHERE source = 'tokentracker:codex' AND ts >= ?",
                (cutoff,),
            )
            self._conn.commit()
            return cur.rowcount

    def _range_cutoff_ts(self, range_key: str, tz_name: str = "Asia/Shanghai") -> float:
        now = datetime.datetime.now(resolve_timezone(tz_name))
        if range_key == "today":
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            return start.timestamp()
        if range_key == "24h":
            return time.time() - 86400
        if range_key == "7d":
            start = (now - datetime.timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
            return start.timestamp()
        if range_key == "30d":
            start = (now - datetime.timedelta(days=29)).replace(hour=0, minute=0, second=0, microsecond=0)
            return start.timestamp()
        return 0.0

    def get_today_totals(self, usd_to_cny: float = 7.25, tz_name: str = "Asia/Shanghai") -> dict[str, Any]:
        cutoff = self._range_cutoff_ts("today", tz_name=tz_name)
        rate = float(usd_to_cny or 7.25)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens,
                    COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                    COUNT(*) AS event_count
                FROM token_events
                WHERE ts >= ?
                """,
                (cutoff,),
            ).fetchone()
            by_app_rows = self._conn.execute(
                """
                SELECT app_group,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS cost_usd
                FROM token_events
                WHERE ts >= ?
                GROUP BY app_group
                """,
                (cutoff,),
            ).fetchall()
        d = dict(row) if row else {}
        d["by_app"] = {
            r["app_group"]: {
                "total_tokens": r["total_tokens"],
                "cost_usd": round(float(r["cost_usd"]), 4),
                "cost_cny": round(float(r["cost_usd"]) * rate, 2),
            }
            for r in by_app_rows
        }
        cost_usd = round(float(d.get("cost_usd", 0.0)), 4)
        d["cost_usd"] = cost_usd
        d["cost_cny"] = round(cost_usd * rate, 2)
        d["usd_to_cny_rate"] = rate
        d["timezone"] = tz_name
        return d

    def get_token_summary(
        self,
        range_key: str = "7d",
        app_filter: str = "all",
        usd_to_cny: float = 7.25,
        tz_name: str = "Asia/Shanghai",
    ) -> dict[str, Any]:
        cutoff = self._range_cutoff_ts(range_key, tz_name=tz_name)
        rate = float(usd_to_cny or 7.25)
        tz_mod = tz_offset_modifier(tz_name)
        where = ["ts >= ?"]
        params: list[Any] = [cutoff]
        if app_filter and app_filter != "all":
            where.append("app_group = ?")
            params.append(app_filter)
        where_sql = " AND ".join(where)

        bucket_fmt = "%Y-%m-%d %H:00" if range_key in ("today", "24h") else "%Y-%m-%d"
        bucket_expr = f"strftime('{bucket_fmt}', ts, 'unixepoch', ?)"

        with self._lock:
            totals_row = self._conn.execute(
                f"""
                SELECT
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens,
                    COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                    COUNT(*) AS event_count
                FROM token_events
                WHERE {where_sql}
                """,
                params,
            ).fetchone()

            by_app = []
            for r in self._conn.execute(
                f"""
                SELECT app_group,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                       COUNT(*) AS event_count
                FROM token_events
                WHERE {where_sql}
                GROUP BY app_group
                ORDER BY total_tokens DESC
                """,
                params,
            ).fetchall():
                item = dict(r)
                c_usd = round(float(item.get("cost_usd") or 0.0), 4)
                item["cost_usd"] = c_usd
                item["cost_cny"] = round(c_usd * rate, 2)
                by_app.append(item)

            by_model = []
            for r in self._conn.execute(
                f"""
                SELECT model, app_group,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens,
                       COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                       MAX(cost_estimated) AS cost_estimated,
                       COUNT(*) AS event_count
                FROM token_events
                WHERE {where_sql}
                GROUP BY model, app_group
                ORDER BY total_tokens DESC
                LIMIT 100
                """,
                params,
            ).fetchall():
                item = dict(r)
                c_usd = round(float(item.get("cost_usd") or 0.0), 4)
                item["cost_usd"] = c_usd
                item["cost_cny"] = round(c_usd * rate, 2)
                by_model.append(item)

            series = []
            for r in self._conn.execute(
                f"""
                SELECT {bucket_expr} AS bucket, app_group,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS cost_usd
                FROM token_events
                WHERE {where_sql}
                GROUP BY bucket, app_group
                ORDER BY bucket ASC
                """,
                [tz_mod, *params],
            ).fetchall():
                item = dict(r)
                c_usd = round(float(item.get("cost_usd") or 0.0), 4)
                item["cost_usd"] = c_usd
                item["cost_cny"] = round(c_usd * rate, 2)
                series.append(item)

            kpi_7d = self._conn.execute(
                "SELECT COALESCE(SUM(total_tokens),0) AS t, COALESCE(SUM(cost_usd),0.0) AS c FROM token_events WHERE ts >= ?",
                (self._range_cutoff_ts("7d", tz_name=tz_name),),
            ).fetchone()
            kpi_30d = self._conn.execute(
                "SELECT COALESCE(SUM(total_tokens),0) AS t, COALESCE(SUM(cost_usd),0.0) AS c FROM token_events WHERE ts >= ?",
                (self._range_cutoff_ts("30d", tz_name=tz_name),),
            ).fetchone()

        totals = dict(totals_row) if totals_row else {}
        cached = int(totals.get("cached_input_tokens", 0))
        denom = (
            int(totals.get("input_tokens", 0))
            + cached
            + int(totals.get("cache_write_tokens", 0))
        )
        cache_hit_rate = round((cached / denom) * 100.0, 1) if denom > 0 else 0.0
        totals["cache_hit_rate"] = min(cache_hit_rate, 100.0)
        tot_usd = round(float(totals.get("cost_usd", 0.0)), 4)
        totals["cost_usd"] = tot_usd
        totals["cost_cny"] = round(tot_usd * rate, 2)

        c7 = round(float(kpi_7d["c"]), 4)
        c30 = round(float(kpi_30d["c"]), 4)
        return {
            "range": range_key,
            "app_filter": app_filter,
            "timezone": tz_name,
            "usd_to_cny_rate": rate,
            "bucket_type": "hour" if range_key in ("today", "24h") else "day",
            "totals": totals,
            "kpi_7d": {"total_tokens": int(kpi_7d["t"]), "cost_usd": c7, "cost_cny": round(c7 * rate, 2)},
            "kpi_30d": {"total_tokens": int(kpi_30d["t"]), "cost_usd": c30, "cost_cny": round(c30 * rate, 2)},
            "by_app": by_app,
            "by_model": by_model,
            "series": series,
        }

    def get_daily_token_series(
        self,
        range_key: str = "30d",
        app_filter: str = "all",
        usd_to_cny: float = 7.25,
        tz_name: str = "Asia/Shanghai",
    ) -> list[dict[str, Any]]:
        """Always aggregate by Beijing day bucket for Excel daily CSV export."""
        cutoff = self._range_cutoff_ts(range_key, tz_name=tz_name)
        rate = float(usd_to_cny or 7.25)
        tz_mod = tz_offset_modifier(tz_name)
        where = ["ts >= ?"]
        params: list[Any] = [cutoff]
        if app_filter and app_filter != "all":
            where.append("app_group = ?")
            params.append(app_filter)
        where_sql = " AND ".join(where)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT strftime('%Y-%m-%d', ts, 'unixepoch', ?) AS day_bucket, app_group,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                       COUNT(*) AS event_count
                FROM token_events
                WHERE {where_sql}
                GROUP BY day_bucket, app_group
                ORDER BY day_bucket ASC, app_group ASC
                """,
                [tz_mod, *params],
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            c_usd = round(float(item.get("cost_usd") or 0.0), 4)
            item["cost_usd"] = c_usd
            item["cost_cny"] = round(c_usd * rate, 2)
            out.append(item)
        return out

    def get_token_sessions(
        self,
        limit: int = 40,
        app_filter: str = "all",
        usd_to_cny: float = 7.25,
        tz_name: str = "Asia/Shanghai",
        range_key: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        rate = float(usd_to_cny or 7.25)
        where = ["session_id IS NOT NULL AND session_id != ''"]
        params: list[Any] = []
        if range_key:
            cutoff = self._range_cutoff_ts(range_key, tz_name=tz_name)
            if cutoff > 0:
                where.append("ts >= ?")
                params.append(cutoff)
        if app_filter and app_filter != "all":
            where.append("app_group = ?")
            params.append(app_filter)
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT session_id,
                       COALESCE(MAX(session_title), session_id) AS session_title,
                       app_group,
                       source,
                       GROUP_CONCAT(DISTINCT model) AS models,
                       MIN(ts) AS started_at,
                       MAX(ts) AS last_at,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                       COUNT(*) AS turns
                FROM token_events
                WHERE {' AND '.join(where)}
                GROUP BY session_id, app_group
                ORDER BY last_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            c_usd = round(float(item.get("cost_usd") or 0.0), 4)
            item["cost_usd"] = c_usd
            item["cost_cny"] = round(c_usd * rate, 2)
            out.append(item)
        return out

    # ------------------------------------------------------------------
    # Network snapshots, Exit IP events & Endpoint probes
    # ------------------------------------------------------------------
    def record_network_snapshot(
        self,
        sys_proxy_enabled: bool,
        sys_proxy_server: Optional[str],
        msix_proxy_server: Optional[str],
        primary_exit_ip: Optional[str],
        primary_country: Optional[str],
        conflict_count: int,
        payload: dict[str, Any],
        ts: Optional[float] = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO network_snapshots (
                    ts, sys_proxy_enabled, sys_proxy_server, msix_proxy_server,
                    primary_exit_ip, primary_country, conflict_count, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts or time.time(),
                    1 if sys_proxy_enabled else 0,
                    sys_proxy_server,
                    msix_proxy_server,
                    primary_exit_ip,
                    primary_country,
                    conflict_count,
                    json.dumps(payload, ensure_ascii=False),
                ),
            )
            self._conn.commit()

    def get_last_exit_ip(self, channel: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT new_ip, new_country, city, isp, ts FROM exit_ip_events WHERE channel = ? ORDER BY id DESC LIMIT 1",
                (channel,),
            ).fetchone()
            return dict(row) if row else None

    def record_exit_ip_event(
        self,
        channel: str,
        old_ip: Optional[str],
        new_ip: str,
        old_country: Optional[str],
        new_country: Optional[str],
        city: Optional[str],
        isp: Optional[str],
        is_risky: bool,
        ts: Optional[float] = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO exit_ip_events (
                    ts, channel, old_ip, new_ip, old_country, new_country, city, isp, is_risky
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts or time.time(),
                    channel,
                    old_ip,
                    new_ip,
                    old_country,
                    new_country,
                    city,
                    isp,
                    1 if is_risky else 0,
                ),
            )
            self._conn.commit()

    def record_endpoint_probes(self, probes: Iterable[dict[str, Any]], ts: Optional[float] = None) -> None:
        now = ts or time.time()
        rows = [
            (
                now,
                p["channel"],
                p["target_id"],
                p.get("target_name"),
                p["url"],
                1 if p.get("ok") else 0,
                p.get("status_code"),
                p.get("latency_ms"),
                p.get("error"),
            )
            for p in probes
        ]
        if not rows:
            return
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO endpoint_probes (
                    ts, channel, target_id, target_name, url, ok, status_code, latency_ms, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            self._conn.commit()

    def get_network_history(self, days: int = 7) -> dict[str, Any]:
        cutoff = time.time() - max(1, days) * 86400
        with self._lock:
            ip_events = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM exit_ip_events WHERE ts >= ? ORDER BY ts DESC LIMIT 200",
                    (cutoff,),
                ).fetchall()
            ]
            probes = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM endpoint_probes WHERE ts >= ? ORDER BY ts DESC LIMIT 300",
                    (cutoff,),
                ).fetchall()
            ]
        return {
            "days": days,
            "exit_ip_events": ip_events,
            "endpoint_probes": probes,
            "endpoint_stats": self.get_endpoint_stats(days=days),
        }

    # ------------------------------------------------------------------
    # Alerts
    # ------------------------------------------------------------------
    def record_alert(
        self,
        dedup_key: str,
        severity: str,
        category: str,
        title: str,
        detail: str,
        ts: Optional[float] = None,
        resolved_at: Optional[float] = None,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO alert_history (ts, dedup_key, severity, category, title, detail, resolved_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (ts or time.time(), dedup_key, severity, category, title, detail, resolved_at),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def resolve_stale_point_in_time_alerts(self) -> int:
        """Mark historical point-in-time EXIT_IP_CHANGED rows as resolved=ts so they don't stay ACTIVE."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE alert_history SET resolved_at = ts WHERE dedup_key LIKE 'EXIT_IP_CHANGED:%' AND resolved_at IS NULL"
            )
            self._conn.commit()
            return cur.rowcount

    def backfill_session_titles(self, app_group: str, title_map: dict[str, str]) -> int:
        """Update sessions whose stored title was NULL or placeholder UUID once real titles are available."""
        if not title_map:
            return 0
        updated = 0
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT session_id FROM token_events
                WHERE app_group = ? AND session_id IS NOT NULL
                  AND (session_title IS NULL OR session_title = '' OR session_title = session_id OR session_title LIKE 'Antigravity %')
                """,
                (app_group,),
            ).fetchall()
            for r in rows:
                sid = r["session_id"]
                new_title = title_map.get(sid)
                if new_title:
                    cur = self._conn.execute(
                        "UPDATE token_events SET session_title = ? WHERE app_group = ? AND session_id = ?",
                        (new_title, app_group, sid),
                    )
                    updated += cur.rowcount
            if updated:
                self._conn.commit()
        return updated

    def get_endpoint_stats(self, days: int = 7) -> list[dict[str, Any]]:
        """Aggregate success rate, average latency, and max latency per channel & endpoint."""
        cutoff = time.time() - max(1, days) * 86400
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT channel, target_id,
                       COALESCE(MAX(target_name), target_id) AS target_name,
                       COUNT(*) AS total_checks,
                       SUM(ok) AS ok_checks,
                       ROUND(AVG(CASE WHEN ok = 1 THEN latency_ms END), 1) AS avg_latency_ms,
                       ROUND(MAX(CASE WHEN ok = 1 THEN latency_ms END), 1) AS max_latency_ms,
                       MAX(ts) AS last_ts
                FROM endpoint_probes
                WHERE ts >= ?
                GROUP BY channel, target_id
                ORDER BY channel ASC, target_id ASC
                """,
                (cutoff,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            tot = int(d["total_checks"] or 0)
            ok = int(d["ok_checks"] or 0)
            d["success_rate"] = round((ok / tot) * 100.0, 1) if tot > 0 else 0.0
            out.append(d)
        return out

    def resolve_alerts(self, dedup_key: str, ts: Optional[float] = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE alert_history SET resolved_at = ? WHERE dedup_key = ? AND resolved_at IS NULL",
                (ts or time.time(), dedup_key),
            )
            self._conn.commit()
            return cur.rowcount

    def get_alerts(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM alert_history ORDER BY ts DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Permanent Project Tracker tables (NEVER pruned by 30-day retention)
    # ------------------------------------------------------------------
    @staticmethod
    def _decode_json_list(raw: Any) -> list[Any]:
        if isinstance(raw, list):
            return raw
        if not raw:
            return []
        try:
            parsed = json.loads(str(raw))
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []

    def _row_to_project(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "name": str(row["name"]),
            "status": str(row["status"] or "active"),
            "status_locked": bool(row["status_locked"]),
            "resume_featured": bool(row["resume_featured"]),
            "category": str(row["category"] or "个人项目"),
            "role": str(row["role"] or "独立开发"),
            "summary": str(row["summary"] or ""),
            "start_date": str(row["start_date"] or ""),
            "end_date": str(row["end_date"] or ""),
            "workspace_paths": [str(x) for x in self._decode_json_list(row["workspace_paths_json"]) if str(x).strip()],
            "tech_stack": [str(x) for x in self._decode_json_list(row["tech_stack_json"]) if str(x).strip()],
            "highlights": [str(x) for x in self._decode_json_list(row["highlights_json"]) if str(x).strip()],
            "metrics": [
                {"label": str(m.get("label") or "").strip(), "value": str(m.get("value") or "").strip()}
                for m in self._decode_json_list(row["metrics_json"])
                if isinstance(m, dict) and (str(m.get("label") or "").strip() or str(m.get("value") or "").strip())
            ],
            "links": [
                {"label": str(lk.get("label") or "链接").strip(), "url": str(lk.get("url") or "").strip()}
                for lk in self._decode_json_list(row["links_json"])
                if isinstance(lk, dict) and str(lk.get("url") or "").strip()
            ],
            "notes": str(row["notes"] or ""),
            "sort_order": int(row["sort_order"] or 0),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def _row_to_milestone(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "project_id": str(row["project_id"]),
            "title": str(row["title"]),
            "done": bool(row["done"]),
            "promoted_to_highlight": bool(row["promoted_to_highlight"]),
            "created_at": float(row["created_at"]),
            "completed_at": float(row["completed_at"]) if row["completed_at"] is not None else None,
        }

    def list_projects(self) -> list[dict[str, Any]]:
        with self._lock:
            proj_rows = self._conn.execute(
                "SELECT * FROM projects ORDER BY resume_featured DESC, sort_order ASC, updated_at DESC"
            ).fetchall()
            ms_rows = self._conn.execute(
                "SELECT * FROM project_milestones ORDER BY done ASC, created_at ASC"
            ).fetchall()
        ms_by_pid: dict[str, list[dict[str, Any]]] = {}
        for r in ms_rows:
            m = self._row_to_milestone(r)
            ms_by_pid.setdefault(m["project_id"], []).append(m)
        out: list[dict[str, Any]] = []
        for r in proj_rows:
            p = self._row_to_project(r)
            p["milestones"] = ms_by_pid.get(p["id"], [])
            out.append(p)
        return out

    def get_project(self, project_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
            if not row:
                return None
            ms_rows = self._conn.execute(
                "SELECT * FROM project_milestones WHERE project_id = ? ORDER BY done ASC, created_at ASC",
                (project_id,),
            ).fetchall()
        p = self._row_to_project(row)
        p["milestones"] = [self._row_to_milestone(r) for r in ms_rows]
        return p

    def upsert_project(self, data: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        pid = str(data.get("id") or f"proj_{uuid.uuid4().hex[:10]}")
        existing = self.get_project(pid)
        name = str(data.get("name") or (existing["name"] if existing else "未命名项目")).strip()
        if not name:
            raise ValueError("项目名称不能为空")
        status = str(data.get("status") or (existing["status"] if existing else "active")).strip()
        if status not in ("active", "completed", "paused"):
            status = "active"
        if "status_locked" in data:
            status_locked = 1 if data["status_locked"] else 0
        elif existing is not None and "status" in data and data["status"] != existing["status"]:
            status_locked = 1
        else:
            status_locked = 1 if (existing and existing["status_locked"]) else 0

        def _clean_str_list(val: Any, fallback: list[str]) -> list[str]:
            if val is None:
                return fallback
            if not isinstance(val, list):
                return fallback
            seen: list[str] = []
            for item in val:
                s = str(item or "").strip()
                if s and s not in seen:
                    seen.append(s)
            return seen

        def _clean_metrics(val: Any, fallback: list[dict[str, str]]) -> list[dict[str, str]]:
            if val is None:
                return fallback
            if not isinstance(val, list):
                return fallback
            out_m = []
            for m in val:
                if isinstance(m, dict):
                    lbl = str(m.get("label") or "").strip()
                    v = str(m.get("value") or "").strip()
                    if lbl or v:
                        out_m.append({"label": lbl, "value": v})
            return out_m

        def _clean_links(val: Any, fallback: list[dict[str, str]]) -> list[dict[str, str]]:
            if val is None:
                return fallback
            if not isinstance(val, list):
                return fallback
            out_l = []
            for lk in val:
                if isinstance(lk, dict):
                    url = str(lk.get("url") or "").strip()
                    lbl = str(lk.get("label") or "链接").strip()
                    if url:
                        out_l.append({"label": lbl, "url": url})
            return out_l

        resume_featured = 1 if (
            bool(data["resume_featured"]) if "resume_featured" in data else (existing["resume_featured"] if existing else False)
        ) else 0
        category = str(data["category"]).strip() if "category" in data else (existing["category"] if existing else "个人项目")
        role = str(data["role"]).strip() if "role" in data else (existing["role"] if existing else "独立开发")
        summary = str(data["summary"]).strip() if "summary" in data else (existing["summary"] if existing else "")
        start_date = str(data["start_date"]).strip() if "start_date" in data else (existing["start_date"] if existing else "")
        end_date = str(data["end_date"]).strip() if "end_date" in data else (existing["end_date"] if existing else "")
        workspace_paths = _clean_str_list(data.get("workspace_paths"), existing["workspace_paths"] if existing else [])
        tech_stack = _clean_str_list(data.get("tech_stack"), existing["tech_stack"] if existing else [])
        highlights = _clean_str_list(data.get("highlights"), existing["highlights"] if existing else [])
        metrics = _clean_metrics(data.get("metrics"), existing["metrics"] if existing else [])
        links = _clean_links(data.get("links"), existing["links"] if existing else [])
        notes = str(data["notes"]) if "notes" in data else (existing["notes"] if existing else "")
        sort_order = int(data["sort_order"]) if "sort_order" in data else (existing["sort_order"] if existing else 0)
        created_at = float(data.get("created_at") or (existing["created_at"] if existing else now))
        updated_at = now

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO projects (
                    id, name, status, status_locked, resume_featured, category, role,
                    summary, start_date, end_date, workspace_paths_json, tech_stack_json,
                    highlights_json, metrics_json, links_json, notes, sort_order,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    status=excluded.status,
                    status_locked=excluded.status_locked,
                    resume_featured=excluded.resume_featured,
                    category=excluded.category,
                    role=excluded.role,
                    summary=excluded.summary,
                    start_date=excluded.start_date,
                    end_date=excluded.end_date,
                    workspace_paths_json=excluded.workspace_paths_json,
                    tech_stack_json=excluded.tech_stack_json,
                    highlights_json=excluded.highlights_json,
                    metrics_json=excluded.metrics_json,
                    links_json=excluded.links_json,
                    notes=excluded.notes,
                    sort_order=excluded.sort_order,
                    updated_at=excluded.updated_at
                """,
                (
                    pid,
                    name,
                    status,
                    status_locked,
                    resume_featured,
                    category or "个人项目",
                    role or "独立开发",
                    summary,
                    start_date,
                    end_date,
                    json.dumps(workspace_paths, ensure_ascii=False),
                    json.dumps(tech_stack, ensure_ascii=False),
                    json.dumps(highlights, ensure_ascii=False),
                    json.dumps(metrics, ensure_ascii=False),
                    json.dumps(links, ensure_ascii=False),
                    notes,
                    sort_order,
                    created_at,
                    updated_at,
                ),
            )
            self._conn.commit()
        return self.get_project(pid)  # type: ignore[return-value]

    def delete_project(self, project_id: str) -> bool:
        with self._lock:
            self._conn.execute("DELETE FROM project_milestones WHERE project_id = ?", (project_id,))
            cur = self._conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def add_milestone(self, project_id: str, title: str, done: bool = False, milestone_id: Optional[str] = None) -> dict[str, Any]:
        clean = (title or "").strip()
        if not clean:
            raise ValueError("里程碑内容不能为空")
        if self.get_project(project_id) is None:
            raise KeyError("项目不存在")
        mid = str(milestone_id or f"ms_{uuid.uuid4().hex[:10]}")
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO project_milestones (id, project_id, title, done, promoted_to_highlight, created_at, completed_at)
                VALUES (?, ?, ?, ?, 0, ?, ?)
                """,
                (mid, project_id, clean, 1 if done else 0, now, now if done else None),
            )
            self._conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM project_milestones WHERE id = ?", (mid,)).fetchone()
        return self._row_to_milestone(row)

    def update_milestone(
        self,
        project_id: str,
        milestone_id: str,
        title: Optional[str] = None,
        done: Optional[bool] = None,
    ) -> Optional[dict[str, Any]]:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM project_milestones WHERE id = ? AND project_id = ?",
                (milestone_id, project_id),
            ).fetchone()
            if not row:
                return None
            new_title = title.strip() if (title is not None and title.strip()) else str(row["title"])
            new_done = (1 if done else 0) if done is not None else int(row["done"])
            completed_at = row["completed_at"]
            if done is True and not completed_at:
                completed_at = now
            elif done is False:
                completed_at = None
            self._conn.execute(
                "UPDATE project_milestones SET title = ?, done = ?, completed_at = ? WHERE id = ? AND project_id = ?",
                (new_title, new_done, completed_at, milestone_id, project_id),
            )
            self._conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM project_milestones WHERE id = ?", (milestone_id,)).fetchone()
        return self._row_to_milestone(updated)

    def delete_milestone(self, project_id: str, milestone_id: str) -> bool:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM project_milestones WHERE id = ? AND project_id = ?",
                (milestone_id, project_id),
            )
            if cur.rowcount:
                self._conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
            self._conn.commit()
            return cur.rowcount > 0

    def promote_milestone_to_highlight(
        self,
        project_id: str,
        milestone_id: str,
        highlight_text: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        proj = self.get_project(project_id)
        if not proj:
            return None
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM project_milestones WHERE id = ? AND project_id = ?",
                (milestone_id, project_id),
            ).fetchone()
            if not row:
                return None
            text = (highlight_text or str(row["title"])).strip()
            highlights = list(proj["highlights"])
            if text and text not in highlights:
                highlights.append(text)
            completed_at = row["completed_at"] or now
            self._conn.execute(
                "UPDATE project_milestones SET done = 1, promoted_to_highlight = 1, completed_at = ? WHERE id = ?",
                (completed_at, milestone_id),
            )
            self._conn.execute(
                "UPDATE projects SET highlights_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(highlights, ensure_ascii=False), now, project_id),
            )
            self._conn.commit()
        return self.get_project(project_id)

    def list_ignored_paths(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT norm_path, raw_path, ignored_at FROM ignored_project_paths ORDER BY ignored_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def ignore_project_path(self, norm_path: str, raw_path: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ignored_project_paths (norm_path, raw_path, ignored_at)
                VALUES (?, ?, ?)
                ON CONFLICT(norm_path) DO UPDATE SET raw_path=excluded.raw_path, ignored_at=excluded.ignored_at
                """,
                (norm_path, raw_path, time.time()),
            )
            self._conn.commit()

    def unignore_project_path(self, norm_path: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM ignored_project_paths WHERE norm_path = ?", (norm_path,))
            self._conn.commit()
            return cur.rowcount > 0

    def get_token_stats_by_session_ids(
        self,
        session_ids: Iterable[str],
        usd_to_cny: float = 7.25,
    ) -> dict[str, Any]:
        ids = [str(s).strip() for s in session_ids if str(s or "").strip()]
        rate = float(usd_to_cny or 7.25)
        if not ids:
            return {"session_count": 0, "total_tokens": 0, "cost_usd": 0.0, "cost_cny": 0.0, "last_ts": None, "first_ts": None, "sessions": []}
        # SQLite parameter limit safety: cap chunk or query in chunks
        agg_tokens = 0
        agg_cost = 0.0
        first_ts: Optional[float] = None
        last_ts: Optional[float] = None
        sessions_list: list[dict[str, Any]] = []
        chunk_size = 400
        with self._lock:
            for i in range(0, len(ids), chunk_size):
                chunk = ids[i : i + chunk_size]
                ph = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"""
                    SELECT session_id,
                           COALESCE(MAX(session_title), session_id) AS session_title,
                           app_group,
                           GROUP_CONCAT(DISTINCT model) AS models,
                           MIN(ts) AS started_at,
                           MAX(ts) AS last_at,
                           COALESCE(SUM(total_tokens), 0) AS total_tokens,
                           COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                           COUNT(*) AS turns
                    FROM token_events
                    WHERE session_id IN ({ph})
                    GROUP BY session_id, app_group
                    """,
                    chunk,
                ).fetchall()
                for r in rows:
                    item = dict(r)
                    tok = int(item.get("total_tokens") or 0)
                    cusd = round(float(item.get("cost_usd") or 0.0), 4)
                    item["cost_usd"] = cusd
                    item["cost_cny"] = round(cusd * rate, 2)
                    agg_tokens += tok
                    agg_cost += cusd
                    st = item.get("started_at")
                    lt = item.get("last_at")
                    if st is not None and (first_ts is None or float(st) < first_ts):
                        first_ts = float(st)
                    if lt is not None and (last_ts is None or float(lt) > last_ts):
                        last_ts = float(lt)
                    sessions_list.append(item)
        sessions_list.sort(key=lambda x: float(x.get("last_at") or 0.0), reverse=True)
        return {
            "session_count": len(sessions_list),
            "total_tokens": agg_tokens,
            "cost_usd": round(agg_cost, 4),
            "cost_cny": round(agg_cost * rate, 2),
            "first_ts": first_ts,
            "last_ts": last_ts,
            "sessions": sessions_list[:30],
        }

    def export_projects_backup(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "exported_at": time.time(),
            "projects": self.list_projects(),
            "ignored_paths": self.list_ignored_paths(),
        }

    def import_projects_backup(self, payload: dict[str, Any]) -> dict[str, int]:
        raw_projects = payload.get("projects")
        if not isinstance(raw_projects, list):
            raise ValueError("备份格式错误：缺少 projects 列表")
        imported_projects = 0
        imported_milestones = 0
        for p in raw_projects:
            if not isinstance(p, dict) or not str(p.get("name") or "").strip():
                continue
            saved = self.upsert_project(p)
            imported_projects += 1
            pid = saved["id"]
            existing_ms_ids = {m["id"] for m in saved.get("milestones") or []}
            for ms in p.get("milestones") or []:
                if not isinstance(ms, dict) or not str(ms.get("title") or "").strip():
                    continue
                mid = str(ms.get("id") or f"ms_{uuid.uuid4().hex[:10]}")
                if mid in existing_ms_ids:
                    self.update_milestone(pid, mid, title=str(ms["title"]), done=bool(ms.get("done")))
                else:
                    self.add_milestone(pid, str(ms["title"]), done=bool(ms.get("done")), milestone_id=mid)
                    if ms.get("promoted_to_highlight"):
                        with self._lock:
                            self._conn.execute(
                                "UPDATE project_milestones SET promoted_to_highlight = 1 WHERE id = ?",
                                (mid,),
                            )
                            self._conn.commit()
                imported_milestones += 1

        imported_ignored = 0
        for ig in payload.get("ignored_paths") or []:
            if isinstance(ig, dict) and ig.get("norm_path"):
                self.ignore_project_path(str(ig["norm_path"]), str(ig.get("raw_path") or ig["norm_path"]))
                imported_ignored += 1

        return {
            "projects": imported_projects,
            "milestones": imported_milestones,
            "ignored_paths": imported_ignored,
        }

    # ------------------------------------------------------------------
    # Retention cleanup
    # ------------------------------------------------------------------
    def prune_old_data(self, retention_days: int = 30) -> dict[str, int]:
        cutoff = time.time() - max(1, retention_days) * 86400
        deleted: dict[str, int] = {}
        with self._lock:
            for tbl in ("network_snapshots", "exit_ip_events", "endpoint_probes", "alert_history", "quota_history"):
                cur = self._conn.execute(f"DELETE FROM {tbl} WHERE ts < ?", (cutoff,))
                deleted[tbl] = cur.rowcount
            self._conn.execute("DELETE FROM codex_quota_notifications WHERE resets_at < ?", (cutoff,))
            self._conn.commit()
        return deleted
