import asyncio
import time
from datetime import UTC, datetime

from fastapi.testclient import TestClient

from monitor.config import ConfigManager
from monitor.db import MonitorDB
from monitor.engine import MonitorEngine
from monitor.server import create_app


def quota_report(now):
    future = datetime.fromtimestamp(now + 1800, UTC).isoformat()
    past = datetime.fromtimestamp(now - 120, UTC).isoformat()
    return "\n".join([
        "Model Group\tQuota\tRemaining\tReset Time",
        f"Gemini Models\tWeekly Limit Remaining\t73.25%\t{future}",
        f"Gemini Models\tFive Hour Limit Remaining\t86%\t{past}",
        f"Claude and GPT models\tWeekly Limit Remaining\t0%\t{future}",
        "Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z",
        "Gemini Models\tSomething Else\t90%\t--",
        "Unrelated\tWeekly Limit Remaining\t120%\t--",
        "unrelated line",
    ])


def test_antigravity_quota_is_automatically_collected_and_retains_last_good_observation(tmp_path, monkeypatch):
    path = tmp_path / "monitor.db"
    cfg = ConfigManager(data_dir=tmp_path)
    db = MonitorDB(path)
    assert MonitorEngine(cfg, db).get_snapshot()["antigravity_quota"] == {"status": "checking", "observation": None}

    from monitor.collectors import antigravity_quota

    now = int(time.time())
    cli = tmp_path / "agy.exe"
    monkeypatch.setattr(antigravity_quota, "_find_cli", lambda: cli)
    invocations = []
    def run(cmd, **kwargs):
        invocations.append((cmd, kwargs))
        return antigravity_quota.subprocess.CompletedProcess(cmd, 0, stdout=quota_report(now).encode())

    monkeypatch.setattr(antigravity_quota.subprocess, "run", run)

    async def refresh_once():
        engine = MonitorEngine(cfg, db)
        await engine.refresh_antigravity_quota()

    asyncio.run(refresh_once())
    assert invocations[0][0] == [str(cli), "--print-timeout", antigravity_quota.PRINT_TIMEOUT, "--print", "/usage"]
    assert invocations[0][1]["stdin"] == antigravity_quota.subprocess.DEVNULL
    assert invocations[0][1]["timeout"] == antigravity_quota.COMMAND_TIMEOUT
    assert antigravity_quota.COMMAND_TIMEOUT >= 45

    # A new dashboard process serves the last successful snapshot while its first poll is pending.
    db.close()
    db = MonitorDB(path)
    engine = MonitorEngine(cfg, db)
    with TestClient(create_app(cfg, db, engine, start_background=False)) as client:
        previous = client.get("/api/snapshot").json()["antigravity_quota"]
        assert previous["status"] == "checking"
        assert previous["observation"]["historical"] is True
        groups = previous["observation"]["groups"]
        assert [g["name"] for g in groups] == ["Gemini Models", "Claude and GPT models"]
        assert [w["remaining_pct"] for w in groups[0]["windows"]] == [73.25, 86]
        assert [w["status"] for w in groups[0]["windows"]] == ["historical", "awaiting_update"]
        assert groups[1]["windows"][0]["remaining_pct"] == 0
        assert groups[1]["windows"][1]["resets_at"] is None

        def failing_run(cmd, **kwargs):
            raise antigravity_quota.subprocess.TimeoutExpired(cmd, kwargs["timeout"])

        monkeypatch.setattr(antigravity_quota.subprocess, "run", failing_run)
        asyncio.run(engine.refresh_antigravity_quota())
        failed = client.get("/api/snapshot").json()["antigravity_quota"]
        assert failed["status"] == "unavailable"
        assert failed["observation"] == previous["observation"]
    db.close()


def test_antigravity_quota_background_loop_refreshes_without_browser_action(tmp_path, monkeypatch):
    from monitor.collectors import antigravity_quota

    cfg = ConfigManager(data_dir=tmp_path)
    db = MonitorDB(tmp_path / "monitor.db")
    cli = tmp_path / "agy.exe"
    monkeypatch.setattr(antigravity_quota, "_find_cli", lambda: cli)

    calls = 0

    def read_report(cmd, **kwargs):
        nonlocal calls
        calls += 1
        report = quota_report(int(time.time()))
        if calls > 1:
            report = report.replace("73.25%", "72%")
        return antigravity_quota.subprocess.CompletedProcess(cmd, 0, stdout=report.encode())

    monkeypatch.setattr("monitor.engine.ANTIGRAVITY_QUOTA_POLL_SECONDS", 0.03)

    monkeypatch.setattr(antigravity_quota.subprocess, "run", read_report)
    engine = MonitorEngine(cfg, db)
    async def unused_loop():
        await asyncio.Event().wait()

    monkeypatch.setattr(engine, "_process_loop", unused_loop)
    monkeypatch.setattr(engine, "_probe_loop", unused_loop)
    monkeypatch.setattr(engine, "_token_loop", unused_loop)
    monkeypatch.setattr(engine, "_codex_live_quota_loop", unused_loop)

    async def check():
        queue = engine.subscribe_ws()
        await engine.start()
        try:
            snap = await asyncio.wait_for(queue.get(), timeout=3)
            result = snap["antigravity_quota"]
            assert result["status"] == "current"
            assert result["observation"]["historical"] is False
            assert result["observation"]["groups"][1]["windows"][0]["status"] == "current"
            next_result = (await asyncio.wait_for(queue.get(), timeout=3))["antigravity_quota"]
            assert next_result["observation"]["groups"][0]["windows"][0]["remaining_pct"] == 72
        finally:
            await engine.stop()

    asyncio.run(check())
    db.close()


