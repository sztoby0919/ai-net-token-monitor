# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir --windowed build spec for AI Net & Token Monitor V1.0."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files

ROOT = Path(SPECPATH).resolve()
ICON_PATH = ROOT / "assets" / "app.ico"

datas = [
    (str(ROOT / "frontend"), "frontend"),
    (str(ROOT / "config.default.json"), "."),
    (str(ROOT / "pricing.builtin.json"), "."),
]
datas += collect_data_files("certifi")

hiddenimports = [
    "uvicorn",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.http.httptools_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.protocols.websockets.wsproto_impl",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "websockets",
    "h11",
    "anyio._backends._asyncio",
    "socksio",
    "pystray._win32",
    "monitor.main",
    "monitor.tray",
    "monitor.server",
    "monitor.engine",
    "monitor.db",
    "monitor.config",
    "monitor.privacy",
    "monitor.diagnostics",
    "monitor.exporter",
    "monitor.alerts",
    "monitor.actions",
    "monitor.project_exporter",
    "monitor.collectors.projects_discovery",
]

a = Analysis(
    [str(ROOT / "launch.pyw")],
    pathex=[str(ROOT), str(ROOT / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "tkinter", "_tkinter", "matplotlib", "numpy", "scipy", "pandas"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="AI-Monitor",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ICON_PATH) if ICON_PATH.exists() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="AI-Monitor",
)
