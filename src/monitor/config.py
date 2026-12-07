"""Configuration models and persistence with DPAPI secret protection and frozen-app path support."""

from __future__ import annotations

import copy
import json
import os
import shutil
import sys
import threading
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from .privacy import dpapi_decrypt, dpapi_encrypt, is_dpapi_encrypted


def get_bundle_root() -> Path:
    """Return directory holding read-only bundled assets (frontend, config.default.json, pricing.builtin.json)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parents[2]


def get_app_root() -> Path:
    """Return directory where the executable (or source repo root) resides."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def get_default_data_dir() -> Path:
    """Resolve runtime data dir: LocalAppData in packaged mode (unless portable.flag), or repo/data in source mode."""
    app_root = get_app_root()
    if getattr(sys, "frozen", False):
        if (app_root / "portable.flag").exists():
            return app_root / "data"
        if sys.platform == "darwin":
            target = Path.home() / "Library" / "Application Support" / "AINetTokenMonitor"
            target.mkdir(parents=True, exist_ok=True)
            return target
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            target = Path(local_app) / "AINetTokenMonitor"
            # Seamless migration if user previously had data/ next to exe
            legacy = app_root / "data"
            if legacy.exists() and not (target / "monitor.db").exists() and (legacy / "monitor.db").exists():
                try:
                    target.mkdir(parents=True, exist_ok=True)
                    for fn in ("config.json", "monitor.db", "monitor.db-wal", "monitor.db-shm"):
                        src = legacy / fn
                        if src.exists() and not (target / fn).exists():
                            shutil.copy2(src, target / fn)
                except OSError:
                    pass
            return target
    return app_root / "data"


PROJECT_ROOT = get_bundle_root()
APP_ROOT = get_app_root()
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.default.json"
DEFAULT_DATA_DIR = get_default_data_dir()


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 17890


class IntervalsConfig(BaseModel):
    process_poll_sec: int = Field(default=2, ge=1, le=60)
    token_poll_sec: int = Field(default=15, ge=5, le=300)
    probe_interval_sec: int = Field(default=60, ge=15, le=600)
    msix_audit_interval_sec: int = Field(default=180, ge=30, le=3600)


class AppTargetConfig(BaseModel):
    id: str
    name: str
    category: str = "ai"
    color: str = "#38bdf8"
    process_names: list[str] = Field(default_factory=list)
    msix_package: Optional[str] = None
    msix_app_id: Optional[str] = None
    support_level: Literal["verified_full", "network_only", "experimental"] = "network_only"
    builtin: bool = False


class ProxyDaemonConfig(BaseModel):
    name: str
    process_names: list[str] = Field(default_factory=list)
    default_ports: list[int] = Field(default_factory=list)


class MihomoConfig(BaseModel):
    auto_discover: bool = True
    controller_url: str = ""
    secret: str = ""


class EndpointProbeTarget(BaseModel):
    id: str
    name: str
    url: str
    expected_statuses: list[int] = Field(default_factory=lambda: [200, 301, 302, 400, 401, 403, 404, 405])


class ProbesConfig(BaseModel):
    endpoints: list[EndpointProbeTarget] = Field(default_factory=list)
    relay_endpoints: list[EndpointProbeTarget] = Field(default_factory=list)
    timeout_sec: int = Field(default=8, ge=2, le=30)


class AlertsConfig(BaseModel):
    enable_tray_notifications: bool = True
    enable_codex_quota_tray_notifications: bool = False
    cooldown_sec: int = Field(default=900, ge=30, le=86400)
    restricted_countries: list[str] = Field(
        default_factory=lambda: ["CN", "HK", "MO", "RU", "BY", "KP", "IR", "SY", "CU"]
    )
    daily_token_threshold: int = Field(default=20_000_000, ge=0)
    daily_cost_threshold_usd: float = Field(default=20.0, ge=0.0)
    alert_on_exit_ip_change: bool = True
    alert_on_multi_proxy: bool = True


class PrivacyConfig(BaseModel):
    enable_peb_env_scan: bool = True
    privacy_mode_default: bool = False


class DisplayConfig(BaseModel):
    timezone: str = "Asia/Shanghai"
    usd_to_cny_rate: float = Field(default=7.25, gt=0.0, le=100.0)
    show_cny: bool = True
    onboarding_completed: bool = False


class PricingOverride(BaseModel):
    input_cost_per_token: float = 0.0
    output_cost_per_token: float = 0.0
    cache_read_input_token_cost: float = 0.0
    cache_creation_input_token_cost: float = 0.0
    estimated: bool = True


class TokensConfig(BaseModel):
    include_tokentracker: bool = True
    codex_home: str = "~/.codex"
    antigravity_home: str = "~/.gemini/antigravity"
    tokentracker_home: str = "~/.tokentracker"
    pricing_overrides: dict[str, PricingOverride] = Field(default_factory=dict)


class ProjectsConfig(BaseModel):
    scan_roots: list[str] = Field(default_factory=list)
    active_window_days: int = Field(default=14, ge=1, le=180)
    max_scan_depth: int = Field(default=3, ge=1, le=5)


