"""Live Windows process, TCP port/IP connection, and PEB proxy env collector."""

from __future__ import annotations

import ctypes
import sys
import time
from typing import Any, Optional

import psutil

if sys.platform == "win32":
    import ctypes.wintypes as wt
else:
    wt = None  # type: ignore[assignment]

from ..config import AppTargetConfig, MonitorConfig, ProxyDaemonConfig
from ..privacy import redact_proxy_url

PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


def _read_process_proxy_env_windows(pid: int) -> dict[str, str]:
    """Best-effort read of proxy-related env vars from a Windows x64 process PEB."""
    if sys.platform != "win32":
        return {}
    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010

    class PROCESS_BASIC_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("Reserved1", ctypes.c_void_p),
            ("PebBaseAddress", ctypes.c_void_p),
            ("Reserved2", ctypes.c_void_p * 2),
            ("UniqueProcessId", ctypes.c_void_p),
            ("Reserved3", ctypes.c_void_p),
        ]

    try:
        ntdll = ctypes.WinDLL("ntdll")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wt.HANDLE
        kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        kernel32.ReadProcessMemory.argtypes = [
            wt.HANDLE,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        kernel32.CloseHandle.argtypes = [wt.HANDLE]

        h = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not h:
            return {}
        try:
            pbi = PROCESS_BASIC_INFORMATION()
            ret_len = wt.ULONG()
            if ntdll.NtQueryInformationProcess(h, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret_len)) != 0:
                return {}
            if not pbi.PebBaseAddress:
                return {}
            ptr = ctypes.c_uint64()
            read = ctypes.c_size_t()
            if not kernel32.ReadProcessMemory(h, ctypes.c_void_p(pbi.PebBaseAddress + 0x20), ctypes.byref(ptr), 8, ctypes.byref(read)):
                return {}
            rtl_params = ptr.value
            if not rtl_params:
                return {}
            env_ptr = ctypes.c_uint64()
            env_size = ctypes.c_uint64()
            if not kernel32.ReadProcessMemory(h, ctypes.c_void_p(rtl_params + 0x80), ctypes.byref(env_ptr), 8, ctypes.byref(read)):
                return {}
            kernel32.ReadProcessMemory(h, ctypes.c_void_p(rtl_params + 0x3F0), ctypes.byref(env_size), 8, ctypes.byref(read))
            if not env_ptr.value:
                return {}
            sz = min(env_size.value, 262144) if env_size.value else 65536
            buf = ctypes.create_string_buffer(sz)
            if not kernel32.ReadProcessMemory(h, ctypes.c_void_p(env_ptr.value), buf, sz, ctypes.byref(read)):
                return {}
            text = buf.raw[: read.value].decode("utf-16-le", errors="ignore")
            found: dict[str, str] = {}
            for entry in text.split("\x00"):
                if "=" not in entry:
                    continue
                k, _, v = entry.partition("=")
                ku = k.upper()
                if ku in PROXY_ENV_KEYS and v:
                    found[ku] = redact_proxy_url(v)
            return found
        finally:
            kernel32.CloseHandle(h)
    except Exception:
        return {}


def _is_loopback(addr: str) -> bool:
    if not addr:
        return False
    return addr.startswith("127.") or addr in ("::1", "0.0.0.0", "::", "localhost")


def _match_process_name(proc_name: str, patterns: list[str]) -> bool:
    pl = proc_name.lower()
    pl_stem = pl[:-4] if pl.endswith(".exe") else pl
    for pat in patterns:
        t = pat.strip().lower()
        if not t:
            continue
        t_stem = t[:-4] if t.endswith(".exe") else t
        if pl == t or pl_stem == t_stem:
            return True
    return False


def _list_basic_processes_fast() -> dict[int, dict[str, Any]]:
    """Enumerate (pid, ppid, name) in one Win32 Toolhelp32 call instead of O(N^2) psutil per-process queries."""
    if sys.platform == "win32":
        TH32CS_SNAPPROCESS = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wt.DWORD),
                ("cntUsage", wt.DWORD),
                ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", wt.LONG),
                ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260),
            ]

        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
            k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
            k32.Process32FirstW.restype = wt.BOOL
            k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
            k32.Process32NextW.restype = wt.BOOL
            k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
            k32.CloseHandle.argtypes = [wt.HANDLE]
            snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
            if snap and snap != INVALID_HANDLE_VALUE:
                out: dict[int, dict[str, Any]] = {}
                try:
                    pe = PROCESSENTRY32W()
                    pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
                    if k32.Process32FirstW(snap, ctypes.byref(pe)):
                        while True:
                            pid = int(pe.th32ProcessID)
                            out[pid] = {
                                "pid": pid,
                                "ppid": int(pe.th32ParentProcessID),
                                "name": str(pe.szExeFile),
                                "exe": "",
                                "rss_mb": 0.0,
                                "create_time": 0.0,
                            }
                            if not k32.Process32NextW(snap, ctypes.byref(pe)):
                                break
                finally:
                    k32.CloseHandle(snap)
                if out:
                    return out
        except Exception:
            pass

    all_procs: dict[int, dict[str, Any]] = {}
    for p in psutil.process_iter(["pid", "ppid", "name"]):
        try:
            info = p.info
            pid = int(info["pid"])
            all_procs[pid] = {
                "pid": pid,
                "ppid": info.get("ppid"),
                "name": info.get("name") or "",
                "exe": "",
                "rss_mb": 0.0,
                "create_time": 0.0,
            }
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return all_procs


