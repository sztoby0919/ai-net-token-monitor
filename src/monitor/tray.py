"""Cross-platform system tray / macOS menu bar integration using pystray + Pillow."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import webbrowser
from typing import Any, Callable, Optional

import pystray
from PIL import Image, ImageDraw

from .actions import is_startup_enabled, set_startup_enabled


def _open_path_in_os(target: Path) -> None:
    if sys.platform == "win32":
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.Popen(["xdg-open", str(target)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _format_tokens_short(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def build_tray_icon_image(status: str = "healthy") -> Image.Image:
    """Render a crisp 64x64 tray icon with dynamic status ring."""
    colors = {
        "healthy": ("#10b981", "#064e3b"),
        "warning": ("#f59e0b", "#78350f"),
        "critical": ("#ef4444", "#7f1d1d"),
    }
    fg, ring = colors.get(status, colors["healthy"])
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # Dark slate rounded base
    draw.rounded_rectangle((3, 3, 61, 61), radius=14, fill="#0f172a", outline=fg, width=4)
    # Inner radar rings / node dots
    draw.ellipse((15, 15, 49, 49), outline=ring, width=3)
    draw.ellipse((24, 24, 40, 40), fill=fg)
    # Small corner accent dot
    draw.ellipse((45, 11, 53, 19), fill="#38bdf8")
    return img


class MonitorTray:
    """Manages Windows system tray icon, dynamic tooltip, notifications, and menu."""

    def __init__(
        self,
        dashboard_url: str,
        loop_getter: Callable[[], Optional[asyncio.AbstractEventLoop]],
        probe_coro_fn: Callable[[], Any],
        token_coro_fn: Callable[[], Any],
        on_quit: Callable[[], None],
        log_path: Optional[Path] = None,
        data_dir: Optional[Path] = None,
    ) -> None:
        self.dashboard_url = dashboard_url
        self.log_path = log_path
        self.data_dir = data_dir or (log_path.parent if log_path else None)
        self.loop_getter = loop_getter
        self.probe_coro_fn = probe_coro_fn
        self.token_coro_fn = token_coro_fn
        self.on_quit = on_quit
        self._last_status = "healthy"
        self._icons = {
            "healthy": build_tray_icon_image("healthy"),
            "warning": build_tray_icon_image("warning"),
            "critical": build_tray_icon_image("critical"),
        }
        self.icon = pystray.Icon(
            "ai_net_token_monitor",
            self._icons["healthy"],
            "AI Net & Token Monitor",
            menu=self._build_menu(),
        )

    def _build_menu(self) -> pystray.Menu:
        return pystray.Menu(
            pystray.MenuItem("打开监控面板", self._open_dashboard, default=True),
            pystray.MenuItem("立即重新探测网络 & MSIX", self._trigger_probe),
            pystray.MenuItem("刷新本地 Token 统计", self._trigger_tokens),
            pystray.MenuItem("打开数据目录", self._open_data_dir),
            pystray.MenuItem("查看运行日志", self._open_log),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "开机自启",
                self._toggle_startup,
                checked=lambda _item: is_startup_enabled(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出监控", self._quit),
        )

    def _open_dashboard(self, _icon=None, _item=None) -> None:
        webbrowser.open(self.dashboard_url)

    def _open_data_dir(self, _icon=None, _item=None) -> None:
        if self.data_dir and self.data_dir.exists():
            try:
                _open_path_in_os(self.data_dir)
            except Exception:
                pass

    def _open_log(self, _icon=None, _item=None) -> None:
        if self.log_path and self.log_path.exists():
            try:
                _open_path_in_os(self.log_path)
            except Exception:
                pass

    def _trigger_probe(self, _icon=None, _item=None) -> None:
        loop = self.loop_getter()
        if loop and loop.is_running():
            asyncio.run_coroutine_threadsafe(self.probe_coro_fn(), loop)

    def _trigger_tokens(self, _icon=None, _item=None) -> None:
        loop = self.loop_getter()
        if loop and loop.is_running():
            asyncio.run_coroutine_threadsafe(self.token_coro_fn(), loop)

    def _toggle_startup(self, _icon=None, _item=None) -> None:
        current = is_startup_enabled()
        res = set_startup_enabled(not current)
        try:
            self.icon.notify(res.get("message", ""), "AI Net & Token Monitor")
        except Exception:
            pass

    def _quit(self, _icon=None, _item=None) -> None:
        self.icon.stop()
        self.on_quit()

    def update_from_snapshot(self, snap: dict[str, Any]) -> None:
        status = (snap.get("diagnostics") or {}).get("severity") or snap.get("status", "healthy")
        if status != self._last_status and status in self._icons:
            self._last_status = status
            try:
                self.icon.icon = self._icons[status]
            except Exception:
                pass

        if snap.get("offline_history_mode"):
            ip_part = "离线历史模式"
        else:
            eip = (snap.get("probes") or {}).get("primary_exit_ip") or {}
            ip_part = f"{eip.get('country') or '?'} {eip.get('ip')}" if eip.get("ok") else "探测中"
        tok_n = int((snap.get("today_tokens") or {}).get("total_tokens") or 0)
        port = (snap.get("proxy_audit") or {}).get("primary_proxy_port")
        port_part = f":{port}" if port else ""
        # Windows tray tooltip max 127 chars
        tooltip = f"AI 监控{port_part} | {ip_part} | 今日 {_format_tokens_short(tok_n)} tok"
        try:
            self.icon.title = tooltip[:120]
        except Exception:
            pass

    def notify(self, severity: str, title: str, detail: str) -> bool:
        if not self.icon.visible:
            return False
        prefix = {"critical": "[严重] ", "warning": "[警告] "}.get(severity, "")
        full_title = f"{prefix}{title}"[:63]
        short_detail = detail[:220]
        try:
            self.icon.notify(short_detail, full_title)
            return True
        except Exception:
            if sys.platform == "darwin":
                try:
                    esc_msg = short_detail.replace("\\", "\\\\").replace('"', '\\"')
                    esc_title = full_title.replace("\\", "\\\\").replace('"', '\\"')
                    subprocess.run(
                        ["osascript", "-e", f'display notification "{esc_msg}" with title "{esc_title}"'],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=4,
                        check=False,
                    )
                    return True
                except Exception:
                    return False
            return False

    def run(self) -> None:
        self.icon.run()
