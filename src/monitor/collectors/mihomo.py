"""Optional FlClash / Clash Verge (Mihomo) External Controller client."""

from __future__ import annotations

import asyncio
import os
import re
import sys
from pathlib import Path
from typing import Any, Optional

import httpx

from ..config import MonitorConfig

_YAML_CTRL_RE = re.compile(r"^external-controller\s*:\s*(.*)$")
_YAML_SECRET_RE = re.compile(r"^secret\s*:\s*(.*)$")
_CTRL_FILE_CACHE: dict[str, tuple[int, int, str, str]] = {}


def _parse_yaml_scalar(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    if s[0] in ("'", '"'):
        q = s[0]
        end = s.find(q, 1)
        return s[1:end].strip() if end > 0 else s.strip(q).strip()
    # Strip trailing inline comment
    if " #" in s:
        s = s.split(" #", 1)[0].strip()
    elif s.startswith("#"):
        return ""
    if s.lower() in ("null", "~"):
        return ""
    return s


def _read_mihomo_ctrl_from_yaml(path: Path) -> tuple[str, str]:
    """Read top-level external-controller & secret in <1ms with mtime/size cache (avoids multi-second yaml.safe_load)."""
    try:
        st = path.stat()
    except OSError:
        return "", ""
    key = str(path)
    cached = _CTRL_FILE_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2], cached[3]

    ctrl = ""
    secret = ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line or line[0] in (" ", "\t", "#", "-"):
                    continue
                m1 = _YAML_CTRL_RE.match(line)
                if m1:
                    ctrl = _parse_yaml_scalar(m1.group(1))
                    continue
                m2 = _YAML_SECRET_RE.match(line)
                if m2:
                    secret = _parse_yaml_scalar(m2.group(1))
                    continue
    except OSError:
        return "", ""

    _CTRL_FILE_CACHE[key] = (st.st_mtime_ns, st.st_size, ctrl, secret)
    return ctrl, secret


