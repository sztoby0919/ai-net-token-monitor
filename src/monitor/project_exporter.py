"""Resume-oriented Markdown formatter and JSON backup helpers for Project Tracker."""

from __future__ import annotations

import datetime
from typing import Any

from .db import BEIJING_TZ


def _format_period(start_date: str, end_date: str, status: str) -> str:
    s = (start_date or "").strip().replace("-", ".")
    e = (end_date or "").strip().replace("-", ".")
    if s and e:
        return f"{s} - {e}"
    if s:
        return f"{s} - 至今" if status == "active" else s
    if e:
        return e
    return "进行中" if status == "active" else ""


def format_single_project_markdown(project: dict[str, Any]) -> str:
    """Format one project as a clean Chinese technical resume block (strips local paths/notes/tokens)."""
    name = str(project.get("name") or "未命名项目").strip()
    role = str(project.get("role") or "").strip()
    category = str(project.get("category") or "").strip()
    status = str(project.get("status") or "active")
    period = _format_period(str(project.get("start_date") or ""), str(project.get("end_date") or ""), status)

    header_parts = [name]
    meta_bits = [x for x in (role, category) if x]
    if meta_bits:
        header_parts[0] = f"{name}（{' · '.join(meta_bits)}）"
    if period:
        header_parts.append(period)
    lines: list[str] = [f"### {' | '.join(header_parts)}"]

    summary = str(project.get("summary") or "").strip()
    if summary:
        lines.append(f"- **项目简介**：{summary}")

    tech = [str(t).strip() for t in (project.get("tech_stack") or []) if str(t).strip()]
    if tech:
        lines.append(f"- **技术栈**：{'、'.join(tech)}")

    metrics = [
        m for m in (project.get("metrics") or [])
        if isinstance(m, dict) and (str(m.get("label") or "").strip() or str(m.get("value") or "").strip())
    ]
    if metrics:
        m_str = "；".join(
            f"{str(m.get('label') or '').strip()} {str(m.get('value') or '').strip()}".strip()
            for m in metrics
        )
        lines.append(f"- **量化成果**：{m_str}")

    highlights = [str(h).strip() for h in (project.get("highlights") or []) if str(h).strip()]
    if highlights:
        lines.append("- **核心职责与亮点**：")
        for h in highlights:
            lines.append(f"  - {h}")

    links = [
        lk for lk in (project.get("links") or [])
        if isinstance(lk, dict) and str(lk.get("url") or "").strip()
    ]
    if links:
        l_str = " | ".join(
            f"[{str(lk.get('label') or '项目链接').strip()}]({str(lk.get('url') or '').strip()})"
            for lk in links
        )
        lines.append(f"- **相关链接**：{l_str}")

    return "\n".join(lines)


def filter_projects_by_scope(projects: list[dict[str, Any]], scope: str = "featured") -> list[dict[str, Any]]:
    sc = (scope or "featured").strip().lower()
    if sc == "featured":
        items = [p for p in projects if p.get("resume_featured")]
    elif sc == "active":
        items = [p for p in projects if p.get("status") == "active"]
    elif sc == "completed":
        items = [p for p in projects if p.get("status") in ("completed", "paused")]
    else:
        items = list(projects)

    def _sort_key(p: dict[str, Any]) -> tuple[int, str, float]:
        featured = 0 if p.get("resume_featured") else 1
        date_key = str(p.get("end_date") or ("9999-99" if p.get("status") == "active" else p.get("start_date") or ""))
        return (featured, date_key, float(p.get("updated_at") or 0.0))

    # Featured first, then newest period/update descending
    items.sort(key=lambda p: (0 if p.get("resume_featured") else 1, -int((str(p.get("start_date") or "0000-00").replace("-", "")[:6] or "0") if str(p.get("start_date") or "").replace("-", "")[:6].isdigit() else 0), -float(p.get("updated_at") or 0.0)))
    return items


def build_resume_markdown(projects: list[dict[str, Any]], scope: str = "featured") -> tuple[str, str]:
    """Return (filename, markdown_text) suitable for pasting into a resume (no local paths or token costs)."""
    selected = filter_projects_by_scope(projects, scope=scope)
    today = datetime.datetime.now(BEIJING_TZ).strftime("%Y%m%d")
    scope_titles = {
        "featured": "简历精选项目经历",
        "active": "正在执行的项目经历",
        "completed": "过往项目经历",
        "all": "全部项目经历汇总",
    }
    title = scope_titles.get(scope, "项目经历汇总")
    lines = [
        f"# {title}",
        "",
        f"> 生成时间：{datetime.datetime.now(BEIJING_TZ).strftime('%Y-%m-%d %H:%M (UTC+8)')} · 共 {len(selected)} 个项目（已自动剥离本机路径、内部备忘与 Token 统计）",
        "",
    ]
    if not selected:
        lines.append("当前筛选范围内暂无项目记录。")
    else:
        for p in selected:
            lines.append(format_single_project_markdown(p))
            lines.append("")
    return f"resume-projects-{scope}-{today}.md", "\n".join(lines).rstrip() + "\n"
