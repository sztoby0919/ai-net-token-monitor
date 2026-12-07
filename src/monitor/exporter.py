"""Excel-friendly UTF-8 BOM CSV export with Beijing Time (UTC+8) and formula-injection escaping."""

from __future__ import annotations

import csv
import datetime
import io
from typing import Any

from .db import MonitorDB, resolve_timezone

APP_LABELS = {
    "chatgpt_codex": "ChatGPT / Codex",
    "antigravity": "反重力 (Antigravity)",
    "tt:opencode": "OpenCode",
    "tt:codebuddy": "CodeBuddy",
    "tt:workbuddy": "WorkBuddy",
    "tt:pi-longcat": "Pi-LongCat",
}

DISCLAIMER_NOTE = "按公开按量单价参考估算（订阅制套餐不代表实付扣费）"
_FORMULA_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")


def app_label(app_group: str) -> str:
    if app_group in APP_LABELS:
        return APP_LABELS[app_group]
    if app_group.startswith("tt:"):
        return app_group[3:]
    return app_group or "unknown"


def sanitize_csv_cell(value: Any) -> Any:
    """Neutralize Excel/WPS CSV formula injection on string cells without altering numeric fields."""
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return value
    s = str(value)
    if not s:
        return ""
    if s[0] in _FORMULA_TRIGGERS or (s.lstrip(" ") and s.lstrip(" ")[0] in ("=", "+", "@")):
        return "'" + s
    return s


def format_tz_time(ts: Any, tz_name: str = "Asia/Shanghai") -> str:
    if not ts:
        return ""
    try:
        dt = datetime.datetime.fromtimestamp(float(ts), tz=resolve_timezone(tz_name))
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _render_csv(headers: list[str], rows: list[list[Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow([sanitize_csv_cell(h) for h in headers])
    for row in rows:
        writer.writerow([sanitize_csv_cell(v) for v in row])
    return "\ufeff" + buf.getvalue()


def build_tokens_csv(
    kind: str,
    db: MonitorDB,
    range_key: str = "7d",
    app_filter: str = "all",
    usd_to_cny: float = 7.25,
    tz_name: str = "Asia/Shanghai",
) -> tuple[str, str]:
    """Build (filename, utf8_bom_csv_str) for kind in {'models', 'daily', 'sessions'}."""
    rate = float(usd_to_cny or 7.25)
    today_tag = datetime.datetime.now(resolve_timezone(tz_name)).strftime("%Y%m%d")

    if kind == "models":
        summary = db.get_token_summary(range_key=range_key, app_filter=app_filter, usd_to_cny=rate, tz_name=tz_name)
        headers = [
            "模型",
            "应用来源",
            "非缓存输入 Token",
            "缓存读取 Token",
            "缓存写入 Token",
            "输出 Token",
            "推理 Token",
            "总计 Token",
            "估算费用 (USD)",
            "参考估算 (CNY)",
            "参考汇率 (USD->CNY)",
            "是否估算单价",
            "记录条数",
            "统计口径 (北京时间 UTC+8)",
        ]
        rows = []
        for m in summary.get("by_model") or []:
            rows.append(
                [
                    m.get("model") or "unknown",
                    app_label(str(m.get("app_group") or "")),
                    int(m.get("input_tokens") or 0),
                    int(m.get("cached_input_tokens") or 0),
                    int(m.get("cache_write_tokens") or 0),
                    int(m.get("output_tokens") or 0),
                    int(m.get("reasoning_tokens") or 0),
                    int(m.get("total_tokens") or 0),
                    f"{float(m.get('cost_usd') or 0.0):.4f}",
                    f"{float(m.get('cost_cny') or 0.0):.2f}",
                    f"{rate:.2f}",
                    "是" if m.get("cost_estimated") else "否",
                    int(m.get("event_count") or 0),
                    DISCLAIMER_NOTE,
                ]
            )
        return f"ai-tokens-models-{range_key}-{today_tag}.csv", _render_csv(headers, rows)

    if kind == "daily":
        daily = db.get_daily_token_series(range_key=range_key, app_filter=app_filter, usd_to_cny=rate, tz_name=tz_name)
        headers = [
            "日期 (北京时间 UTC+8)",
            "应用来源",
            "非缓存输入 Token",
            "缓存读取 Token",
            "输出 Token",
            "推理 Token",
            "总计 Token",
            "估算费用 (USD)",
            "参考估算 (CNY)",
            "参考汇率 (USD->CNY)",
            "记录条数",
            "统计口径",
        ]
        rows = []
        for d in daily:
            rows.append(
                [
                    d.get("day_bucket") or "",
                    app_label(str(d.get("app_group") or "")),
                    int(d.get("input_tokens") or 0),
                    int(d.get("cached_input_tokens") or 0),
                    int(d.get("output_tokens") or 0),
                    int(d.get("reasoning_tokens") or 0),
                    int(d.get("total_tokens") or 0),
                    f"{float(d.get('cost_usd') or 0.0):.4f}",
                    f"{float(d.get('cost_cny') or 0.0):.2f}",
                    f"{rate:.2f}",
                    int(d.get("event_count") or 0),
                    DISCLAIMER_NOTE,
                ]
            )
        return f"ai-tokens-daily-{range_key}-{today_tag}.csv", _render_csv(headers, rows)

    if kind == "sessions":
        sessions = db.get_token_sessions(
            limit=500,
            app_filter=app_filter,
            usd_to_cny=rate,
            tz_name=tz_name,
            range_key=range_key,
        )
        headers = [
            "会话 ID",
            "会话标题",
            "应用来源",
            "使用模型",
            "轮次",
            "非缓存输入 Token",
            "缓存读取 Token",
            "输出 Token",
            "总计 Token",
            "估算费用 (USD)",
            "参考估算 (CNY)",
            "开始时间 (北京时间 UTC+8)",
            "最后活跃 (北京时间 UTC+8)",
            "统计口径",
        ]
        rows = []
        for s in sessions:
            rows.append(
                [
                    s.get("session_id") or "",
                    s.get("session_title") or s.get("session_id") or "",
                    app_label(str(s.get("app_group") or "")),
                    s.get("models") or "",
                    int(s.get("turns") or 0),
                    int(s.get("input_tokens") or 0),
                    int(s.get("cached_input_tokens") or 0),
                    int(s.get("output_tokens") or 0),
                    int(s.get("total_tokens") or 0),
                    f"{float(s.get('cost_usd') or 0.0):.4f}",
                    f"{float(s.get('cost_cny') or 0.0):.2f}",
                    format_tz_time(s.get("started_at"), tz_name),
                    format_tz_time(s.get("last_at"), tz_name),
                    DISCLAIMER_NOTE,
                ]
            )
        return f"ai-tokens-sessions-{range_key}-{today_tag}.csv", _render_csv(headers, rows)

    raise ValueError(f"Unsupported CSV export kind: {kind}")
