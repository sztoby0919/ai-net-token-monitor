"""Central background scheduler and live state coordinator for AI Net & Token Monitor."""

from __future__ import annotations

import asyncio
import copy
import time
from typing import Any, Callable, Optional

from .actions import is_startup_enabled
from .alerts import AlertEngine, NotifyCallback
from .codex_quota import describe_codex_quota
from .collectors.antigravity_quota import (
    POLL_SECONDS as ANTIGRAVITY_QUOTA_POLL_SECONDS,
    RETRY_SECONDS as ANTIGRAVITY_QUOTA_RETRY_SECONDS,
    describe_antigravity_quota,
    read_antigravity_quota,
    read_desktop_last_login_ts,
)
from .collectors.codex_live_quota import (
    POLL_SECONDS as CODEX_LIVE_QUOTA_POLL_SECONDS,
    RETRY_SECONDS as CODEX_LIVE_QUOTA_RETRY_SECONDS,
    read_codex_live_quota,
)
from .collectors.mihomo import MihomoCollector
from .collectors.pricing import PricingEngine
from .collectors.probes import NetworkProber
from .collectors.processes import ProcessCollector
from .collectors.proxy_audit import ProxyAuditor
from .collectors.projects_discovery import ProjectTrackerService
from .collectors.tokens_antigravity import AntigravityTokenCollector
from .collectors.tokens_codex import CodexTokenCollector
from .collectors.tokens_tokentracker import TokenTrackerCollector
from .config import ConfigManager, expand_path
from .db import MonitorDB
from .diagnostics import evaluate_diagnostics
from .quota_rate import compute_all_quota_rates

StatusCallback = Callable[[dict[str, Any]], None]


