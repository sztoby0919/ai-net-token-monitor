"""Application entry point: single-instance lock, FastAPI/uvicorn server, and Windows tray."""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import logging
from logging.handlers import RotatingFileHandler
import os
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path
from typing import Optional

import uvicorn

from .config import ConfigManager, get_default_data_dir
from .db import MonitorDB
from .engine import MonitorEngine
from .privacy import RedactingLogFilter
from .server import create_app


class _LogStreamAdapter:
    """Minimal stdout/stderr stream adapter forwarding writes into Python's rotating logger."""

    def __init__(self, logger: logging.Logger, level: int = logging.INFO) -> None:
        self._logger = logger
        self._level = level

    def write(self, msg: str) -> int:
        text = (msg or "").strip()
        if text:
            self._logger.log(self._level, text)
        return len(msg or "")

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


def _setup_logging(data_dir: Path, is_windowless: bool) -> Path:
    """Configure bounded RotatingFileHandler (2 MB x 3) with automatic redaction."""
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "monitor.log"
    redactor = RedactingLogFilter()
    handler = RotatingFileHandler(log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    handler.addFilter(redactor)

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    if not is_windowless and sys.stderr is not None:
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        console.addFilter(redactor)
        root_logger.addHandler(console)

    # Silence per-request INFO spam from httpx/httpcore
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    if sys.stdout is None:
        sys.stdout = _LogStreamAdapter(logging.getLogger("stdout"), logging.INFO)  # type: ignore[assignment]
    if sys.stderr is None:
        sys.stderr = _LogStreamAdapter(logging.getLogger("stderr"), logging.ERROR)  # type: ignore[assignment]
    return log_path


def _install_loop_exception_filter(loop: asyncio.AbstractEventLoop) -> None:
    """Suppress harmless Windows Proactor WinError 10054 noise when remote HTTPS servers close keep-alive sockets."""
    orig_handler = loop.get_exception_handler()

    def _handler(lp: asyncio.AbstractEventLoop, context: dict) -> None:
        exc = context.get("exception")
        if isinstance(exc, ConnectionResetError) and getattr(exc, "winerror", None) == 10054:
            return
        if orig_handler is not None:
            orig_handler(lp, context)
        else:
            lp.default_exception_handler(context)

    loop.set_exception_handler(_handler)


def _show_error_dialog(title: str, message: str) -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
    except Exception:
        pass


def _acquire_single_instance_mutex(
    name: str = "Local\\AINetTokenMonitor_v1",
    data_dir: Optional[Path] = None,
) -> Optional[object]:
    """Acquire single-instance lock (Windows named mutex or POSIX fcntl file lock)."""
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:
            return 1
        ERROR_ALREADY_EXISTS = 183
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return None
        return int(handle)

    try:
        import fcntl

        lock_dir = data_dir or get_default_data_dir()
        lock_dir.mkdir(parents=True, exist_ok=True)
        fh = open(lock_dir / ".instance.lock", "w", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.write(str(os.getpid()))
            fh.flush()
            return fh
        except OSError:
            fh.close()
            return None
    except Exception:
        return 1


def _run_main() -> None:
    is_windowless = (sys.stdout is None) or (sys.stderr is None)

    parser = argparse.ArgumentParser(description="AI Net & Token Monitor")
    parser.add_argument("--headless", action="store_true", help="Run without system tray (console/API mode)")
    parser.add_argument("--open-browser", action="store_true", help="Open dashboard URL automatically after startup")
    parser.add_argument("--background", action="store_true", help="Start silently in system tray without opening browser")
    parser.add_argument("--port", type=int, default=None, help="Override server port")
    parser.add_argument("--data-dir", type=str, default=None, help="Override runtime data directory")
    args = parser.parse_args()

    data_dir = Path(args.data_dir) if args.data_dir else get_default_data_dir()
    log_path = _setup_logging(data_dir, is_windowless=is_windowless)

    cfg_mgr = ConfigManager(data_dir=data_dir)
    cfg = cfg_mgr.get()
    host = cfg.server.host or "127.0.0.1"
    port = args.port or cfg.server.port or 17890
    dashboard_url = f"http://{host}:{port}"

    mutex = None if args.headless else _acquire_single_instance_mutex(data_dir=data_dir)
    if not args.headless and mutex is None:
        # Already running: simply open the dashboard and exit cleanly
        if not args.background:
            webbrowser.open(dashboard_url)
        return

    db = MonitorDB(cfg_mgr.data_dir / "monitor.db")
    db.resolve_stale_point_in_time_alerts()
    engine = MonitorEngine(cfg_mgr, db)
    app = create_app(config_manager=cfg_mgr, db=db, engine=engine, start_background=True, log_path=log_path)

    def _run_headless(auto_open: bool) -> None:
        if auto_open:
            threading.Timer(1.5, lambda: webbrowser.open(dashboard_url)).start()
        uv_kwargs = {"host": host, "port": port, "log_level": "info"}
        if is_windowless:
            uv_kwargs["log_config"] = None
        uvicorn.run(app, **uv_kwargs)
        db.close()

    if args.headless:
        _run_headless(auto_open=args.open_browser)
        return

    # Tray mode: run uvicorn in a background daemon thread, pystray on main thread.
    # If tray backend is unavailable (e.g., macOS without PyObjC Cocoa or non-GUI terminal), fall back to headless.
    try:
        from .tray import MonitorTray
    except Exception as exc:
        logging.warning("System tray unavailable (%s); falling back to headless web dashboard at %s", exc, dashboard_url)
        _run_headless(auto_open=(args.open_browser or not args.background))
        return

    uv_config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        log_config=None,
    )
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # safe for background thread
    bg_loop: dict[str, Optional[asyncio.AbstractEventLoop]] = {"loop": None}
    server_thread_ref: dict[str, Optional[threading.Thread]] = {"thread": None}

    def _run_server() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        _install_loop_exception_filter(loop)
        bg_loop["loop"] = loop
        try:
            loop.run_until_complete(server.serve())
        except Exception:
            logging.exception("Uvicorn background server error")
        finally:
            loop.close()

    def _open_when_ready() -> None:
        for _ in range(100):
            if server.started:
                webbrowser.open(dashboard_url)
                return
            time.sleep(0.1)

    def _on_quit() -> None:
        logging.info("Shutting down AI Net & Token Monitor...")
        server.should_exit = True
        st = server_thread_ref["thread"]
        if st and st.is_alive():
            st.join(timeout=3.5)
        db.close()

    try:
        tray = MonitorTray(
            dashboard_url=dashboard_url,
            log_path=log_path,
            data_dir=data_dir,
            loop_getter=lambda: bg_loop["loop"],
            probe_coro_fn=lambda: engine.trigger_probe_now(force_msix=True),
            token_coro_fn=lambda: engine.trigger_token_refresh(full_rescan=False),
            on_quit=_on_quit,
        )
    except Exception as exc:
        logging.warning("Failed to initialize system tray (%s); falling back to headless mode at %s", exc, dashboard_url)
        _run_headless(auto_open=(args.open_browser or not args.background))
        return
    engine.set_callbacks(notify_cb=tray.notify, status_cb=tray.update_from_snapshot)

    t = threading.Thread(target=_run_server, daemon=True, name="uvicorn-thread")
    server_thread_ref["thread"] = t
    t.start()

    # Open dashboard automatically when double-clicked (unless --background is set for Windows startup)
    if args.open_browser or not args.background:
        threading.Thread(target=_open_when_ready, daemon=True, name="browser-opener").start()

    logging.info("AI Net & Token Monitor started in tray mode at %s", dashboard_url)
    tray.run()


def main() -> None:
    is_windowless = (sys.stdout is None) or (sys.stderr is None)
    try:
        _run_main()
    except SystemExit:
        raise
    except Exception:
        tb = traceback.format_exc()
        try:
            d = get_default_data_dir()
            d.mkdir(parents=True, exist_ok=True)
            with open(d / "monitor.log", "a", encoding="utf-8") as f:
                f.write(tb + "\n")
        except Exception:
            pass
        if is_windowless:
            _show_error_dialog("AI Net & Token Monitor 启动失败", f"发生错误，详见 {d / 'monitor.log'}：\n\n{tb[-800:]}")
        else:
            print(tb, file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
