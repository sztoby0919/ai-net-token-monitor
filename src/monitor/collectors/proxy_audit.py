"""Windows system proxy, environment variable, TUN adapter, and MSIX Helium registry auditor."""

from __future__ import annotations

import ctypes
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

import psutil

from ..config import APP_ROOT, MonitorConfig
from ..privacy import redact_proxy_url

if sys.platform == "win32":
    import ctypes.wintypes as wt
    import winreg
else:
    wt = None  # type: ignore[assignment]
    winreg = None  # type: ignore

PROXY_ENV_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
RELAY_BASE_URL_ENV_NAMES = ("OPENAI_BASE_URL", "OPENAI_API_BASE", "ANTHROPIC_BASE_URL")
TUN_KEYWORDS = ("flclash", "meta", "clash", "mihomo", "wintun", "sing-box", "tailscale", "wireguard", "tun")
FAKE_IP_TUN_PREFIXES = ("198.18.", "198.19.")
MACOS_TUN_IPV4_PREFIXES = ("198.18.", "198.19.", "172.19.", "100.64.")


def parse_host_port(proxy_str: Optional[str]) -> tuple[Optional[str], Optional[int]]:
    """Extract (host, port) from strings like '127.0.0.1:7890' or 'http://127.0.0.1:7890'."""
    if not proxy_str:
        return None, None
    s = proxy_str.strip()
    # Handle semicolon-delimited WinINET format: http=127.0.0.1:7890;https=127.0.0.1:7890
    if "=" in s and "://" not in s:
        parts = [p.strip() for p in s.split(";") if p.strip()]
        preferred = None
        for p in parts:
            if p.lower().startswith("https="):
                preferred = p.split("=", 1)[1]
                break
        if not preferred and parts:
            preferred = parts[0].split("=", 1)[-1]
        s = preferred or s
    s = re.sub(r"^[a-zA-Z0-9+.-]+://", "", s)
    if "@" in s:
        s = s.rsplit("@", 1)[-1]
    s = s.split("/", 1)[0]
    m = re.match(r"^([^:]+):(\d+)$", s)
    if not m:
        return None, None
    return m.group(1), int(m.group(2))


def is_local_port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def parse_scutil_proxy_output(output: str) -> dict[str, Any]:
    """Parse macOS `scutil --proxy` output into the unified system-proxy dict."""
    kv: dict[str, str] = {}
    exceptions: list[str] = []
    in_exc = False
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("ExceptionsList"):
            in_exc = True
            continue
        if in_exc:
            if line == "}":
                in_exc = False
                continue
            m_exc = re.match(r"^\d+\s*:\s*(.+)$", line)
            if m_exc:
                exceptions.append(m_exc.group(1).strip())
            continue
        if ":" in line:
            k, _, v = line.partition(":")
            kv[k.strip()] = v.strip()

    http_en = kv.get("HTTPEnable") == "1"
    https_en = kv.get("HTTPSEnable") == "1"
    socks_en = kv.get("SOCKSEnable") == "1"
    pac_en = kv.get("ProxyAutoConfigEnable") == "1"

    server = ""
    if https_en and kv.get("HTTPSProxy") and kv.get("HTTPSPort"):
        server = f"{kv['HTTPSProxy']}:{kv['HTTPSPort']}"
    elif http_en and kv.get("HTTPProxy") and kv.get("HTTPPort"):
        server = f"{kv['HTTPProxy']}:{kv['HTTPPort']}"
    elif socks_en and kv.get("SOCKSProxy") and kv.get("SOCKSPort"):
        server = f"socks5://{kv['SOCKSProxy']}:{kv['SOCKSPort']}"

    pac = kv.get("ProxyAutoConfigURLString", "") if pac_en else ""
    enabled = bool(server)
    host, port = parse_host_port(server)
    return {
        "enabled": enabled,
        "server": redact_proxy_url(server),
        "host": host,
        "port": port,
        "auto_config_url": redact_proxy_url(pac),
        "override": ";".join(exceptions),
        "source": "macos_scutil",
    }


