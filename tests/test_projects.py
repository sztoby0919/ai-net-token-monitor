import json
import sqlite3
import subprocess
import time
from pathlib import Path

from fastapi.testclient import TestClient

from monitor.collectors.projects_discovery import (
    ProjectTrackerService,
    clean_display_path,
    detect_tech_stack,
    inspect_git_repo,
    normalize_workspace_path,
)
from monitor.config import ConfigManager
from monitor.db import MonitorDB
from monitor.engine import MonitorEngine
from monitor.project_exporter import build_resume_markdown
from monitor.server import create_app


def _init_fake_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "demo-tool"\ndependencies = ["fastapi", "pytest"]\n',
        encoding="utf-8",
    )
    (repo_dir / "main.py").write_text("print('ok')\n", encoding="utf-8")
    kw = {
        "cwd": str(repo_dir),
        "capture_output": True,
        "text": True,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    subprocess.run(["git", "init"], check=True, **kw)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], check=True, **kw)
    subprocess.run(["git", "config", "user.name", "Dev"], check=True, **kw)
    subprocess.run(["git", "add", "."], check=True, **kw)
    subprocess.run(["git", "commit", "-m", "feat: initial commit"], check=True, **kw)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://alice:supersecret@github.com/alice/demo-tool.git"],
        check=True,
        **kw,
    )


def test_path_normalization_tech_stack_and_git_redaction(tmp_path: Path):
    p1 = normalize_workspace_path(r"\\?\D:\workspace\tools\ai-net-token-monitor")
    p2 = normalize_workspace_path("file:///d%3A/workspace/tools/ai-net-token-monitor/")
    p3 = normalize_workspace_path(r"d:\workspace\tools\ai-net-token-monitor")
    assert p1 == p2 == p3
    assert clean_display_path(r"\\?\D:\workspace\tools\ai-net-token-monitor") == r"D:\workspace\tools\ai-net-token-monitor"

    repo = tmp_path / "demo-tool"
    _init_fake_git_repo(repo)

    stack = detect_tech_stack(repo)
    assert "Python" in stack and "FastAPI" in stack

    git_info = inspect_git_repo(repo)
    assert git_info["is_git"] is True
    assert git_info["commit_count"] == 1
    assert "supersecret" not in git_info["remote_url"]
    assert "github.com/alice/demo-tool" in git_info["remote_url"]
    assert git_info["recent_commits"][0]["subject"] == "feat: initial commit"


def test_projects_permanent_storage_milestones_promote_and_backup_roundtrip(tmp_path: Path):
    db = MonitorDB(tmp_path / "monitor.db")
    old_ts = time.time() - 90 * 86400
    proj = db.upsert_project(
        {
            "name": "分布式推理调度器",
            "status": "active",
            "status_locked": True,
            "resume_featured": True,
            "category": "科研/大创",
            "role": "核心开发",
            "summary": "面向多卡推理集群的动态批调度与负载均衡原型",
            "start_date": "2026-06",
            "end_date": "",
            "workspace_paths": [r"D:\workspace\ai-infra\scheduler"],
            "tech_stack": ["Python", "PyTorch", "vLLM"],
            "highlights": ["设计优先级队列与显存感知调度策略，P99 延迟降低 38%"],
            "metrics": [{"label": "P99 延迟", "value": "-38%"}],
            "links": [{"label": "GitHub", "url": "https://github.com/demo/scheduler"}],
            "notes": "面试重点：不要在简历里写内部测试机器密码",
            "created_at": old_ts,
        }
    )
    ms = db.add_milestone(proj["id"], "完成 KV-Cache 复用压测，吞吐提升 2.1x")
    promoted = db.promote_milestone_to_highlight(proj["id"], ms["id"])
    assert promoted is not None
    assert "完成 KV-Cache 复用压测，吞吐提升 2.1x" in promoted["highlights"]
    assert promoted["milestones"][0]["done"] is True
    assert promoted["milestones"][0]["promoted_to_highlight"] is True

    # 30-day retention pruning MUST NOT touch permanent projects/milestones
    db.prune_old_data(retention_days=30)
    still_there = db.get_project(proj["id"])
    assert still_there is not None
    assert len(still_there["milestones"]) == 1

    # Resume Markdown MUST strip local workspace paths & internal notes
    fname, md = build_resume_markdown([still_there], scope="featured")
    assert fname.startswith("resume-projects-featured-") and fname.endswith(".md")
    assert "分布式推理调度器" in md
    assert "完成 KV-Cache 复用压测，吞吐提升 2.1x" in md
    assert r"D:\workspace\ai-infra\scheduler" not in md
    assert "内部测试机器密码" not in md

    # JSON backup -> clean DB import roundtrip
    backup = db.export_projects_backup()
    db2 = MonitorDB(tmp_path / "monitor_restored.db")
    imp = db2.import_projects_backup(backup)
    assert imp["projects"] == 1 and imp["milestones"] == 1
    restored = db2.get_project(proj["id"])
    assert restored is not None and restored["name"] == "分布式推理调度器"
    assert restored["milestones"][0]["promoted_to_highlight"] is True

    db.close()
    db2.close()


