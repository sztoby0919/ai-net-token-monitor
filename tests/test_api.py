from pathlib import Path

from fastapi.testclient import TestClient

from monitor.config import ConfigManager
from monitor.db import MonitorDB
from monitor.engine import MonitorEngine
from monitor.server import create_app


def test_api_endpoints_readonly_v1_and_secret_safety(tmp_path: Path):
    cfg_mgr = ConfigManager(data_dir=tmp_path / "data")
    db = MonitorDB(tmp_path / "data" / "monitor.db")
    engine = MonitorEngine(cfg_mgr, db)
    app = create_app(config_manager=cfg_mgr, db=db, engine=engine, start_background=False)

    with TestClient(app) as client:
        health = client.get("/api/health").json()
        assert health["ok"] is True
        assert health["version"] == "1.0.0"

        snap = client.get("/api/snapshot")
        assert snap.status_code == 200
        assert "diagnostics" in snap.json()

        html = client.get("/")
        assert html.status_code == 200
        assert "AI Net &amp; Token Monitor" in html.text

        # Config GET + PUT custom app & secret (secret must never be returned in plaintext)
        cfg = client.get("/api/config").json()
        cfg["mihomo"]["secret"] = "top-secret-mihomo-token"
        cfg["apps"].append(
            {
                "id": "custom_cursor",
                "name": "Cursor",
                "category": "ai",
                "color": "#38bdf8",
                "process_names": ["Cursor.exe"],
                "msix_package": None,
                "msix_app_id": None,
                "support_level": "network_only",
                "builtin": False,
            }
        )
        put_res = client.put("/api/config", json=cfg)
        assert put_res.status_code == 200
        body = put_res.json()
        assert any(a["id"] == "custom_cursor" for a in body["apps"])
        assert body["mihomo"]["secret"] == ""
        assert body["mihomo"]["secret_configured"] is True

        # V1.0 read-only: MSIX external write endpoint must NOT exist
        r_msix = client.post("/api/actions/sync-msix-proxy", json={"app_id": "chatgpt_codex", "target_port": 7890, "confirm": True})
        assert r_msix.status_code == 404

        # Startup self-management toggle still requires confirm=True
        r_start = client.post("/api/actions/toggle-startup", json={"enabled": True, "confirm": False})
        assert r_start.status_code == 400

        # Redacted diagnostic report export
        r_diag = client.get("/api/actions/export-diagnostic")
        assert r_diag.status_code == 200
        assert "脱敏排障报告" in r_diag.text
        assert "top-secret-mihomo-token" not in r_diag.text

    db.close()