def read_macos_system_proxy() -> dict[str, Any]:
    """Read macOS System Settings proxy via built-in `scutil --proxy`."""
    try:
        proc = subprocess.run(
            ["scutil", "--proxy"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            return parse_scutil_proxy_output(proc.stdout)
        return {"enabled": False, "server": "", "host": None, "port": None, "auto_config_url": "", "override": "", "source": "macos_scutil"}
    except Exception as e:
        return {"enabled": False, "server": "", "host": None, "port": None, "auto_config_url": "", "override": "", "source": "macos_scutil", "error": str(e)}


def read_wininet_proxy() -> dict[str, Any]:
    if sys.platform == "darwin":
        return read_macos_system_proxy()
    if not winreg:
        return {"enabled": False, "server": "", "host": None, "port": None, "auto_config_url": "", "override": ""}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
            def _q(name: str, default: Any = "") -> Any:
                try:
                    val, _ = winreg.QueryValueEx(key, name)
                    return val
                except FileNotFoundError:
                    return default

            enabled = bool(_q("ProxyEnable", 0))
            server = str(_q("ProxyServer", "") or "")
            pac = str(_q("AutoConfigURL", "") or "")
            override = str(_q("ProxyOverride", "") or "")
            host, port = parse_host_port(server)
            return {
                "enabled": enabled,
                "server": redact_proxy_url(server),
                "host": host,
                "port": port,
                "auto_config_url": redact_proxy_url(pac),
                "override": override,
                "source": "wininet",
            }
    except Exception as e:
        return {"enabled": False, "server": "", "error": str(e)}


def read_persistent_proxy_envs() -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {"user": {}, "machine": {}}
    if not winreg:
        # On macOS / Linux, inspect current process/shell proxy env vars (read-only)
        for name in PROXY_ENV_NAMES:
            val = os.environ.get(name) or os.environ.get(name.lower()) or ""
            if val.strip():
                result["user"][name] = redact_proxy_url(val.strip())
        return result

    scopes = [
        ("user", winreg.HKEY_CURRENT_USER, r"Environment"),
        ("machine", winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    ]
    for label, hive, subkey in scopes:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                idx = 0
                while True:
                    try:
                        name, val, _ = winreg.EnumValue(key, idx)
                        if name.upper() in PROXY_ENV_NAMES and val:
                            result[label][name.upper()] = redact_proxy_url(str(val))
                        idx += 1
                    except OSError:
                        break
        except Exception:
            continue
    return result


def read_discovered_relay_base_urls() -> list[dict[str, str]]:
    """Read-only discovery of custom API base URLs (NEVER reads API keys or tokens)."""
    found: dict[str, str] = {}
    if winreg:
        for hive, subkey in (
            (winreg.HKEY_CURRENT_USER, r"Environment"),
            (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        ):
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    idx = 0
                    while True:
                        try:
                            name, val, _ = winreg.EnumValue(key, idx)
                            ku = name.upper()
                            if ku in RELAY_BASE_URL_ENV_NAMES and val and str(val).strip().startswith(("http://", "https://")):
                                found.setdefault(ku, redact_proxy_url(str(val).strip()))
                            idx += 1
                        except OSError:
                            break
            except Exception:
                continue
    for ku in RELAY_BASE_URL_ENV_NAMES:
        v = os.environ.get(ku, "").strip()
        if v.startswith(("http://", "https://")):
            found.setdefault(ku, redact_proxy_url(v))
    return [{"env_key": k, "url": v} for k, v in found.items()]


def read_tun_adapters() -> list[dict[str, Any]]:
    adapters: list[dict[str, Any]] = []
    try:
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()
        for name, st in stats.items():
            if not st.isup:
                continue
            low = name.lower()
            ipv4 = [a.address for a in addrs.get(name, []) if a.family == socket.AF_INET]
            if sys.platform == "darwin" and low.startswith("utun"):
                # macOS always has system IPv6-only utun* interfaces; only treat IPv4 proxy/VPN utun as TUN
                is_tun = any(ip.startswith(MACOS_TUN_IPV4_PREFIXES) for ip in ipv4)
            else:
                is_tun = any(k in low for k in TUN_KEYWORDS) or any(ip.startswith(FAKE_IP_TUN_PREFIXES) for ip in ipv4)
            if is_tun:
                adapters.append(
                    {
                        "name": name,
                        "is_up": st.isup,
                        "ipv4": ipv4,
                        "is_fake_ip_tun": any(ip.startswith(FAKE_IP_TUN_PREFIXES) for ip in ipv4)
                        or any(k in low for k in ("flclash", "clash", "mihomo", "sing-box"))
                        or (sys.platform == "darwin" and low.startswith("utun") and any(ip.startswith(("198.18.", "198.19.", "172.19.")) for ip in ipv4)),
                    }
                )
    except Exception:
        pass
    return adapters


def _parse_user_dat_proxy_raw(hive_path: Path) -> Optional[dict[str, Any]]:
    """Fallback read-only scan of Helium User.dat if unlocked."""
    try:
        data = hive_path.read_bytes()
    except OSError:
        return None
    # Locate UTF-16-LE ProxyServer value near b'ProxyServer'
    idx = data.find(b"ProxyServer")
    if idx == -1:
        return {"found_override": False, "enabled": None, "server": ""}
    window = data[idx : idx + 256]
    m = re.search(rb"((?:[0-9a-zA-Z.:/-]\x00){7,60})", window)
    server = ""
    if m:
        server = m.group(1).decode("utf-16-le", errors="ignore").strip("\x00")
    host, port = parse_host_port(server)
    return {
        "found_override": bool(server),
        "enabled": True if server else None,
        "server": server,
        "host": host,
        "port": port,
        "method": "hive_raw_scan",
    }


def _read_msix_hive_win32(hive_path: Path) -> Optional[dict[str, Any]]:
    """Read MSIX Helium User.dat in-process via Win32 RegLoadAppKeyW (zero subprocess, zero window)."""
    if sys.platform != "win32" or not hive_path.exists():
        return None
    try:
        import winreg

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        reg_load = advapi32.RegLoadAppKeyW
        reg_load.argtypes = [wt.LPCWSTR, ctypes.POINTER(wt.HKEY), wt.DWORD, wt.DWORD, wt.DWORD]
        reg_load.restype = wt.LONG

        reg_open = advapi32.RegOpenKeyExW
        reg_open.argtypes = [wt.HKEY, wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.POINTER(wt.HKEY)]
        reg_open.restype = wt.LONG

        reg_query = advapi32.RegQueryValueExW
        reg_query.argtypes = [
            wt.HKEY,
            wt.LPCWSTR,
            ctypes.POINTER(wt.DWORD),
            ctypes.POINTER(wt.DWORD),
            ctypes.c_void_p,
            ctypes.POINTER(wt.DWORD),
        ]
        reg_query.restype = wt.LONG

        reg_close = advapi32.RegCloseKey
        reg_close.argtypes = [wt.HKEY]
        reg_close.restype = wt.LONG

        KEY_READ = 0x20019
        REG_PROCESS_APPKEY = 0x00000001
        hroot = wt.HKEY()
        rc = reg_load(str(hive_path), ctypes.byref(hroot), KEY_READ, REG_PROCESS_APPKEY, 0)
        if rc != 0:
            return None
        try:
            sub = wt.HKEY()
            sub_rc = reg_open(
                hroot,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
                0,
                KEY_READ,
                ctypes.byref(sub),
            )
            if sub_rc != 0:
                return {"enabled": False, "server": "", "host": "", "port": None, "method": "win32_appkey"}
            try:
                enabled_val: Optional[int] = None
                server_val = ""
                for val_name in ("ProxyEnable", "ProxyServer"):
                    vtype = wt.DWORD()
                    vsize = wt.DWORD(0)
                    qrc = reg_query(sub, val_name, None, ctypes.byref(vtype), None, ctypes.byref(vsize))
                    if qrc == 0 and vsize.value > 0:
                        buf = ctypes.create_string_buffer(vsize.value)
                        if reg_query(sub, val_name, None, ctypes.byref(vtype), buf, ctypes.byref(vsize)) == 0:
                            if val_name == "ProxyEnable" and vtype.value == winreg.REG_DWORD:
                                enabled_val = int.from_bytes(buf.raw[:4], "little")
                            elif val_name == "ProxyServer":
                                server_val = buf.raw.decode("utf-16-le", errors="ignore").rstrip("\x00").strip()
                host, port = parse_host_port(server_val)
                return {
                    "enabled": bool(enabled_val) if enabled_val is not None else False,
                    "server": redact_proxy_url(server_val),
                    "host": host,
                    "port": port,
                    "method": "win32_appkey",
                }
            finally:
                reg_close(sub)
        finally:
            reg_close(hroot)
    except Exception:
        return None


def _resolve_windowless_wininet_helper() -> Optional[tuple[str, list[str]]]:
    """Resolve a Windows GUI-subsystem executable (no console window) supporting `--dump-wininet <out>`."""
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        if exe.exists():
            return str(exe), ["--dump-wininet"]
        return None

    launcher = APP_ROOT / "launch.pyw"
    if not launcher.exists():
        return None

    candidates = [
        Path(sys.executable).resolve().with_name("pythonw.exe"),
        APP_ROOT / ".venv" / "Scripts" / "pythonw.exe",
        Path(sys.base_prefix) / "pythonw.exe",
    ]
    for pyw in candidates:
        if pyw.exists() and pyw.is_file():
            return str(pyw), [str(launcher), "--dump-wininet"]
    return None


def _hidden_startupinfo() -> Any:
    if sys.platform != "win32":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return si


def _ps_single_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def inspect_msix_proxy(package_family_name: str, app_id: str = "App", timeout_sec: int = 12) -> dict[str, Any]:
    """Read effective HKCU Internet Settings inside an MSIX package WITHOUT ever flashing a console window."""
    if sys.platform != "win32":
        return {"supported": False, "package": package_family_name}

    local_app = os.environ.get("LOCALAPPDATA", "")
    helium_path = Path(local_app) / "Packages" / package_family_name / "SystemAppData" / "Helium" / "User.dat"
    if not helium_path.parent.parent.exists():
        return {"supported": True, "installed": False, "package": package_family_name}

    # Tier 1: Direct in-process Win32 RegLoadAppKeyW (instant, zero child process, zero window)
    direct_hive = _read_msix_hive_win32(helium_path)
    if direct_hive is not None:
        return {
            "supported": True,
            "installed": True,
            "package": package_family_name,
            **direct_hive,
            "checked_at": time.time(),
        }

    # Tier 2: Hive is locked by running MSIX app -> invoke a GUI-subsystem helper (AI-Monitor.exe / pythonw.exe)
    # inside the desktop package context. Never spawns cmd.exe, so zero black console flash occurs.
    helper = _resolve_windowless_wininet_helper()
    err = "Windowless MSIX helper unavailable"
    if helper is not None:
        cmd_exe, base_args = helper
        out_path = Path(tempfile.gettempdir()) / f"ai_mon_msix_{os.getpid()}_{int(time.time()*1000)}.json"
        quoted_args = " ".join(f'"{a}"' for a in [*base_args, str(out_path)])
        ps_cmd = (
            f"$out = {_ps_single_quote(str(out_path))}; "
            f"$cmd = {_ps_single_quote(cmd_exe)}; "
            f"$argsStr = {_ps_single_quote(quoted_args)}; "
            f"Invoke-CommandInDesktopPackage -PackageFamilyName {_ps_single_quote(package_family_name)} "
            f"-AppId {_ps_single_quote(app_id)} -PreventBreakaway -Command $cmd -Args $argsStr; "
            "for ($i=0; $i -lt 40; $i++) { "
            "if ((Test-Path $out) -and (Get-Item $out).Length -gt 0) { Start-Sleep -Milliseconds 120; break }; "
            "Start-Sleep -Milliseconds 150 }"
        )
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                creationflags=creation_flags,
                startupinfo=_hidden_startupinfo(),
            )
            if out_path.exists():
                data = json.loads(out_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(data, dict) and not data.get("error"):
                    raw_en = data.get("ProxyEnable")
                    raw_srv = str(data.get("ProxyServer") or "").strip()
                    enabled = bool(int(raw_en)) if raw_en is not None else False
                    host, port = parse_host_port(raw_srv)
                    return {
                        "supported": True,
                        "installed": True,
                        "package": package_family_name,
                        "enabled": enabled,
                        "server": redact_proxy_url(raw_srv),
                        "host": host,
                        "port": port,
                        "method": "Invoke-CommandInDesktopPackage(windowless)",
                        "checked_at": time.time(),
                    }
                err = str((data or {}).get("error") or "Invalid MSIX helper JSON")
            else:
                err = "Empty MSIX probe output"
        except Exception as e:
            err = str(e)
        finally:
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass

    # Tier 3: Fallback raw hive scan if unlocked
    fallback = _parse_user_dat_proxy_raw(helium_path)
    if fallback:
        return {
            "supported": True,
            "installed": True,
            "package": package_family_name,
            **fallback,
            "checked_at": time.time(),
        }
    return {
        "supported": True,
        "installed": True,
        "package": package_family_name,
        "enabled": None,
        "server": "",
        "error": err,
        "checked_at": time.time(),
    }


class ProxyAuditor:
    """Audits system proxy, env vars, TUN adapters, MSIX virtualized registries, and detects conflicts."""

    def __init__(self) -> None:
        self._msix_cache: dict[str, dict[str, Any]] = {}
        self._last_msix_ts: float = 0.0

    def audit(
        self,
        config: MonitorConfig,
        proc_snapshot: dict[str, Any],
        probe_snapshot: Optional[dict[str, Any]] = None,
        force_msix: bool = False,
        allow_msix_refresh: bool = False,
    ) -> dict[str, Any]:
        now = time.time()
        wininet = read_wininet_proxy()
        envs = read_persistent_proxy_envs()
        tun_adapters = read_tun_adapters()
        discovered_relays = read_discovered_relay_base_urls()

        # Refresh MSIX virtualized registries only when explicitly requested (probe loop / manual)
        # so the fast 2s process loop and startup never block on PowerShell.
        if force_msix or (
            allow_msix_refresh
            and ((now - self._last_msix_ts) >= config.intervals.msix_audit_interval_sec or not self._msix_cache)
        ):
            for app in config.apps:
                if app.msix_package:
                    self._msix_cache[app.id] = inspect_msix_proxy(app.msix_package, app.msix_app_id or "App")
            self._last_msix_ts = now

        # Determine active proxy ports from running proxy daemons
        running_daemons = [d for d in proc_snapshot.get("proxy_daemons", []) if d.get("running")]
        active_proxy_ports: list[int] = []
        for d in running_daemons:
            for port in d.get("proxy_ports", []):
                if port not in active_proxy_ports:
                    active_proxy_ports.append(port)

        # Pick primary healthy proxy port using probe_snapshot when available
        primary_port = self._select_primary_port(active_proxy_ports, wininet, probe_snapshot)

        conflicts = self._detect_conflicts(
            config=config,
            wininet=wininet,
            envs=envs,
            running_daemons=running_daemons,
            msix_map=self._msix_cache,
            proc_snapshot=proc_snapshot,
            probe_snapshot=probe_snapshot,
            primary_port=primary_port,
        )

        return {
            "ts": now,
            "wininet": wininet,
            "env_vars": envs,
            "discovered_relays": discovered_relays,
            "tun_adapters": tun_adapters,
            "has_active_tun": any(t.get("is_fake_ip_tun") for t in tun_adapters),
            "msix_proxies": dict(self._msix_cache),
            "active_proxy_ports": active_proxy_ports,
            "primary_proxy_port": primary_port,
            "conflicts": conflicts,
        }

    def _select_primary_port(
        self,
        active_ports: list[int],
        wininet: dict[str, Any],
        probe_snapshot: Optional[dict[str, Any]],
    ) -> Optional[int]:
        if probe_snapshot:
            channels = probe_snapshot.get("channels", {})
            # Prefer a port where openai_auth probe succeeded
            healthy_ports = []
            for p in active_ports:
                ch = channels.get(f"proxy:{p}")
                if ch and ch.get("auth_ok"):
                    healthy_ports.append(p)
            if wininet.get("port") in healthy_ports:
                return int(wininet["port"])
            if healthy_ports:
                return healthy_ports[0]
        if wininet.get("port") and wininet["port"] in active_ports:
            return int(wininet["port"])
        return active_ports[0] if active_ports else (int(wininet["port"]) if wininet.get("port") else None)

    def _detect_conflicts(
        self,
        config: MonitorConfig,
        wininet: dict[str, Any],
        envs: dict[str, dict[str, str]],
        running_daemons: list[dict[str, Any]],
        msix_map: dict[str, dict[str, Any]],
        proc_snapshot: dict[str, Any],
        probe_snapshot: Optional[dict[str, Any]],
        primary_port: Optional[int],
    ) -> list[dict[str, Any]]:
        conflicts: list[dict[str, Any]] = []
        channels = (probe_snapshot or {}).get("channels", {})

        # 1. Multiple proxy daemons actively running simultaneously (ignore idle services without core/ports)
        active_daemons = [
            d
            for d in running_daemons
            if d.get("proxy_ports")
            or any(
                (n.lower()[:-4] if n.lower().endswith(".exe") else n.lower()).endswith(
                    ("core", "mihomo", "v2ray", "xray", "sing-box", "clash-meta")
                )
                for n in d.get("process_names", [])
            )
        ]
        if config.alerts.alert_on_multi_proxy and len(active_daemons) >= 2:
            names = ", ".join(f"{d['name']}({','.join(map(str, d['proxy_ports'])) or 'no-port'})" for d in active_daemons)
            conflicts.append(
                {
                    "id": "MULTI_PROXY_CONFLICT",
                    "severity": "warning",
                    "title": "检测到多个代理内核同时运行",
                    "detail": f"当前同时运行：{names}。多代理并存容易导致端口错配、分流或 TUN 路由互相干扰，建议关闭不用的代理客户端。",
                }
            )

        # 2. MSIX Virtualized Registry drift or dead local port
        # Note: Do NOT blame MSIX registry when m_port == primary_port and m_port is open
        # (transient upstream internet errors belong to ENDPOINT_DOWN, not MSIX drift).
        for app_id, msix in msix_map.items():
            if not msix.get("installed"):
                continue
            m_en = msix.get("enabled")
            m_port = msix.get("port")
            m_srv = msix.get("server") or ""
            if m_en and m_port:
                port_open = is_local_port_open(m_port)
                port_drifted = primary_port is not None and m_port != primary_port
                ch_probe = channels.get(f"proxy:{m_port}")
                drifted_and_broken = port_drifted and (ch_probe is not None and not ch_probe.get("auth_ok", True))
                if (not port_open) or port_drifted:
                    if not port_open:
                        reason = f"端口 {m_port} 当前无代理监听"
                    elif drifted_and_broken:
                        reason = f"与主代理端口 {primary_port} 不一致，且端口 {m_port} 无法连通 OpenAI"
                    else:
                        reason = f"与当前主代理端口 {primary_port} 不一致"
                    conflicts.append(
                        {
                            "id": f"MSIX_PROXY_DRIFT:{app_id}",
                            "severity": "critical",
                            "title": f"{app_id} MSIX 虚拟注册表代理端口异常 ({redact_proxy_url(m_srv)})",
                            "detail": f"MSIX 包 ({msix.get('package')}) 内部代理被覆写为 {redact_proxy_url(m_srv)}，{reason}。这会导致登录换 Token 直接失败；首版保持只读，请按诊断卡中的手动步骤排查修正。",
                            "suggested_port": primary_port or 7890,
                            "current_port": m_port,
                        }
                    )

        # 3. Real WinINET system proxy enabled but pointing to dead port
        if wininet.get("enabled") and wininet.get("port"):
            wp = int(wininet["port"])
            if wininet.get("host") in ("127.0.0.1", "localhost") and not is_local_port_open(wp):
                conflicts.append(
                    {
                        "id": "DEAD_SYS_PROXY",
                        "severity": "critical",
                        "title": f"Windows 系统代理指向未监听端口 {wp}",
                        "detail": f"系统代理已开启 ({wininet.get('server')})，但本地 {wp} 端口无服务监听。",
                    }
                )

        # 4. Persistent User / Machine env proxy pointing to dead port
        for scope, mapping in envs.items():
            for k in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
                val = mapping.get(k)
                if not val:
                    continue
                host, port = parse_host_port(val)
                if host in ("127.0.0.1", "localhost") and port and not is_local_port_open(port):
                    conflicts.append(
                        {
                            "id": f"DEAD_ENV_PROXY:{scope}:{k}",
                            "severity": "warning",
                            "title": f"环境变量 {k} ({scope}) 指向未监听端口 {port}",
                            "detail": f"当前值 {val} 指向的本地端口未监听，可能导致 CLI/桌面后端请求失败。",
                        }
                    )

        # 5. Running app process holding stale proxy env
        for app in proc_snapshot.get("apps", []):
            if not app.get("running"):
                continue
            for k in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
                val = (app.get("proxy_env") or {}).get(k)
                if not val:
                    continue
                host, port = parse_host_port(val)
                if host in ("127.0.0.1", "localhost") and port and not is_local_port_open(port):
                    conflicts.append(
                        {
                            "id": f"STALE_PROC_ENV:{app['id']}:{k}",
                            "severity": "warning",
                            "title": f"{app['name']} 进程环境变量 {k} 指向失效端口 {port}",
                            "detail": f"运行中的进程持有 {k}={val}，建议彻底退出并重启该应用。",
                        }
                    )

        return conflicts
