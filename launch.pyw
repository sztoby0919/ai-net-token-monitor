"""Direct windowless entry point (no PYTHONPATH dependency required)."""

import json
import sys
from pathlib import Path

# Fast-path silent helper invoked inside MSIX DesktopPackage context so reading
# virtualized HKCU Internet Settings never spawns cmd.exe or flashes a console.
if len(sys.argv) >= 3 and sys.argv[1] == "--dump-wininet":
    out_path = Path(sys.argv[2])
    payload = {"ProxyEnable": None, "ProxyServer": ""}
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            for name in ("ProxyEnable", "ProxyServer"):
                try:
                    val, _ = winreg.QueryValueEx(key, name)
                    payload[name] = val
                except OSError:
                    pass
    except Exception as exc:
        payload["error"] = str(exc)
    try:
        out_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    sys.exit(0)

ROOT = Path(__file__).resolve().parent
SRC = str(ROOT / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from monitor.main import main

if __name__ == "__main__":
    main()
