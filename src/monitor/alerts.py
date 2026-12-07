"""Alert evaluator with deduplication, resolution tracking, and notification cooldowns."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Callable, Optional

from .config import MonitorConfig
from .db import BEIJING_TZ, MonitorDB

NotifyCallback = Callable[[str, str, str], bool | None]  # (severity, title, message)


class AlertEngine:
    """Evaluates proxy conflicts, risky exit IPs, endpoint failures, and daily token thresholds."""

    def __init__(self, db: MonitorDB, notify_cb: Optional[NotifyCallback] = None) -> None:
        self.db = db
        self.notify_cb = notify_cb
        self._active_keys: set[str] = set()
        self._last_notified: dict[str, float] = {}
        self.current_alerts: list[dict[str, Any]] = []
        self.overall_status: str = "healthy"  # healthy | warning | critical

    def set_notify_callback(self, cb: Optional[NotifyCallback]) -> None:
        self.notify_cb = cb

    def evaluate(
        self,
        config: MonitorConfig,
        proxy_audit: dict[str, Any],
        probe_snapshot: Optional[dict[str, Any]],
        today_tokens: dict[str, Any],
        ip_change_events: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        now = time.time()
        alerts: list[dict[str, Any]] = []

        # 1. Proxy & MSIX conflicts (strictly read-only alerts in V1.0)
        for c in proxy_audit.get("conflicts", []):
            alerts.append(
                {
                    "dedup_key": c["id"],
                    "severity": c.get("severity", "warning"),
                    "category": "proxy",
                    "title": c["title"],
                    "detail": c["detail"],
                    "suggested_port": c.get("suggested_port"),
                    "current_port": c.get("current_port"),
                }
            )

        # 2. Clock skew, Exit IP risk & endpoint reachability on primary channel
        if probe_snapshot:
            skew = probe_snapshot.get("clock_skew_sec")
            if skew is not None and abs(float(skew)) >= 120.0:
                mins = round(abs(float(skew)) / 60.0, 1)
                alerts.append(
                    {
                        "dedup_key": "CLOCK_SKEW",
                        "severity": "critical",
                        "category": "system",
                        "title": f"系统时间偏差约 {mins} 分钟",
                        "detail": "本机时间与远端标准时间偏差超过 2 分钟，可能导致 HTTPS 证书校验与 OAuth 登录失败，请在 Windows 设置中立即同步时间。",
                    }
                )

            primary_ch_id = probe_snapshot.get("primary_channel")
            channels = probe_snapshot.get("channels", {})
            primary_ch = channels.get(primary_ch_id) if primary_ch_id else None

            if primary_ch:
                eip = primary_ch.get("exit_ip") or {}
                if config.network_mode == "overseas_proxy" and eip.get("ok") and eip.get("is_risky"):
                    alerts.append(
                        {
                            "dedup_key": f"RISKY_EXIT_IP:{primary_ch_id}:{eip.get('country')}",
                            "severity": "critical",
                            "category": "exit_ip",
                            "title": f"出口 IP 位于受限地区 ({eip.get('country')})",
                            "detail": f"当前通道 {primary_ch['label']} 的公网出口为 {eip.get('ip')} ({eip.get('country')} / {eip.get('city')} / {eip.get('isp')})，命中风控受限地区清单，可能导致 ChatGPT/反重力 账号异常。",
                        }
                    )

                failed_eps = [e for e in primary_ch.get("endpoints", []) if not e.get("ok")]
                if failed_eps:
                    names = ", ".join(e["target_name"] for e in failed_eps)
                    first_err = failed_eps[0].get("error") or "请求失败"
                    alerts.append(
                        {
                            "dedup_key": f"ENDPOINT_DOWN:{primary_ch_id}",
                            "severity": "critical"
                            if (
                                config.network_mode == "domestic_relay"
                                or any(e["target_id"] in ("openai_auth", "google_gemini") for e in failed_eps)
                            )
                            else "warning",
                            "category": "connectivity",
                            "title": f"关键 AI 端点不可达 ({len(failed_eps)} 项)",
                            "detail": f"通道 {primary_ch['label']} 无法访问：{names}（原因：{first_err}）。",
                        }
                    )
            elif channels:
                alerts.append(
                    {
                        "dedup_key": "ALL_CHANNELS_OFFLINE",
                        "severity": "critical",
                        "category": "connectivity",
                        "title": "所有通道均离线（离线历史模式）",
                        "detail": "直连与本地代理端口均探测失败，仍可离线浏览本地历史数据与 Token 报表。",
                    }
                )

        # 3. Daily Token & Cost thresholds
        total_tok = int(today_tokens.get("total_tokens") or 0)
        cost_usd = float(today_tokens.get("cost_usd") or 0.0)
        if config.alerts.daily_token_threshold > 0 and total_tok >= config.alerts.daily_token_threshold:
            alerts.append(
                {
                    "dedup_key": "DAILY_TOKEN_THRESHOLD",
                    "severity": "warning",
                    "category": "tokens",
                    "title": f"今日 Token 消耗已超阈值 ({total_tok:,})",
                    "detail": f"今日累计消耗 {total_tok:,} tokens，超过设定告警阈值 {config.alerts.daily_token_threshold:,}。",
                }
            )
        if config.alerts.daily_cost_threshold_usd > 0 and cost_usd >= config.alerts.daily_cost_threshold_usd:
            alerts.append(
                {
                    "dedup_key": "DAILY_COST_THRESHOLD",
                    "severity": "warning",
                    "category": "tokens",
                    "title": f"今日估算费用已超阈值 (${cost_usd:.2f})",
                    "detail": f"今日累计估算费用 ${cost_usd:.2f}，超过设定告警阈值 ${config.alerts.daily_cost_threshold_usd:.2f}。",
                }
            )

        # 4. Transient Exit IP change event notification
        if ip_change_events and config.alerts.alert_on_exit_ip_change:
            for ev in ip_change_events:
                sev = "critical" if ev.get("is_risky") else "info"
                title = f"出口 IP 发生变更 ({ev.get('old_country') or '?'} -> {ev.get('new_country') or '?'})"
                detail = f"通道 {ev['channel']} 出口 IP 从 {ev.get('old_ip')} 切换为 {ev.get('new_ip')} ({ev.get('new_country')} {ev.get('city') or ''})。"
                self.db.record_alert(
                    dedup_key=f"EXIT_IP_CHANGED:{ev['channel']}",
                    severity=sev,
                    category="exit_ip",
                    title=title,
                    detail=detail,
                    ts=now,
                    resolved_at=now,
                )
                self._maybe_notify(config, f"EXIT_IP_CHANGED:{ev['channel']}", sev, title, detail, now)

        # Sync active alerts against DB & trigger notifications with cooldown
        new_keys = {a["dedup_key"] for a in alerts}
        for cleared in self._active_keys - new_keys:
            self.db.resolve_alerts(cleared, ts=now)

        for a in alerts:
            key = a["dedup_key"]
            if key not in self._active_keys:
                self.db.record_alert(
                    dedup_key=key,
                    severity=a["severity"],
                    category=a["category"],
                    title=a["title"],
                    detail=a["detail"],
                    ts=now,
                )
            self._maybe_notify(config, key, a["severity"], a["title"], a["detail"], now)

        self._active_keys = new_keys
        self.current_alerts = alerts

        if any(a["severity"] == "critical" for a in alerts):
            self.overall_status = "critical"
        elif any(a["severity"] == "warning" for a in alerts):
            self.overall_status = "warning"
        else:
            self.overall_status = "healthy"

        return {
            "status": self.overall_status,
            "active_count": len(alerts),
            "active_alerts": alerts,
        }

    def notify_codex_quota(self, config: MonitorConfig, quota: dict[str, Any] | None) -> None:
        notify = self.notify_cb
        if (quota is None or notify is None or not config.alerts.enable_tray_notifications
                or not config.alerts.enable_codex_quota_tray_notifications):
            return
        for window in quota["windows"]:
            if not window["is_low"]:
                continue
            key = window["key"]
            reset = int(window["resets_at"])
            if not self.db.claim_codex_quota_notification(key, reset):
                continue
            label = "主窗口" if key == "primary" else "次窗口"
            resets = datetime.fromtimestamp(reset, BEIJING_TZ).strftime("%m-%d %H:%M")
            remaining = f'{window["remaining_pct"]:.4f}'.rstrip("0").rstrip(".")
            amount = "不到 15%" if float(remaining) >= 15 else f"{remaining}%"
            try:
                delivered = notify("warning", "Codex 额度偏低", f"{label}剩余 {amount}，北京时间 {resets} 重置。")
            except Exception:
                delivered = False
            if delivered is False:
                self.db.release_codex_quota_notification(key, reset)

    def _maybe_notify(
        self,
        config: MonitorConfig,
        key: str,
        severity: str,
        title: str,
        detail: str,
        now: float,
    ) -> None:
        if not config.alerts.enable_tray_notifications or not self.notify_cb:
            return
        last = self._last_notified.get(key, 0.0)
        if (now - last) < config.alerts.cooldown_sec:
            return
        self._last_notified[key] = now
        try:
            self.notify_cb(severity, title, detail)
        except Exception:
            pass
