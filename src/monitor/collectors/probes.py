"""Async Exit IP geolocation, clock skew, and AI/relay endpoint health prober."""

from __future__ import annotations

import asyncio
import datetime
from email.utils import parsedate_to_datetime
import ssl
import time
from typing import Any, Optional

import certifi
import httpx

from ..config import EndpointProbeTarget, MonitorConfig
from ..privacy import redact_text

# Build ONE shared SSL context once so per-probe httpx clients never stall the event loop
# repeatedly loading CA bundles on Windows.
_SHARED_SSL_CTX = ssl.create_default_context(cafile=certifi.where())
_GEMINI_WEB_URL = "https://gemini.google.com/app"


def _fmt_exc(e: BaseException) -> str:
    msg = str(e).strip()
    return redact_text(f"{type(e).__name__}: {msg}" if msg else type(e).__name__)


def classify_probe_error(e: BaseException) -> str:
    """Categorize network errors so diagnostics can distinguish TLS/DNS/timeout/connect clues."""
    name = type(e).__name__.lower()
    msg = str(e).lower()
    if "ssl" in name or "ssl" in msg or "cert" in msg or "tls" in msg or "handshake" in msg:
        return "ssl_tls"
    if "timeout" in name or "timed out" in msg:
        return "timeout"
    if "getaddrinfo" in msg or "name or service not known" in msg or "dns" in msg or "nodename" in msg:
        return "dns"
    if "connect" in name or "connection" in msg or "refused" in msg:
        return "connect"
    return "other"


def _extract_clock_skew(resp: httpx.Response) -> Optional[float]:
    date_hdr = resp.headers.get("date")
    if not date_hdr:
        return None
    try:
        dt = parsedate_to_datetime(date_hdr)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        return round((now_utc - dt.astimezone(datetime.timezone.utc)).total_seconds(), 1)
    except Exception:
        return None


async def probe_exit_ip(
    client: httpx.AsyncClient,
    timeout_sec: float = 5.0,
) -> dict[str, Any]:
    """Probe public IPv4 exit IP and geolocation (IPv4-consistent to avoid dual-stack flapping)."""
    t0 = time.perf_counter()
    errors: list[str] = []
    req_timeout = httpx.Timeout(min(timeout_sec, 5.0))

    # Provider 1: api-ipv4.ip.sb (explicit IPv4 endpoint so dual-stack nodes don't flap IPv4 <-> IPv6)
    try:
        r = await client.get("https://api-ipv4.ip.sb/geoip", timeout=req_timeout)
        if r.status_code == 200:
            d = r.json()
            if d.get("ip"):
                return {
                    "ok": True,
                    "ip": d.get("ip", ""),
                    "country": (d.get("country_code") or "").upper(),
                    "region": d.get("region") or "",
                    "city": d.get("city") or "",
                    "isp": d.get("organization") or d.get("isp") or "",
                    "provider": "api-ipv4.ip.sb",
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "clock_skew_sec": _extract_clock_skew(r),
                }
    except Exception as e:
        errors.append(f"api-ipv4.ip.sb: {_fmt_exc(e)}")

    # Provider 2: ipinfo.io (IPv4)
    try:
        r = await client.get("https://ipinfo.io/json", timeout=req_timeout)
        if r.status_code == 200:
            d = r.json()
            if d.get("ip"):
                return {
                    "ok": True,
                    "ip": d.get("ip", ""),
                    "country": (d.get("country") or "").upper(),
                    "region": d.get("region") or "",
                    "city": d.get("city") or "",
                    "isp": d.get("org") or "",
                    "provider": "ipinfo.io",
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "clock_skew_sec": _extract_clock_skew(r),
                }
    except Exception as e:
        errors.append(f"ipinfo.io: {_fmt_exc(e)}")

    # Provider 3: cloudflare 1.1.1.1 IPv4 trace
    try:
        r = await client.get("https://1.1.1.1/cdn-cgi/trace", timeout=req_timeout)
        if r.status_code == 200:
            kv = {}
            for line in r.text.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    kv[k.strip()] = v.strip()
            if kv.get("ip"):
                return {
                    "ok": True,
                    "ip": kv.get("ip", ""),
                    "country": (kv.get("loc") or "").upper(),
                    "region": "",
                    "city": kv.get("colo") or "",
                    "isp": "Cloudflare Trace",
                    "provider": "cloudflare-v4",
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "clock_skew_sec": _extract_clock_skew(r),
                }
    except Exception as e:
        errors.append(f"cloudflare-v4: {_fmt_exc(e)}")

    return {
        "ok": False,
        "ip": "",
        "country": "",
        "region": "",
        "city": "",
        "isp": "",
        "provider": "",
        "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
        "clock_skew_sec": None,
        "error": "; ".join(errors)[:300],
    }