def test_windows_automatic_collection_uses_only_the_standard_install(tmp_path, monkeypatch):
    import os

    import pytest

    from monitor.collectors import antigravity_quota

    if os.name != "nt":
        pytest.skip("The dashboard supports Windows installations")
    local_app_data = tmp_path / "local"
    path_dir = tmp_path / "path"
    path_dir.mkdir()
    (path_dir / "agy.exe").write_text("unrelated program", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setenv("PATH", str(path_dir))
    assert antigravity_quota._find_cli() is None

    executable = local_app_data / "agy" / "bin" / "agy.exe"
    executable.parent.mkdir(parents=True)
    executable.touch()
    assert antigravity_quota._find_cli() == executable


def test_antigravity_quota_manual_refresh_endpoint_and_fast_retry_on_failure(tmp_path, monkeypatch):
    from monitor.collectors import antigravity_quota

    cfg = ConfigManager(data_dir=tmp_path)
    db = MonitorDB(tmp_path / "monitor.db")
    cli = tmp_path / "agy.exe"
    monkeypatch.setattr(antigravity_quota, "_find_cli", lambda: cli)

    calls = 0

    def flaky_run(cmd, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise antigravity_quota.subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return antigravity_quota.subprocess.CompletedProcess(
            cmd, 0, stdout=quota_report(int(time.time())).encode()
        )

    monkeypatch.setattr(antigravity_quota.subprocess, "run", flaky_run)
    engine = MonitorEngine(cfg, db)
    with TestClient(create_app(cfg, db, engine, start_background=False)) as client:
        r1 = client.post("/api/actions/refresh-antigravity-quota")
        assert r1.status_code == 200
        assert r1.json()["antigravity_quota"]["status"] == "unavailable"

        r2 = client.post("/api/actions/refresh-antigravity-quota")
        assert r2.status_code == 200
        assert r2.json()["antigravity_quota"]["status"] == "current"
        assert r2.json()["antigravity_quota"]["observation"]["historical"] is False

    # Verify background loop retries faster than POLL_SECONDS when unavailable
    monkeypatch.setattr("monitor.engine.ANTIGRAVITY_QUOTA_POLL_SECONDS", 10.0)
    monkeypatch.setattr("monitor.engine.ANTIGRAVITY_QUOTA_RETRY_SECONDS", 0.03)
    calls = 0
    engine2 = MonitorEngine(cfg, db)

    async def unused_loop():
        await asyncio.Event().wait()

    monkeypatch.setattr(engine2, "_process_loop", unused_loop)
    monkeypatch.setattr(engine2, "_probe_loop", unused_loop)
    monkeypatch.setattr(engine2, "_token_loop", unused_loop)
    monkeypatch.setattr(engine2, "_codex_live_quota_loop", unused_loop)

    async def verify_retry():
        q = engine2.subscribe_ws()
        await engine2.start()
        try:
            s1 = await asyncio.wait_for(q.get(), timeout=2)
            assert s1["antigravity_quota"]["status"] == "unavailable"
            # Should recover within << 10s thanks to fast RETRY_SECONDS
            s2 = await asyncio.wait_for(q.get(), timeout=2)
            assert s2["antigravity_quota"]["status"] == "current"
        finally:
            await engine2.stop()

    asyncio.run(verify_retry())
    db.close()


def test_background_poll_silently_retries_once_when_already_healthy(tmp_path, monkeypatch):
    from monitor.collectors import antigravity_quota

    cfg = ConfigManager(data_dir=tmp_path)
    db = MonitorDB(tmp_path / "monitor.db")
    cli = tmp_path / "agy.exe"
    monkeypatch.setattr(antigravity_quota, "_find_cli", lambda: cli)
    monkeypatch.setattr("monitor.engine.ANTIGRAVITY_QUOTA_RETRY_SECONDS", 0.01)

    seq = ["ok", "timeout", "ok", "timeout", "timeout"]
    idx = 0

    def scripted_run(cmd, **kwargs):
        nonlocal idx
        action = seq[min(idx, len(seq) - 1)]
        idx += 1
        if action == "timeout":
            raise antigravity_quota.subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return antigravity_quota.subprocess.CompletedProcess(
            cmd, 0, stdout=quota_report(int(time.time())).encode()
        )

    monkeypatch.setattr(antigravity_quota.subprocess, "run", scripted_run)
    engine = MonitorEngine(cfg, db)
    engine._probe_snapshot = {"offline_history_mode": False}

    # 1. First poll succeeds -> status becomes "current"
    res1 = asyncio.run(engine.refresh_antigravity_quota(background=True))
    assert res1["status"] == "current"

    # 2. Next background poll hits 1 transient timeout then succeeds on silent retry -> never reports "unavailable"
    res2 = asyncio.run(engine.refresh_antigravity_quota(background=True))
    assert res2["status"] == "current"
    assert idx == 3

    # 3. Two consecutive timeouts DO report "unavailable" while preserving last good observation
    res3 = asyncio.run(engine.refresh_antigravity_quota(background=True))
    assert res3["status"] == "unavailable"
    assert res3["observation"] is not None
    assert idx == 5
    db.close()


def test_antigravity_account_detection_switch_isolation_and_desktop_mismatch(tmp_path, monkeypatch):
    from monitor.collectors import antigravity_quota

    # 1. Test CLI log email parser & desktop validated login parser
    fake_cli_log = tmp_path / "cli.log"
    fake_cli_log.write_text(
        "I1207 22:23:48.005 server_oauth.go:221] applyAuthResult: email=Alice@Example.com, authMethod=consumer\n",
        encoding="utf-8",
    )
    assert antigravity_quota.read_cli_account_email(cli_log_path=fake_cli_log) == "alice@example.com"

    fake_ls_log = tmp_path / "language_server.log"
    fake_ls_log.write_text(
        "ERROR: logging before google.Init: I1206 20:38:02.781408 1148785 login_telemetry.go:232] [auth-login] attempt=6 done last_step=validated\n",
        encoding="utf-8",
    )
    desktop_ts = antigravity_quota.read_desktop_last_login_ts(log_path=fake_ls_log)
    assert desktop_ts is not None

    # 2. Test DB account switch clears old account burn-rate history & API reports account_switched
    cfg = ConfigManager(data_dir=tmp_path)
    db = MonitorDB(tmp_path / "monitor.db")
    cli = tmp_path / "agy.exe"
    monkeypatch.setattr(antigravity_quota, "_find_cli", lambda: cli)

    now = time.time()
    current_email = ["alice@example.com"]
    current_pct = ["80%"]

    def fake_run(cmd, **kwargs):
        rep = quota_report(int(now)).replace("73.25%", current_pct[0])
        return antigravity_quota.subprocess.CompletedProcess(cmd, 0, stdout=rep.encode())

    monkeypatch.setattr(antigravity_quota.subprocess, "run", fake_run)
    monkeypatch.setattr(antigravity_quota, "read_cli_account_email", lambda started_at=None: current_email[0])
    # Simulate Desktop logged in AFTER alice was first seen
    monkeypatch.setattr("monitor.engine.read_desktop_last_login_ts", lambda: now + 300)

    engine = MonitorEngine(cfg, db)
    engine._probe_snapshot = {"offline_history_mode": False}

    with TestClient(create_app(cfg, db, engine, start_background=False)) as client:
        r1 = client.post("/api/actions/refresh-antigravity-quota")
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["account_switched"] is False
        obs1 = b1["antigravity_quota"]["observation"]
        assert obs1["account_email"] == "alice@example.com"
        assert obs1["desktop_login_newer"] is True
        assert len(db.get_quota_history("antigravity", "gemini models", "Weekly", since_ts=now - 3600)) == 1

        # Now user switches CLI account to bob@example.com with 100% quota
        current_email[0] = "bob@example.com"
        current_pct[0] = "100%"
        monkeypatch.setattr("monitor.engine.read_desktop_last_login_ts", lambda: now - 10)
        r2 = client.post("/api/actions/refresh-antigravity-quota")
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["account_switched"] is True
        obs2 = b2["antigravity_quota"]["observation"]
        assert obs2["account_email"] == "bob@example.com"
        assert obs2["desktop_login_newer"] is False
        # Old account history was wiped so only bob's 1 sample remains
        hist = db.get_quota_history("antigravity", "gemini models", "Weekly", since_ts=now - 3600)
        assert len(hist) == 1
        assert hist[0][1] == 100.0
    db.close()