def _normalize_controller_url(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith(":"):
        s = "127.0.0.1" + s
    if not s.startswith("http://") and not s.startswith("https://"):
        s = "http://" + s
    return s.rstrip("/")


def discover_mihomo_controllers(config: MonitorConfig, running_daemons: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return candidate Mihomo controller endpoints (manual config first, then auto-discovered)."""
    candidates: list[dict[str, Any]] = []
    if config.mihomo.controller_url.strip():
        candidates.append(
            {
                "name": "Custom Controller",
                "url": _normalize_controller_url(config.mihomo.controller_url),
                "secret": config.mihomo.secret or "",
                "source": "manual",
            }
        )

    if not config.mihomo.auto_discover:
        return candidates

    running_names = {d["name"].lower() for d in running_daemons if d.get("running")}

    if sys.platform == "darwin":
        app_support = Path.home() / "Library" / "Application Support"
        home = Path.home()
        known_files = [
            ("FlClash", app_support / "com.follow" / "clash" / "config.yaml"),
            ("Clash Verge", app_support / "io.github.clash-verge-rev.clash-verge-rev" / "clash-verge.yaml"),
            ("Mihomo", home / ".config" / "mihomo" / "config.yaml"),
            ("Clash", home / ".config" / "clash" / "config.yaml"),
        ]
    elif sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "")
        known_files = [
            ("FlClash", Path(appdata) / "com.follow" / "clash" / "config.yaml"),
            ("Clash Verge", Path(appdata) / "io.github.clash-verge-rev.clash-verge-rev" / "clash-verge.yaml"),
        ]
    else:
        home = Path.home()
        known_files = [
            ("FlClash", home / ".config" / "com.follow" / "clash" / "config.yaml"),
            ("Clash Verge", home / ".local" / "share" / "io.github.clash-verge-rev.clash-verge-rev" / "clash-verge.yaml"),
            ("Mihomo", home / ".config" / "mihomo" / "config.yaml"),
        ]
    for name, path in known_files:
        try:
            if not path.exists():
                continue
            ctrl, secret = _read_mihomo_ctrl_from_yaml(path)
            daemon_matches = (
                name.lower() in running_names
                or (name in ("Mihomo", "Clash") and any("mihomo" in r or "clash" in r or "v2ray" in r for r in running_names))
            )
            if ctrl and daemon_matches:
                candidates.append(
                    {
                        "name": name,
                        "url": _normalize_controller_url(ctrl),
                        "secret": secret,
                        "source": str(path),
                        "daemon_running": True,
                    }
                )
        except Exception:
            continue

    # Prefer manual first, then running FlClash over Clash Verge
    candidates.sort(key=lambda c: (c["source"] != "manual", not c.get("daemon_running", True), c["name"] != "FlClash"))
    return candidates


class MihomoCollector:
    """Async poller for Mihomo /connections and /proxies with graceful degradation."""

    async def collect(self, config: MonitorConfig, running_daemons: list[dict[str, Any]]) -> dict[str, Any]:
        candidates = await asyncio.to_thread(discover_mihomo_controllers, config, running_daemons)
        flclash_running = any(d["name"] == "FlClash" and d.get("running") for d in running_daemons)

        if not candidates:
            return {
                "connected": False,
                "status": "not_configured",
                "controller_name": None,
                "controller_url": None,
                "hint": (
                    "检测到 FlClash 的 external-controller 当前为空。若需查看每个连接的真实域名与出站节点名，"
                    "可在 FlClash 设置开启外部控制（如 127.0.0.1:9090）或在本页设置中手动填写控制器地址。"
                    if flclash_running
                    else "未发现已开启的 Mihomo/Clash 外部控制接口，当前使用纯系统级 TCP + 出口 IP 监控。"
                ),
                "connections": [],
                "connections_by_port": {},
                "upload_total": 0,
                "download_total": 0,
                "active_groups": [],
            }

        last_error = ""
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            for cand in candidates:
                url = cand["url"]
                headers = {"Authorization": f"Bearer {cand['secret']}"} if cand.get("secret") else {}
                try:
                    resp = await client.get(f"{url}/connections", headers=headers)
                    if resp.status_code != 200:
                        last_error = f"{cand['name']} ({url}) HTTP {resp.status_code}"
                        continue
                    payload = resp.json()
                    conns = payload.get("connections") or []

                    # Also fetch selected proxy groups best-effort
                    active_groups: list[dict[str, Any]] = []
                    try:
                        pr = await client.get(f"{url}/proxies", headers=headers)
                        if pr.status_code == 200:
                            proxies_obj = (pr.json() or {}).get("proxies", {})
                            for gname, ginfo in proxies_obj.items():
                                if isinstance(ginfo, dict) and ginfo.get("type") in ("Selector", "URLTest", "Fallback") and ginfo.get("now"):
                                    active_groups.append({"group": gname, "type": ginfo.get("type"), "now": ginfo.get("now")})
                    except Exception:
                        pass

                    by_port: dict[int, dict[str, Any]] = {}
                    simplified: list[dict[str, Any]] = []
                    for c in conns:
                        meta = c.get("metadata") or {}
                        chains = c.get("chains") or []
                        src_port = int(meta.get("sourcePort") or 0)
                        host = meta.get("host") or meta.get("destinationIP") or ""
                        item = {
                            "id": c.get("id"),
                            "process": meta.get("process") or "",
                            "source_ip": meta.get("sourceIP") or "",
                            "source_port": src_port,
                            "host": host,
                            "destination_ip": meta.get("destinationIP") or "",
                            "destination_port": str(meta.get("destinationPort") or ""),
                            "rule": c.get("rule") or "",
                            "rule_payload": c.get("rulePayload") or "",
                            "outbound_node": chains[0] if chains else "",
                            "chains": chains,
                            "upload": int(c.get("upload") or 0),
                            "download": int(c.get("download") or 0),
                            "start": c.get("start") or "",
                        }
                        if src_port:
                            by_port[src_port] = item
                        simplified.append(item)

                    return {
                        "connected": True,
                        "status": "connected",
                        "controller_name": cand["name"],
                        "controller_url": url,
                        "hint": (
                            "当前连接的是 Clash Verge 控制接口（FlClash 未开启 external-controller）；如需查看 FlClash 节点名请在 FlClash 设置开启外部控制。"
                            if (cand["name"] == "Clash Verge" and flclash_running)
                            else ""
                        ),
                        "connections": simplified[:200],
                        "connections_by_port": by_port,
                        "upload_total": int(payload.get("uploadTotal") or 0),
                        "download_total": int(payload.get("downloadTotal") or 0),
                        "active_groups": active_groups[:15],
                    }
                except Exception as e:
                    err_detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                    last_error = f"{cand['name']} ({url}): {err_detail}"
                    continue

        return {
            "connected": False,
            "status": "unreachable",
            "controller_name": candidates[0]["name"],
            "controller_url": candidates[0]["url"],
            "hint": f"尝试连接 Mihomo 控制接口失败（{last_error}），已自动降级为纯系统级 TCP + 出口 IP 监控。",
            "connections": [],
            "connections_by_port": {},
            "upload_total": 0,
            "download_total": 0,
            "active_groups": [],
        }

    @staticmethod
    def enrich_app_connections(apps: list[dict[str, Any]], mihomo_data: dict[str, Any]) -> None:
        """Attach Mihomo domain/rule/outbound_node info to matching OS TCP connections in place."""
        if not mihomo_data.get("connected"):
            return
        by_port: dict[int, dict[str, Any]] = mihomo_data.get("connections_by_port") or {}
        for app in apps:
            for conn in app.get("connections", []):
                match = by_port.get(int(conn.get("local_port") or 0))
                if match:
                    conn["domain"] = match.get("host") or ""
                    conn["rule"] = match.get("rule") or ""
                    conn["outbound_node"] = match.get("outbound_node") or ""
                    conn["upload"] = match.get("upload", 0)
                    conn["download"] = match.get("download", 0)
