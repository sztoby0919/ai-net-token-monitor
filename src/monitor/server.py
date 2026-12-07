"""FastAPI HTTP & WebSocket server bound strictly to localhost (V1.0 read-only diagnostics)."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__
from .actions import is_startup_enabled, set_startup_enabled
from .collectors.projects_discovery import clean_display_path, normalize_workspace_path
from .config import ConfigManager, MonitorConfig, PROJECT_ROOT
from .db import MonitorDB
from .diagnostics import build_redacted_diagnostic_report, evaluate_diagnostics
from .engine import MonitorEngine
from .exporter import build_tokens_csv
from .project_exporter import build_resume_markdown

FRONTEND_DIR = PROJECT_ROOT / "frontend"


class ToggleStartupRequest(BaseModel):
    enabled: bool
    confirm: bool = False


class RefreshTokensRequest(BaseModel):
    full_rescan: bool = False


class IgnorePathRequest(BaseModel):
    path: str


class MilestoneCreateRequest(BaseModel):
    title: str
    done: bool = False


class MilestoneUpdateRequest(BaseModel):
    title: Optional[str] = None
    done: Optional[bool] = None


class MilestonePromoteRequest(BaseModel):
    highlight_text: Optional[str] = None


def create_app(
    config_manager: Optional[ConfigManager] = None,
    db: Optional[MonitorDB] = None,
    engine: Optional[MonitorEngine] = None,
    start_background: bool = True,
    log_path: Optional[Path] = None,
) -> FastAPI:
    cfg_mgr = config_manager or ConfigManager()
    monitor_db = db or MonitorDB(cfg_mgr.data_dir / "monitor.db")
    monitor_engine = engine or MonitorEngine(cfg_mgr, monitor_db)
    resolved_log_path = log_path or (cfg_mgr.data_dir / "monitor.log")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_background:
            await monitor_engine.start()
        try:
            yield
        finally:
            if start_background:
                await monitor_engine.stop()

    app = FastAPI(title="AI Net & Token Monitor", version=__version__, lifespan=lifespan)
    app.state.config_manager = cfg_mgr
    app.state.db = monitor_db
    app.state.engine = monitor_engine
    app.state.log_path = resolved_log_path

    @app.middleware("http")
    async def no_cache_api(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/") or request.url.path == "/":
            response.headers["Cache-Control"] = "no-store"
        return response

    # ------------------------------------------------------------------
    # REST API
    # ------------------------------------------------------------------
    @app.get("/api/health")
    async def api_health() -> dict[str, Any]:
        return {"ok": True, "version": __version__, "status": monitor_engine.alert_engine.overall_status}

    @app.get("/api/snapshot")
    async def api_snapshot() -> dict[str, Any]:
        snap = monitor_engine.get_snapshot()
        snap["version"] = __version__
        return snap

    @app.get("/api/network/history")
    async def api_network_history(days: int = Query(default=7, ge=1, le=30)) -> dict[str, Any]:
        return monitor_db.get_network_history(days=days)

    @app.get("/api/tokens/summary")
    async def api_tokens_summary(
        range: str = Query(default="7d", pattern="^(today|24h|7d|30d|all)$"),
        app_filter: str = Query(default="all", alias="app"),
    ) -> dict[str, Any]:
        cfg = cfg_mgr.get()
        summary = monitor_db.get_token_summary(
            range_key=range,
            app_filter=app_filter,
            usd_to_cny=cfg.display.usd_to_cny_rate,
            tz_name=cfg.display.timezone,
        )
        summary["codex_limits"] = monitor_engine._codex_limits
        summary["usd_to_cny_rate"] = cfg.display.usd_to_cny_rate
        summary["show_cny"] = cfg.display.show_cny
        summary["timezone"] = cfg.display.timezone
        summary["pricing_meta"] = monitor_engine.pricing.get_builtin_meta()
        return summary

    @app.get("/api/tokens/sessions")
    async def api_tokens_sessions(
        limit: int = Query(default=40, ge=1, le=200),
        app_filter: str = Query(default="all", alias="app"),
    ) -> dict[str, Any]:
        cfg = cfg_mgr.get()
        return {
            "sessions": monitor_db.get_token_sessions(
                limit=limit,
                app_filter=app_filter,
                usd_to_cny=cfg.display.usd_to_cny_rate,
                tz_name=cfg.display.timezone,
            ),
            "usd_to_cny_rate": cfg.display.usd_to_cny_rate,
            "show_cny": cfg.display.show_cny,
            "timezone": cfg.display.timezone,
        }

    @app.get("/api/tokens/export")
    async def api_tokens_export(
        kind: str = Query(default="models", pattern="^(models|daily|sessions)$"),
        range: str = Query(default="7d", pattern="^(today|24h|7d|30d|all)$"),
        app_filter: str = Query(default="all", alias="app"),
    ) -> Response:
        cfg = cfg_mgr.get()
        filename, csv_text = build_tokens_csv(
            kind=kind,
            db=monitor_db,
            range_key=range,
            app_filter=app_filter,
            usd_to_cny=cfg.display.usd_to_cny_rate,
            tz_name=cfg.display.timezone,
        )
        return Response(
            content=csv_text.encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/alerts")
    async def api_alerts(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        return {
            "active": monitor_engine.alert_engine.current_alerts,
            "history": monitor_db.get_alerts(limit=limit),
        }

    @app.get("/api/config")
    async def api_get_config() -> dict[str, Any]:
        d = cfg_mgr.to_safe_dict()
        d["startup_enabled"] = is_startup_enabled()
        d["version"] = __version__
        d["data_dir"] = str(cfg_mgr.data_dir)
        return d

    @app.put("/api/config")
    async def api_put_config(payload: dict[str, Any]) -> dict[str, Any]:
        payload.pop("startup_enabled", None)
        payload.pop("version", None)
        payload.pop("data_dir", None)
        mihomo_raw = payload.get("mihomo")
        clear_secret = False
        if isinstance(mihomo_raw, dict):
            clear_secret = bool(mihomo_raw.pop("clear_secret", False))
            mihomo_raw.pop("secret_configured", None)
        prev = cfg_mgr.get()
        try:
            saved = cfg_mgr.save(
                MonitorConfig.model_validate(payload),
                preserve_empty_secret=not clear_secret,
            )
        except Exception as e:
            raise HTTPException(status_code=422, detail=f"配置格式错误: {e}") from e

        monitor_engine._today_tokens = monitor_db.get_today_totals(
            usd_to_cny=saved.display.usd_to_cny_rate,
            tz_name=saved.display.timezone,
        )
        monitor_engine._alert_state = monitor_engine.alert_engine.evaluate(
            config=saved,
            proxy_audit=monitor_engine._proxy_audit,
            probe_snapshot=monitor_engine._probe_snapshot,
            today_tokens=monitor_engine._today_tokens,
        )
        monitor_engine._diagnostics = evaluate_diagnostics(
            config=saved,
            proxy_audit=monitor_engine._proxy_audit,
            probe_snapshot=monitor_engine._probe_snapshot,
            mihomo_data=monitor_engine._mihomo_data,
            apps=monitor_engine._proc_snapshot.get("apps", []),
        )
        if prev.projects != saved.projects:
            monitor_engine.project_tracker.invalidate_cache()
        monitor_engine._broadcast_snapshot()

        network_changed = (
            prev.network_mode != saved.network_mode
            or prev.probes != saved.probes
            or prev.alerts.restricted_countries != saved.alerts.restricted_countries
        )
        if start_background and network_changed:
            asyncio.create_task(monitor_engine.trigger_probe_now(force_msix=False))

        d = cfg_mgr.to_safe_dict(saved)
        d["startup_enabled"] = is_startup_enabled()
        d["version"] = __version__
        d["data_dir"] = str(cfg_mgr.data_dir)
        return d

    # ------------------------------------------------------------------
    # Project Tracker & Resume Export API (permanent local SQLite tables)
    # ------------------------------------------------------------------
    @app.get("/api/projects")
    async def api_list_projects(force: bool = Query(default=False)) -> dict[str, Any]:
        cfg = cfg_mgr.get()
        return await asyncio.to_thread(
            monitor_engine.project_tracker.get_overview_payload,
            cfg,
            monitor_db,
            force,
        )

    @app.post("/api/projects/discover")
    async def api_discover_projects() -> dict[str, Any]:
        cfg = cfg_mgr.get()
        monitor_engine.project_tracker.invalidate_cache()
        return await asyncio.to_thread(
            monitor_engine.project_tracker.get_overview_payload,
            cfg,
            monitor_db,
            True,
        )

    @app.post("/api/projects/ignore")
    async def api_ignore_project_path(body: IgnorePathRequest) -> dict[str, Any]:
        cleaned = clean_display_path(body.path)
        norm = normalize_workspace_path(cleaned)
        if not norm:
            raise HTTPException(status_code=400, detail="路径不能为空")
        monitor_db.ignore_project_path(norm, cleaned)
        return {"ok": True, "norm_path": norm}

    @app.delete("/api/projects/ignore")
    async def api_unignore_project_path(norm_path: str = Query(...)) -> dict[str, Any]:
        removed = monitor_db.unignore_project_path(norm_path)
        return {"ok": True, "removed": removed}

    @app.get("/api/projects/export/markdown")
    async def api_export_projects_markdown(
        scope: str = Query(default="featured", pattern="^(featured|active|completed|all)$"),
    ) -> PlainTextResponse:
        projects = monitor_db.list_projects()
        filename, md = build_resume_markdown(projects, scope=scope)
        return PlainTextResponse(
            content=md,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/projects/export/json")
    async def api_export_projects_json() -> Response:
        backup = monitor_db.export_projects_backup()
        raw = json.dumps(backup, ensure_ascii=False, indent=2).encode("utf-8")
        return Response(
            content=raw,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="ai-monitor-projects-backup.json"'},
        )

    @app.post("/api/projects/import/json")
    async def api_import_projects_json(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            stats = monitor_db.import_projects_backup(payload)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        monitor_engine._broadcast_snapshot()
        return {"ok": True, "imported": stats}

    @app.post("/api/projects")
    async def api_create_project(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            saved = monitor_db.upsert_project(payload)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        # If adopted from a previously ignored path, clear ignored mark
        for wp in saved.get("workspace_paths") or []:
            norm = normalize_workspace_path(wp)
            if norm:
                monitor_db.unignore_project_path(norm)
        monitor_engine._broadcast_snapshot()
        return {"ok": True, "project": saved}

    @app.put("/api/projects/{project_id}")
    async def api_update_project(project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if monitor_db.get_project(project_id) is None:
            raise HTTPException(status_code=404, detail="项目不存在")
        body = dict(payload)
        body["id"] = project_id
        try:
            saved = monitor_db.upsert_project(body)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        monitor_engine._broadcast_snapshot()
        return {"ok": True, "project": saved}

    @app.delete("/api/projects/{project_id}")
    async def api_delete_project(project_id: str) -> dict[str, Any]:
        deleted = monitor_db.delete_project(project_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="项目不存在")
        monitor_engine._broadcast_snapshot()
        return {"ok": True}

    @app.post("/api/projects/{project_id}/milestones")
    async def api_add_milestone(project_id: str, body: MilestoneCreateRequest) -> dict[str, Any]:
        try:
            ms = monitor_db.add_milestone(project_id, body.title, done=body.done)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        monitor_engine._broadcast_snapshot()
        return {"ok": True, "milestone": ms}

    @app.patch("/api/projects/{project_id}/milestones/{milestone_id}")
    async def api_update_milestone(project_id: str, milestone_id: str, body: MilestoneUpdateRequest) -> dict[str, Any]:
        ms = monitor_db.update_milestone(project_id, milestone_id, title=body.title, done=body.done)
        if ms is None:
            raise HTTPException(status_code=404, detail="里程碑不存在")
        monitor_engine._broadcast_snapshot()
        return {"ok": True, "milestone": ms}

    @app.delete("/api/projects/{project_id}/milestones/{milestone_id}")
    async def api_delete_milestone(project_id: str, milestone_id: str) -> dict[str, Any]:
        ok = monitor_db.delete_milestone(project_id, milestone_id)
        if not ok:
            raise HTTPException(status_code=404, detail="里程碑不存在")
        monitor_engine._broadcast_snapshot()
        return {"ok": True}

    @app.post("/api/projects/{project_id}/milestones/{milestone_id}/promote")
    async def api_promote_milestone(
        project_id: str,
        milestone_id: str,
        body: MilestonePromoteRequest = MilestonePromoteRequest(),
    ) -> dict[str, Any]:
        proj = monitor_db.promote_milestone_to_highlight(project_id, milestone_id, body.highlight_text)
        if proj is None:
            raise HTTPException(status_code=404, detail="项目或里程碑不存在")
        monitor_engine._broadcast_snapshot()
        return {"ok": True, "project": proj}

    # ------------------------------------------------------------------
    # Read-only & self-management actions (V1.0 never writes external configs)
    # ------------------------------------------------------------------
    @app.post("/api/actions/probe-now")
    async def api_action_probe_now() -> dict[str, Any]:
        res = await monitor_engine.trigger_probe_now(force_msix=True)
        return {
            "ok": True,
            "probes": res,
            "proxy_audit": monitor_engine._proxy_audit,
            "diagnostics": monitor_engine._diagnostics,
        }

    @app.post("/api/actions/refresh-tokens")
    async def api_action_refresh_tokens(body: RefreshTokensRequest = RefreshTokensRequest()) -> dict[str, Any]:
        res = await monitor_engine.trigger_token_refresh(full_rescan=body.full_rescan)
        return {"ok": True, "result": res}

    @app.post("/api/actions/refresh-antigravity-quota")
    async def api_action_refresh_antigravity_quota() -> dict[str, Any]:
        quota = await monitor_engine.refresh_antigravity_quota()
        return {
            "ok": True,
            "antigravity_quota": quota,
            "account_switched": bool(monitor_engine._last_agy_account_switched),
        }

    @app.post("/api/actions/refresh-codex-quota")
    async def api_action_refresh_codex_quota() -> dict[str, Any]:
        live = await monitor_engine.refresh_codex_live_quota()
        await monitor_engine.trigger_token_refresh(full_rescan=False)
        return {
            "ok": True,
            "live_status": live.get("status"),
            "codex_quota": monitor_engine._describe_codex_quota(time.time()),
        }

    @app.get("/api/actions/export-diagnostic")
    async def api_action_export_diagnostic() -> PlainTextResponse:
        recent_logs: list[str] = []
        try:
            if resolved_log_path.exists():
                recent_logs = resolved_log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
        except OSError:
            pass
        report = build_redacted_diagnostic_report(
            snapshot=monitor_engine.get_snapshot(),
            config=cfg_mgr.get(),
            recent_log_lines=recent_logs,
        )
        return PlainTextResponse(
            content=report,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="ai-monitor-diagnostic-redacted.md"'},
        )

    @app.post("/api/actions/toggle-startup")
    async def api_action_toggle_startup(body: ToggleStartupRequest) -> dict[str, Any]:
        if not body.confirm:
            raise HTTPException(status_code=400, detail="切换开机自启需要显式 confirm=true 二次确认。")
        return await asyncio.to_thread(set_startup_enabled, body.enabled)

    # ------------------------------------------------------------------
    # Live WebSocket stream
    # ------------------------------------------------------------------
    @app.websocket("/ws/live")
    async def ws_live(websocket: WebSocket) -> None:
        await websocket.accept()
        q = monitor_engine.subscribe_ws()
        try:
            await websocket.send_json(monitor_engine.get_snapshot())
            while True:
                try:
                    snap = await asyncio.wait_for(q.get(), timeout=15.0)
                    await websocket.send_json(snap)
                except asyncio.TimeoutError:
                    await websocket.send_json(monitor_engine.get_snapshot())
        except (WebSocketDisconnect, Exception):
            pass
        finally:
            monitor_engine.unsubscribe_ws(q)

    # ------------------------------------------------------------------
    # Offline-first static frontend
    # ------------------------------------------------------------------
    if FRONTEND_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

        @app.get("/")
        async def serve_index() -> FileResponse:
            return FileResponse(str(FRONTEND_DIR / "index.html"))

    return app