class MonitorConfig(BaseModel):
    network_mode: Literal["overseas_proxy", "domestic_relay"] = "overseas_proxy"
    server: ServerConfig = Field(default_factory=ServerConfig)
    intervals: IntervalsConfig = Field(default_factory=IntervalsConfig)
    retention_days: int = Field(default=30, ge=1, le=365)
    apps: list[AppTargetConfig] = Field(default_factory=list)
    proxy_daemons: list[ProxyDaemonConfig] = Field(default_factory=list)
    mihomo: MihomoConfig = Field(default_factory=MihomoConfig)
    probes: ProbesConfig = Field(default_factory=ProbesConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)
    privacy: PrivacyConfig = Field(default_factory=PrivacyConfig)
    display: DisplayConfig = Field(default_factory=DisplayConfig)
    tokens: TokensConfig = Field(default_factory=TokensConfig)
    projects: ProjectsConfig = Field(default_factory=ProjectsConfig)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


def expand_path(raw: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(raw)))


class ConfigManager:
    """Thread-safe configuration loader and saver with transparent DPAPI encryption for mihomo.secret."""

    def __init__(
        self,
        data_dir: Optional[Path] = None,
        default_config_path: Optional[Path] = None,
    ) -> None:
        self.data_dir = Path(data_dir) if data_dir else get_default_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_dir / "config.json"
        self.default_config_path = Path(default_config_path) if default_config_path else DEFAULT_CONFIG_PATH
        self._lock = threading.RLock()
        self._mtime_ns: int = 0
        self._config: MonitorConfig = self._load_locked()

    def _read_defaults(self) -> dict[str, Any]:
        if self.default_config_path.exists():
            with open(self.default_config_path, "r", encoding="utf-8") as f:
                return json.load(f)
        return MonitorConfig().model_dump()

    def _prepare_disk_dict(self, cfg: MonitorConfig) -> dict[str, Any]:
        data = cfg.model_dump()
        sec = (data.get("mihomo") or {}).get("secret") or ""
        if sec and not is_dpapi_encrypted(sec):
            data["mihomo"]["secret"] = dpapi_encrypt(sec)
        return data

    def _load_locked(self) -> MonitorConfig:
        defaults = self._read_defaults()
        needs_upgrade_write = False
        if self.config_path.exists():
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    user_data = json.load(f)
                merged = _deep_merge(defaults, user_data)
                # Ensure builtin apps receive updated support_level if older config lacked it
                default_levels = {a["id"]: a.get("support_level") for a in defaults.get("apps", []) if isinstance(a, dict)}
                for app in merged.get("apps", []):
                    if isinstance(app, dict) and app.get("id") in default_levels and not app.get("support_level"):
                        app["support_level"] = default_levels[app["id"]]
                raw_sec = (merged.get("mihomo") or {}).get("secret") or ""
                if raw_sec and not is_dpapi_encrypted(raw_sec):
                    needs_upgrade_write = True
            except Exception:
                merged = defaults
        else:
            merged = defaults
            needs_upgrade_write = True

        # Decrypt mihomo.secret for in-memory runtime use only
        stored_sec = (merged.get("mihomo") or {}).get("secret") or ""
        if stored_sec and is_dpapi_encrypted(stored_sec):
            merged["mihomo"]["secret"] = dpapi_decrypt(stored_sec)

        validated = MonitorConfig.model_validate(merged)
        if needs_upgrade_write:
            self._atomic_write_dict(self._prepare_disk_dict(validated))
        else:
            try:
                self._mtime_ns = self.config_path.stat().st_mtime_ns
            except OSError:
                self._mtime_ns = 0
        return validated

    def _atomic_write_dict(self, data: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.config_path)
        try:
            self._mtime_ns = self.config_path.stat().st_mtime_ns
        except OSError:
            pass

    def get(self) -> MonitorConfig:
        with self._lock:
            try:
                if self.config_path.exists() and self.config_path.stat().st_mtime_ns != self._mtime_ns:
                    self._config = self._load_locked()
            except OSError:
                pass
            return self._config.model_copy(deep=True)

    def to_safe_dict(self, cfg: Optional[MonitorConfig] = None) -> dict[str, Any]:
        """Serialize config for API/UI without exposing plaintext mihomo.secret."""
        c = cfg or self.get()
        d = c.model_dump()
        sec = (d.get("mihomo") or {}).get("secret") or ""
        d["mihomo"]["secret_configured"] = bool(sec)
        d["mihomo"]["secret"] = ""
        return d

    def reload(self) -> MonitorConfig:
        with self._lock:
            self._config = self._load_locked()
            return self._config.model_copy(deep=True)

    def save(self, new_cfg: MonitorConfig, preserve_empty_secret: bool = False) -> MonitorConfig:
        with self._lock:
            data = new_cfg.model_dump()
            if preserve_empty_secret and not (data.get("mihomo") or {}).get("secret"):
                data["mihomo"]["secret"] = self._config.mihomo.secret
            validated = MonitorConfig.model_validate(data)
            self._atomic_write_dict(self._prepare_disk_dict(validated))
            self._config = validated
            return self._config.model_copy(deep=True)

    def update(self, patch: dict[str, Any]) -> MonitorConfig:
        with self._lock:
            current = self._config.model_dump()
            merged = _deep_merge(current, patch)
            validated = MonitorConfig.model_validate(merged)
            self._atomic_write_dict(self._prepare_disk_dict(validated))
            self._config = validated
            return self._config.model_copy(deep=True)