async def probe_single_endpoint(
    client: httpx.AsyncClient,
    target: EndpointProbeTarget,
    channel: str,
    timeout_sec: float = 8.0,
    retries: int = 1,
) -> dict[str, Any]:
    last_err = ""
    last_kind = "other"
    latency = 0.0
    for attempt in range(retries + 1):
        t0 = time.perf_counter()
        try:
            resp = await client.get(target.url, timeout=httpx.Timeout(timeout_sec), follow_redirects=False)
            latency = round((time.perf_counter() - t0) * 1000, 1)
            ok = resp.status_code in target.expected_statuses
            return {
                "channel": channel,
                "target_id": target.id,
                "target_name": target.name,
                "url": target.url,
                "ok": ok,
                "status_code": resp.status_code,
                "latency_ms": latency,
                "clock_skew_sec": _extract_clock_skew(resp),
                "error_kind": "" if ok else "http_status",
                "error": "" if ok else f"Unexpected HTTP {resp.status_code}",
            }
        except Exception as e:
            latency = round((time.perf_counter() - t0) * 1000, 1)
            last_err = _fmt_exc(e)[:240]
            last_kind = classify_probe_error(e)
            if attempt < retries:
                await asyncio.sleep(0.35)
    return {
        "channel": channel,
        "target_id": target.id,
        "target_name": target.name,
        "url": target.url,
        "ok": False,
        "status_code": None,
        "latency_ms": latency,
        "clock_skew_sec": None,
        "error_kind": last_kind,
        "error": last_err,
    }