def test_projects_api_discovery_codex_antigravity_and_local_scan(tmp_path: Path):
    # Create fake Codex state_5.sqlite + Antigravity conversation_summaries.db + local scan root
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    agy_home = tmp_path / "agy"
    agy_home.mkdir()
    scan_root = tmp_path / "workspace_root"
    repo_a = scan_root / "alpha-service"
    repo_b = scan_root / "legacy-game"
    _init_fake_git_repo(repo_a)
    repo_b.mkdir(parents=True)
    (repo_b / "project.godot").write_text("[application]\n", encoding="utf-8")

    # Codex DB referencing repo_a with \\?\ extended path
    c_conn = sqlite3.connect(str(codex_home / "state_5.sqlite"))
    c_conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, title TEXT, created_at INTEGER, updated_at INTEGER)")
    now_i = int(time.time())
    c_conn.execute(
        "INSERT INTO threads VALUES (?, ?, ?, ?, ?)",
        ("sess-alpha-1", f"\\\\?\\{repo_a}", "实现 Alpha 接口", now_i - 3600, now_i - 600),
    )
    c_conn.commit()
    c_conn.close()

    # Antigravity DB referencing repo_a via file:/// URI
    a_conn = sqlite3.connect(str(agy_home / "conversation_summaries.db"))
    a_conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, last_modified_time TEXT, workspace_uris TEXT)")
    a_conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)",
        ("conv-alpha-2", "优化 Alpha 架构", "2026-11-30T10:00:00+00:00", json.dumps([repo_a.as_uri()])),
    )
    a_conn.commit()
    a_conn.close()

    cfg_mgr = ConfigManager(data_dir=tmp_path / "data")
    cfg = cfg_mgr.get()
    cfg.tokens.codex_home = str(codex_home)
    cfg.tokens.antigravity_home = str(agy_home)
    cfg.projects.scan_roots = [str(scan_root)]
    cfg_mgr.save(cfg)

    db = MonitorDB(tmp_path / "data" / "monitor.db")
    db.upsert_token_events(
        [
            {
                "dedup_key": "tok:alpha:1",
                "ts": time.time() - 500,
                "source": "codex",
                "app_group": "chatgpt_codex",
                "session_id": "sess-alpha-1",
                "session_title": "实现 Alpha 接口",
                "model": "gpt-5.4",
                "input_tokens": 5000,
                "output_tokens": 1000,
                "total_tokens": 6000,
                "cost_usd": 0.15,
            }
        ]
    )

    engine = MonitorEngine(cfg_mgr, db)
    app = create_app(config_manager=cfg_mgr, db=db, engine=engine, start_background=False)

    with TestClient(app) as client:
        # 1. Auto-discovery merges Codex + Antigravity + local scan for alpha-service AND finds legacy-game
        res = client.post("/api/projects/discover")
        assert res.status_code == 200
        data = res.json()
        cand_names = {c["suggested_name"]: c for c in data["candidates"]}
        assert "alpha-service" in cand_names
        assert "legacy-game" in cand_names
        assert set(cand_names["alpha-service"]["sources"]) >= {"codex", "antigravity", "local_scan"}
        assert cand_names["alpha-service"]["ai_session_count"] == 2
        assert "Godot" in cand_names["legacy-game"]["tech_stack"]

        # 2. Ignore legacy-game -> disappears from candidates
        r_ig = client.post("/api/projects/ignore", json={"path": cand_names["legacy-game"]["path"]})
        assert r_ig.status_code == 200
        d2 = client.get("/api/projects").json()
        assert all(c["suggested_name"] != "legacy-game" for c in d2["candidates"])

        # 3. Adopt alpha-service -> moves into projects, correlates AI tokens & Git commits, appears in snapshot brief
        r_create = client.post(
            "/api/projects",
            json={
                "name": "Alpha 服务",
                "status": "active",
                "resume_featured": True,
                "workspace_paths": [cand_names["alpha-service"]["path"]],
                "tech_stack": ["Python", "FastAPI"],
                "highlights": ["主导设计核心 API 与自动化回归测试"],
            },
        )
        assert r_create.status_code == 200
        pid = r_create.json()["project"]["id"]

        d3 = client.get("/api/projects").json()
        assert d3["counts"]["active"] == 1
        assert d3["counts"]["featured"] == 1
        p_alpha = d3["projects"][0]
        assert p_alpha["git"]["commit_count"] == 1
        assert p_alpha["ai_stats"]["total_tokens"] == 6000

        # Snapshot includes lightweight projects_brief for Overview strip
        snap = client.get("/api/snapshot").json()
        assert snap["projects_brief"]["active_count"] == 1
        assert snap["projects_brief"]["active_items"][0]["name"] == "Alpha 服务"

        # 4. Milestone create + promote + Markdown export + JSON backup
        r_ms = client.post(f"/api/projects/{pid}/milestones", json={"title": "上线灰度监控"})
        assert r_ms.status_code == 200
        mid = r_ms.json()["milestone"]["id"]
        r_prom = client.post(f"/api/projects/{pid}/milestones/{mid}/promote", json={})
        assert r_prom.status_code == 200
        assert "上线灰度监控" in r_prom.json()["project"]["highlights"]

        r_md = client.get("/api/projects/export/markdown?scope=featured")
        assert r_md.status_code == 200
        assert "Alpha 服务" in r_md.text
        assert "上线灰度监控" in r_md.text
        assert str(repo_a) not in r_md.text

        r_bak = client.get("/api/projects/export/json")
        assert r_bak.status_code == 200
        assert r_bak.json()["projects"][0]["id"] == pid

    db.close()