class ProcessCollector:
    """Fast Toolhelp32 + psutil process and TCP socket collector with PID detail & PEB env caching."""

    def __init__(self) -> None:
        # Cache PEB proxy env by (pid, create_time) so we don't re-read memory every 2s
        self._peb_cache: dict[tuple[int, float], dict[str, str]] = {}
        # Cache immutable (exe, create_time) by (pid, name) for matched app processes
        self._static_proc_cache: dict[tuple[int, str], tuple[str, float]] = {}

    def _enrich_matched_proc(self, pinfo: dict[str, Any]) -> None:
        pid = int(pinfo["pid"])
        name = str(pinfo.get("name") or "")
        static_key = (pid, name)
        try:
            proc = psutil.Process(pid)
            cached = self._static_proc_cache.get(static_key)
            if cached is None:
                try:
                    exe = proc.exe() or ""
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                    exe = ""
                try:
                    ctime = float(proc.create_time() or 0.0)
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                    ctime = 0.0
                self._static_proc_cache[static_key] = (exe, ctime)
            else:
                exe, ctime = cached
            try:
                mem = proc.memory_info()
                rss_mb = round(mem.rss / (1024 * 1024), 1) if mem else 0.0
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                rss_mb = 0.0
            pinfo["exe"] = exe
            pinfo["create_time"] = ctime
            pinfo["rss_mb"] = rss_mb
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            pass

    def collect(self, config: MonitorConfig) -> dict[str, Any]:
        now = time.time()
        all_procs = _list_basic_processes_fast()

        # Single system-wide TCP connection snapshot (with per-PID fallback for non-root macOS)
        conns_by_pid: dict[int, list[dict[str, Any]]] = {}
        listen_by_pid: dict[int, list[dict[str, Any]]] = {}
        all_listening_ports: dict[int, list[dict[str, Any]]] = {}

        def _record_conn(pid: int, c: Any) -> None:
            laddr = c.laddr.ip if c.laddr else ""
            lport = c.laddr.port if c.laddr else 0
            raddr = c.raddr.ip if c.raddr else ""
            rport = c.raddr.port if c.raddr else 0
            status = c.status or ""
            if status == psutil.CONN_LISTEN:
                item = {"ip": laddr, "port": lport, "pid": pid}
                listen_by_pid.setdefault(pid, []).append(item)
                all_listening_ports.setdefault(lport, []).append(
                    {"ip": laddr, "port": lport, "pid": pid, "process_name": all_procs.get(pid, {}).get("name", "")}
                )
            else:
                conns_by_pid.setdefault(pid, []).append(
                    {
                        "pid": pid,
                        "process_name": all_procs.get(pid, {}).get("name", ""),
                        "local_addr": laddr,
                        "local_port": lport,
                        "remote_addr": raddr,
                        "remote_port": rport,
                        "status": status,
                        "is_loopback": _is_loopback(raddr),
                    }
                )

        try:
            for c in psutil.net_connections(kind="tcp"):
                if c.pid:
                    _record_conn(c.pid, c)
        except (psutil.AccessDenied, PermissionError, OSError):
            # macOS non-root cannot call global net_connections; inspect matched target & proxy PIDs directly
            target_patterns = [p for t in config.apps for p in t.process_names] + [
                p for d in config.proxy_daemons for p in d.process_names
            ]
            for pid, pinfo in all_procs.items():
                if not _match_process_name(pinfo["name"], target_patterns):
                    continue
                try:
                    for c in psutil.Process(pid).net_connections(kind="tcp"):
                        _record_conn(pid, c)
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                    continue
        except Exception:
            pass

        # Prune stale PID caches
        alive_pids = set(all_procs.keys())
        for k in list(self._static_proc_cache.keys()):
            if k[0] not in alive_pids or all_procs[k[0]]["name"] != k[1]:
                self._static_proc_cache.pop(k, None)
        for k in list(self._peb_cache.keys()):
            if k[0] not in alive_pids:
                self._peb_cache.pop(k, None)

        apps_out: list[dict[str, Any]] = []
        enable_peb = bool(config.privacy.enable_peb_env_scan)
        for target in config.apps:
            apps_out.append(self._collect_app(target, all_procs, conns_by_pid, listen_by_pid, enable_peb=enable_peb))

        proxies_out: list[dict[str, Any]] = []
        for daemon in config.proxy_daemons:
            proxies_out.append(self._collect_proxy_daemon(daemon, all_procs, listen_by_pid))

        return {
            "ts": now,
            "apps": apps_out,
            "proxy_daemons": proxies_out,
            "listening_ports_index": {str(k): v for k, v in all_listening_ports.items() if k in (7890, 7891, 7892, 7897, 9090, 9097, 1080, 10808, 10809, 6743)},
        }

    def _get_peb_env(self, pid: int, create_time: float) -> dict[str, str]:
        key = (pid, create_time)
        if key not in self._peb_cache:
            self._peb_cache[key] = _read_process_proxy_env_windows(pid)
        return self._peb_cache[key]

    def _collect_app(
        self,
        target: AppTargetConfig,
        all_procs: dict[int, dict[str, Any]],
        conns_by_pid: dict[int, list[dict[str, Any]]],
        listen_by_pid: dict[int, list[dict[str, Any]]],
        enable_peb: bool = True,
    ) -> dict[str, Any]:
        matched_procs: list[dict[str, Any]] = []
        listening_ports: list[dict[str, Any]] = []
        connections: list[dict[str, Any]] = []
        merged_proxy_env: dict[str, str] = {}

        for pid, pinfo in all_procs.items():
            if not _match_process_name(pinfo["name"], target.process_names):
                continue
            self._enrich_matched_proc(pinfo)
            p_env = self._get_peb_env(pid, pinfo["create_time"]) if enable_peb else {}
            for k, v in p_env.items():
                merged_proxy_env.setdefault(k, v)

            p_listens = listen_by_pid.get(pid, [])
            p_conns = conns_by_pid.get(pid, [])
            for litem in p_listens:
                listening_ports.append({**litem, "process_name": pinfo["name"]})
            for citem in p_conns:
                connections.append({**citem, "app_id": target.id, "app_name": target.name})

            matched_procs.append(
                {
                    "pid": pid,
                    "ppid": pinfo["ppid"],
                    "name": pinfo["name"],
                    "exe": pinfo["exe"],
                    "rss_mb": pinfo["rss_mb"],
                    "create_time": pinfo["create_time"],
                    "proxy_env": p_env,
                    "conn_count": len(p_conns),
                    "listen_ports": sorted({x["port"] for x in p_listens}),
                }
            )

        # Sort connections: external ESTABLISHED first, then loopback
        connections.sort(key=lambda c: (c["is_loopback"], c["status"] != "ESTABLISHED", c["remote_addr"], c["remote_port"]))
        unique_listen = sorted({(x["ip"], x["port"], x["process_name"], x["pid"]) for x in listening_ports})

        return {
            "id": target.id,
            "name": target.name,
            "category": target.category,
            "color": target.color,
            "support_level": target.support_level,
            "msix_package": target.msix_package,
            "running": len(matched_procs) > 0,
            "process_count": len(matched_procs),
            "total_rss_mb": round(sum(p["rss_mb"] for p in matched_procs), 1),
            "proxy_env": merged_proxy_env,
            "listening_ports": [
                {"ip": ip, "port": port, "process_name": pn, "pid": pid}
                for ip, port, pn, pid in unique_listen
            ],
            "external_conn_count": sum(1 for c in connections if not c["is_loopback"] and c["remote_addr"]),
            "loopback_conn_count": sum(1 for c in connections if c["is_loopback"] and c["remote_addr"]),
            "connections": connections[:150],
            "processes": sorted(matched_procs, key=lambda x: x["rss_mb"], reverse=True)[:30],
        }

    def _collect_proxy_daemon(
        self,
        daemon: ProxyDaemonConfig,
        all_procs: dict[int, dict[str, Any]],
        listen_by_pid: dict[int, list[dict[str, Any]]],
    ) -> dict[str, Any]:
        pids: list[int] = []
        proc_names: list[str] = []
        ports: list[dict[str, Any]] = []
        for pid, pinfo in all_procs.items():
            if not _match_process_name(pinfo["name"], daemon.process_names):
                continue
            pids.append(pid)
            proc_names.append(pinfo["name"])
            for litem in listen_by_pid.get(pid, []):
                ports.append({**litem, "process_name": pinfo["name"]})

        # Deduplicate ports, prioritize default/proxy ports
        seen = set()
        uniq_ports = []
        for item in sorted(ports, key=lambda x: (x["port"] not in daemon.default_ports, x["port"])):
            k = (item["ip"], item["port"])
            if k in seen:
                continue
            seen.add(k)
            uniq_ports.append(item)

        proxy_ports = [
            p["port"]
            for p in uniq_ports
            if p["port"] in daemon.default_ports or p["port"] in (7890, 7891, 7897, 10808, 10809, 1080)
        ]

        return {
            "name": daemon.name,
            "running": len(pids) > 0,
            "pids": pids,
            "process_names": sorted(set(proc_names)),
            "listening_ports": uniq_ports,
            "proxy_ports": sorted(set(proxy_ports)),
        }