class MonitorEngine:
    """Runs background polling loops, updates SQLite, evaluates alerts, and broadcasts WebSocket updates."""

    def __init__(
        self,
        config_manager: ConfigManager,
        db: MonitorDB,
        notify_cb: Optional[NotifyCallback] = None,
        status_cb: Optional[StatusCallback] = None,
    ) -> None:
        self.config_manager = config_manager
        self.db = db
        self.process_collector = ProcessCollector()
        self.proxy_auditor = ProxyAuditor()
        self.mihomo_collector = MihomoCollector()
        self.prober = NetworkProber()
        self.pricing = PricingEngine()
        self.codex_tokens = CodexTokenCollector(self.pricing)
        self.agy_tokens = AntigravityTokenCollector(self.pricing)
        self.tt_tokens = TokenTrackerCollector(self.pricing)
        self.project_tracker = ProjectTrackerService()
        self.alert_engine = AlertEngine(db, notify_cb=notify_cb)
        self.status_cb = status_cb

        self._running = False
        self._tasks: list[asyncio.Task[Any]] = []
        self._ws_queues: set[asyncio.Queue[dict[str, Any]]] = set()
        self._probe_lock = asyncio.Lock()
        self._token_lock = asyncio.Lock()
        self._agy_quota_lock = asyncio.Lock()
        self._codex_quota_lock = asyncio.Lock()
        self._codex_live_quota_status = "checking"
        self._last_desktop_login_ts: float | None = None
        self._last_agy_account_switched: bool = False

        # Live in-memory state
        self._proc_snapshot: dict[str, Any] = {"ts": 0, "apps": [], "proxy_daemons": []}
        self._proxy_audit: dict[str, Any] = {"ts": 0, "wininet": {}, "env_vars": {}, "tun_adapters": [], "msix_proxies": {}, "active_proxy_ports": [], "primary_proxy_port": None, "conflicts": []}
        self._mihomo_data: dict[str, Any] = {"connected": False, "status": "initializing", "hint": "", "connections": [], "active_groups": []}
        init_cfg = self.config_manager.get()
        self._probe_snapshot: Optional[dict[str, Any]] = None
        self._today_tokens: dict[str, Any] = self.db.get_today_totals(
            usd_to_cny=init_cfg.display.usd_to_cny_rate,
            tz_name=init_cfg.display.timezone,
        )
        self._codex_limits: dict[str, Any] = {}
        self._codex_quota_observation = db.get_codex_quota()
        self._antigravity_quota_observation = db.get_antigravity_quota()
        self._antigravity_quota_status = "checking"
        self._alert_state: dict[str, Any] = {"status": "healthy", "active_count": 0, "active_alerts": []}
        self._diagnostics: dict[str, Any] = {
            "severity": "healthy",
            "network_mode": init_cfg.network_mode,
            "offline_history_mode": False,
            "clock_skew_sec": None,
            "headline": "正在初始化监控与探活…",
            "confirmed_issues": [],
            "suspected_clues": [],
        }
        self._last_prune_ts: float = 0.0

    def set_callbacks(
        self,
        notify_cb: Optional[NotifyCallback] = None,
        status_cb: Optional[StatusCallback] = None,
    ) -> None:
        if notify_cb is not None:
            self.alert_engine.set_notify_callback(notify_cb)
        if status_cb is not None:
            self.status_cb = status_cb

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        # Fast non-blocking startup: do NOT block uvicorn port binding on PowerShell/network I/O
        self._tasks = [
            asyncio.create_task(self._process_loop(), name="process_loop"),
            asyncio.create_task(self._probe_loop(), name="probe_loop"),
            asyncio.create_task(self._token_loop(), name="token_loop"),
            asyncio.create_task(self._antigravity_quota_loop(), name="antigravity_quota_loop"),
            asyncio.create_task(self._codex_live_quota_loop(), name="codex_live_quota_loop"),
        ]

    async def stop(self) -> None:
        self._running = False
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def subscribe_ws(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=4)
        self._ws_queues.add(q)
        return q

    def unsubscribe_ws(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._ws_queues.discard(q)

    def _broadcast_snapshot(self) -> None:
        snap = self.get_snapshot()
        for q in list(self._ws_queues):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(snap)
            except asyncio.QueueFull:
                pass
        if self.status_cb:
            try:
                self.status_cb(snap)
            except Exception:
                pass

    async def _collect_processes_and_mihomo(self, force_msix: bool = False) -> None:
        cfg = self.config_manager.get()
        proc_snap = await asyncio.to_thread(self.process_collector.collect, cfg)
        mihomo = await self.mihomo_collector.collect(cfg, proc_snap.get("proxy_daemons", []))
        self.mihomo_collector.enrich_app_connections(proc_snap.get("apps", []), mihomo)

        # Avoid blocking the 2s loop with MSIX PowerShell call unless forced or due
        audit = await asyncio.to_thread(
            self.proxy_auditor.audit,
            cfg,
            proc_snap,
            self._probe_snapshot,
            force_msix,
        )
        self._proc_snapshot = proc_snap
        self._mihomo_data = mihomo
        self._proxy_audit = audit
        self._alert_state = self.alert_engine.evaluate(
            config=cfg,
            proxy_audit=self._proxy_audit,
            probe_snapshot=self._probe_snapshot,
            today_tokens=self._today_tokens,
        )
        self._diagnostics = evaluate_diagnostics(
            config=cfg,
            proxy_audit=self._proxy_audit,
            probe_snapshot=self._probe_snapshot,
            mihomo_data=self._mihomo_data,
            apps=self._proc_snapshot.get("apps", []),
        )

    async def _process_loop(self) -> None:
        while self._running:
            cfg = self.config_manager.get()
            try:
                await self._collect_processes_and_mihomo(force_msix=False)
                # Detect live Antigravity Desktop login/account switch and trigger immediate CLI re-check
                if (self._antigravity_quota_observation or {}).get("account_email"):
                    desktop_ts = read_desktop_last_login_ts()
                    if desktop_ts is not None:
                        if self._last_desktop_login_ts is not None and desktop_ts > self._last_desktop_login_ts + 1.0:
                            self._last_desktop_login_ts = desktop_ts
                            asyncio.create_task(self.refresh_antigravity_quota(background=True))
                        elif self._last_desktop_login_ts is None:
                            self._last_desktop_login_ts = desktop_ts
                self._broadcast_snapshot()
            except Exception:
                pass
            await asyncio.sleep(max(1, cfg.intervals.process_poll_sec))

    async def trigger_probe_now(self, force_msix: bool = True) -> dict[str, Any]:
        async with self._probe_lock:
            cfg = self.config_manager.get()
            # Ensure we know active proxy ports first
            if not self._proc_snapshot.get("ts"):
                await self._collect_processes_and_mihomo(force_msix=False)
            active_ports = list(self._proxy_audit.get("active_proxy_ports") or [])
            wininet_port = (self._proxy_audit.get("wininet") or {}).get("port")
            if wininet_port and int(wininet_port) not in active_ports:
                active_ports.append(int(wininet_port))

            probe_res = await self.prober.run_probes(
                cfg,
                active_ports,
                discovered_relays=self._proxy_audit.get("discovered_relays"),
            )
            self._probe_snapshot = probe_res

            # Detect & persist exit IP changes
            ip_changes: list[dict[str, Any]] = []
            for ch_id, ch in probe_res.get("channels", {}).items():
                eip = ch.get("exit_ip") or {}
                if not eip.get("ok") or not eip.get("ip"):
                    continue
                last = self.db.get_last_exit_ip(ch_id)
                if last is None or last["new_ip"] != eip["ip"] or last["new_country"] != eip["country"]:
                    self.db.record_exit_ip_event(
                        channel=ch_id,
                        old_ip=last["new_ip"] if last else None,
                        new_ip=eip["ip"],
                        old_country=last["new_country"] if last else None,
                        new_country=eip["country"],
                        city=eip.get("city"),
                        isp=eip.get("isp"),
                        is_risky=bool(eip.get("is_risky")),
                        ts=probe_res["ts"],
                    )
                    if last is not None:
                        ip_changes.append(
                            {
                                "channel": ch["label"],
                                "old_ip": last["new_ip"],
                                "new_ip": eip["ip"],
                                "old_country": last["new_country"],
                                "new_country": eip["country"],
                                "city": eip.get("city"),
                                "is_risky": bool(eip.get("is_risky")),
                            }
                        )

            self.db.record_endpoint_probes(probe_res.get("endpoint_rows", []), ts=probe_res["ts"])

            # Re-audit proxies with fresh probe data & MSIX check
            self._proxy_audit = await asyncio.to_thread(
                self.proxy_auditor.audit,
                cfg,
                self._proc_snapshot,
                self._probe_snapshot,
                force_msix,
                True,
            )

            self._alert_state = self.alert_engine.evaluate(
                config=cfg,
                proxy_audit=self._proxy_audit,
                probe_snapshot=self._probe_snapshot,
                today_tokens=self._today_tokens,
                ip_change_events=ip_changes,
            )
            self._diagnostics = evaluate_diagnostics(
                config=cfg,
                proxy_audit=self._proxy_audit,
                probe_snapshot=self._probe_snapshot,
                mihomo_data=self._mihomo_data,
                apps=self._proc_snapshot.get("apps", []),
            )

            # Record compact network snapshot
            prim_ip = probe_res.get("primary_exit_ip") or {}
            msix_codex = (self._proxy_audit.get("msix_proxies") or {}).get("chatgpt_codex") or {}
            self.db.record_network_snapshot(
                sys_proxy_enabled=bool((self._proxy_audit.get("wininet") or {}).get("enabled")),
                sys_proxy_server=(self._proxy_audit.get("wininet") or {}).get("server"),
                msix_proxy_server=msix_codex.get("server"),
                primary_exit_ip=prim_ip.get("ip"),
                primary_country=prim_ip.get("country"),
                conflict_count=len(self._proxy_audit.get("conflicts", [])),
                payload={
                    "primary_channel": probe_res.get("primary_channel"),
                    "active_proxy_ports": self._proxy_audit.get("active_proxy_ports"),
                    "status": self._alert_state.get("status"),
                },
                ts=probe_res["ts"],
            )

            # Prune old data once per hour
            if (time.time() - self._last_prune_ts) > 3600:
                await asyncio.to_thread(self.db.prune_old_data, cfg.retention_days)
                self._last_prune_ts = time.time()

            self._broadcast_snapshot()
            return probe_res

    async def _probe_loop(self) -> None:
        # Initial probe immediately on startup
        while self._running:
            cfg = self.config_manager.get()
            try:
                await self.trigger_probe_now(force_msix=False)
            except Exception:
                pass
            await asyncio.sleep(max(15, cfg.intervals.probe_interval_sec))

    async def trigger_token_refresh(self, full_rescan: bool = False) -> dict[str, Any]:
        async with self._token_lock:
            cfg = self.config_manager.get()
            if full_rescan:
                self.db.clear_cursors_by_prefix()

            def _sync_all() -> dict[str, Any]:
                # Order matters: codex direct first so TokenTracker knows overlap boundary
                r_codex = self.codex_tokens.sync(cfg, self.db)
                r_agy = self.agy_tokens.sync(cfg, self.db)
                r_tt = self.tt_tokens.sync(cfg, self.db)
                today = self.db.get_today_totals(
                    usd_to_cny=cfg.display.usd_to_cny_rate,
                    tz_name=cfg.display.timezone,
                )
                return {"codex": r_codex, "antigravity": r_agy, "tokentracker": r_tt, "today": today}

            res = await asyncio.to_thread(_sync_all)
            self._today_tokens = res["today"]
            self._codex_limits = res["codex"].get("rate_limits") or res["codex"].get("limits_cache") or {}
            self._codex_quota_observation = res["codex"]["codex_quota"]
            quota = self._describe_codex_quota(time.time())
            self.alert_engine.notify_codex_quota(self.config_manager.get(), quota)
            self._alert_state = self.alert_engine.evaluate(
                config=cfg,
                proxy_audit=self._proxy_audit,
                probe_snapshot=self._probe_snapshot,
                today_tokens=self._today_tokens,
            )
            self._broadcast_snapshot()
            return res

    async def _token_loop(self) -> None:
        while self._running:
            cfg = self.config_manager.get()
            try:
                await self.trigger_token_refresh(full_rescan=False)
            except Exception:
                pass
            await asyncio.sleep(max(5, cfg.intervals.token_poll_sec))

    def _resolve_desktop_login_ts(self) -> float | None:
        if not (self._antigravity_quota_observation or {}).get("account_email"):
            return None
        ts = read_desktop_last_login_ts()
        if ts is not None:
            self._last_desktop_login_ts = ts
        return self._last_desktop_login_ts

    async def refresh_antigravity_quota(self, *, background: bool = False) -> dict[str, Any]:
        async with self._agy_quota_lock:
            status, observation = await asyncio.to_thread(read_antigravity_quota)
            # If already healthy during background polling, silently retry once before flashing "unavailable"
            if (
                background
                and status == "unavailable"
                and self._antigravity_quota_status == "current"
                and self._antigravity_quota_observation is not None
            ):
                await asyncio.sleep(min(3.0, ANTIGRAVITY_QUOTA_RETRY_SECONDS))
                status, observation = await asyncio.to_thread(read_antigravity_quota)
            switched = False
            if observation is not None:
                switched = bool(self.db.save_antigravity_quota(observation))
                self._antigravity_quota_observation = self.db.get_antigravity_quota()
            self._last_agy_account_switched = switched
            self._antigravity_quota_status = status
            self._broadcast_snapshot()
            offline = bool((self._probe_snapshot or {}).get("offline_history_mode"))
            return describe_antigravity_quota(
                self._antigravity_quota_status,
                self._antigravity_quota_observation,
                now=time.time(),
                offline=offline,
                desktop_login_ts=self._resolve_desktop_login_ts(),
            )

    async def _antigravity_quota_loop(self) -> None:
        while self._running:
            try:
                await self.refresh_antigravity_quota(background=True)
            except Exception:
                self._antigravity_quota_status = "unavailable"
            delay = (
                min(ANTIGRAVITY_QUOTA_POLL_SECONDS, ANTIGRAVITY_QUOTA_RETRY_SECONDS)
                if self._antigravity_quota_status == "unavailable"
                else ANTIGRAVITY_QUOTA_POLL_SECONDS
            )
            await asyncio.sleep(delay)

    async def refresh_codex_live_quota(self, *, background: bool = False) -> dict[str, Any]:
        async with self._codex_quota_lock:
            cfg = self.config_manager.get()
            codex_home = expand_path(cfg.tokens.codex_home)
            status, observation = await asyncio.to_thread(read_codex_live_quota, codex_home)
            if (
                background
                and status == "unavailable"
                and self._codex_live_quota_status == "current"
                and self._codex_quota_observation is not None
            ):
                await asyncio.sleep(min(3.0, CODEX_LIVE_QUOTA_RETRY_SECONDS))
                status, observation = await asyncio.to_thread(read_codex_live_quota, codex_home)
            self._codex_live_quota_status = status
            if observation is not None:
                self.db.save_codex_quota(observation)
                self._codex_quota_observation = self.db.get_codex_quota()
                quota = self._describe_codex_quota(time.time())
                self.alert_engine.notify_codex_quota(self.config_manager.get(), quota)
                self._broadcast_snapshot()
            return {
                "status": status,
                "codex_quota": self._describe_codex_quota(time.time()),
            }

    async def _codex_live_quota_loop(self) -> None:
        while self._running:
            try:
                await self.refresh_codex_live_quota(background=True)
            except Exception:
                self._codex_live_quota_status = "unavailable"
            delay = (
                min(CODEX_LIVE_QUOTA_POLL_SECONDS, CODEX_LIVE_QUOTA_RETRY_SECONDS)
                if self._codex_live_quota_status == "unavailable"
                else CODEX_LIVE_QUOTA_POLL_SECONDS
            )
            await asyncio.sleep(delay)

    def _describe_codex_quota(self, now: float) -> dict[str, Any] | None:
        probe = self._probe_snapshot
        offline = probe is None or bool(probe.get("offline_history_mode"))
        return describe_codex_quota(self._codex_quota_observation, now=now, offline=offline)

    def get_snapshot(self) -> dict[str, Any]:
        cfg = self.config_manager.get()
        mihomo_clean = {k: v for k, v in self._mihomo_data.items() if k != "connections_by_port"}
        now = time.time()
        offline = bool((self._probe_snapshot or {}).get("offline_history_mode"))
        return {
            "ts": now,
            "status": self._alert_state.get("status", "healthy"),
            "network_mode": cfg.network_mode,
            "offline_history_mode": offline,
            "codex_quota": self._describe_codex_quota(now),
            "antigravity_quota": describe_antigravity_quota(
                self._antigravity_quota_status,
                self._antigravity_quota_observation,
                now=now,
                offline=offline,
                desktop_login_ts=self._resolve_desktop_login_ts(),
            ),
            "quota_rates": compute_all_quota_rates(
                self.db,
                now=now,
                codex_observation=self._codex_quota_observation,
                antigravity_observation=self._antigravity_quota_observation,
            ),
            "display": cfg.display.model_dump(),
            "diagnostics": copy.deepcopy(self._diagnostics),
            "alerts": copy.deepcopy(self._alert_state),
            "apps": copy.deepcopy(self._proc_snapshot.get("apps", [])),
            "proxy_daemons": copy.deepcopy(self._proc_snapshot.get("proxy_daemons", [])),
            "proxy_audit": copy.deepcopy(self._proxy_audit),
            "mihomo": copy.deepcopy(mihomo_clean),
            "probes": copy.deepcopy(self._probe_snapshot),
            "today_tokens": copy.deepcopy(self._today_tokens),
            "codex_limits": copy.deepcopy(self._codex_limits),
            "projects_brief": self.project_tracker.get_active_brief(self.db),
            "startup_enabled": is_startup_enabled(),
        }