class NetworkProber:
    """Runs Exit IP, clock skew, and AI/relay endpoint probes across direct and active local proxy ports."""

    def _resolve_endpoints(
        self,
        config: MonitorConfig,
        discovered_relays: Optional[list[dict[str, str]]] = None,
    ) -> list[EndpointProbeTarget]:
        if config.network_mode != "domestic_relay":
            targets = list(config.probes.endpoints)
            if not any(
                t.id == "google_gemini_web" or t.url.rstrip("/") == _GEMINI_WEB_URL
                for t in targets
            ):
                targets.append(EndpointProbeTarget(
                    id="google_gemini_web",
                    name="Google Gemini 网页版",
                    url=_GEMINI_WEB_URL,
                    expected_statuses=[200, 301, 302, 303, 307, 308],
                ))
            return targets

        targets: list[EndpointProbeTarget] = list(config.probes.relay_endpoints)
        seen_urls = {t.url.rstrip("/").lower() for t in targets}
        for item in discovered_relays or []:
            u = (item.get("url") or "").strip()
            if not u or u.rstrip("/").lower() in seen_urls:
                continue
            seen_urls.add(u.rstrip("/").lower())
            targets.append(
                EndpointProbeTarget(
                    id=f"env_{item['env_key'].lower()}",
                    name=f"环境变量 {item['env_key']}",
                    url=u,
                    expected_statuses=[200, 301, 302, 400, 401, 403, 404, 405],
                )
            )
        if not targets:
            # Safe domestic connectivity baseline so domestic_relay mode works even before user adds custom URLs
            targets.append(
                EndpointProbeTarget(
                    id="cn_baseline",
                    name="国内直连基准 (AliDNS)",
                    url="https://dns.alidns.com/resolve?name=example.com",
                    expected_statuses=[200, 301, 302, 400, 403, 404],
                )
            )
        return targets

    async def run_probes(
        self,
        config: MonitorConfig,
        active_proxy_ports: list[int],
        discovered_relays: Optional[list[dict[str, str]]] = None,
    ) -> dict[str, Any]:
        now = time.time()
        restricted = {c.upper() for c in config.alerts.restricted_countries}
        timeout = float(config.probes.timeout_sec)
        endpoints = self._resolve_endpoints(config, discovered_relays)

        channel_specs: list[tuple[str, str, Optional[str]]] = [
            ("direct", "直连 / TUN", None),
        ]
        seen_ports = set()
        for p in active_proxy_ports:
            if p not in seen_ports:
                seen_ports.add(p)
                channel_specs.append((f"proxy:{p}", f"代理 127.0.0.1:{p}", f"http://127.0.0.1:{p}"))

        async def _probe_channel(ch_id: str, label: str, proxy_url: Optional[str]) -> tuple[str, dict[str, Any]]:
            client_kwargs: dict[str, Any] = {
                "verify": _SHARED_SSL_CTX,
                "timeout": httpx.Timeout(timeout),
                "trust_env": False,
                "follow_redirects": True,
                "headers": {"User-Agent": "ai-net-token-monitor/1.0"},
            }
            if proxy_url:
                client_kwargs["proxy"] = proxy_url

            async with httpx.AsyncClient(**client_kwargs) as client:
                ip_task = probe_exit_ip(client, timeout_sec=timeout)
                ep_tasks = [
                    probe_single_endpoint(client, ep, ch_id, timeout_sec=timeout, retries=1)
                    for ep in endpoints
                ]
                ip_res, *ep_results = await asyncio.gather(ip_task, *ep_tasks)

            country = (ip_res.get("country") or "").upper()
            ip_res["is_risky"] = bool(
                config.network_mode == "overseas_proxy" and country and country in restricted
            )
            auth_ep = next((e for e in ep_results if e["target_id"] == "openai_auth"), None)
            any_ep_ok = any(e["ok"] for e in ep_results)
            all_ok = all(e["ok"] for e in ep_results) if ep_results else ip_res.get("ok", False)
            return ch_id, {
                "channel": ch_id,
                "label": label,
                "proxy_url": proxy_url,
                "exit_ip": ip_res,
                "endpoints": ep_results,
                "auth_ok": bool(auth_ep["ok"]) if auth_ep else any_ep_ok,
                "any_ok": bool(ip_res.get("ok") or any_ep_ok),
                "all_ok": all_ok,
            }

        results_list = await asyncio.gather(*[_probe_channel(c, l, u) for c, l, u in channel_specs])
        channels = dict(results_list)

        # Pick primary channel: in domestic_relay prefer direct first; in overseas_proxy prefer healthy proxy port
        primary_channel = None
        if config.network_mode == "domestic_relay":
            direct_ch = channels.get("direct")
            if direct_ch and direct_ch.get("any_ok"):
                primary_channel = direct_ch
        if not primary_channel:
            for p in active_proxy_ports:
                ch = channels.get(f"proxy:{p}")
                if ch and ch["exit_ip"].get("ok") and ch.get("auth_ok"):
                    primary_channel = ch
                    break
        if not primary_channel:
            for ch in channels.values():
                if ch.get("any_ok"):
                    primary_channel = ch
                    break

        all_endpoint_rows = []
        clock_skews: list[float] = []
        for ch in channels.values():
            if ch["exit_ip"].get("clock_skew_sec") is not None:
                clock_skews.append(float(ch["exit_ip"]["clock_skew_sec"]))
            for ep in ch["endpoints"]:
                all_endpoint_rows.append(ep)
                if ep.get("clock_skew_sec") is not None:
                    clock_skews.append(float(ep["clock_skew_sec"]))

        # Median clock skew across successful HTTP Date headers
        clock_skew_sec: Optional[float] = None
        if clock_skews:
            clock_skews.sort()
            clock_skew_sec = clock_skews[len(clock_skews) // 2]

        offline_history_mode = not any(ch.get("any_ok") for ch in channels.values())

        return {
            "ts": now,
            "network_mode": config.network_mode,
            "channels": channels,
            "primary_channel": primary_channel["channel"] if primary_channel else None,
            "primary_exit_ip": primary_channel["exit_ip"] if primary_channel else None,
            "endpoint_rows": all_endpoint_rows,
            "clock_skew_sec": clock_skew_sec,
            "offline_history_mode": offline_history_mode,
        }
