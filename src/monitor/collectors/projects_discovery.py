"""Read-only local project discovery (Codex, Antigravity, optional scan roots), Git & tech-stack analysis."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import datetime
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

from ..config import MonitorConfig, expand_path
from ..db import BEIJING_TZ, MonitorDB
from ..privacy import redact_proxy_url
from ..project_exporter import format_single_project_markdown

SKIP_DIR_NAMES = {
    ".git",
    ".svn",
    ".hg",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    "dist",
    "build",
    "target",
    "out",
    ".next",
    ".nuxt",
    ".godot",
    ".import",
    ".idea",
    ".vscode",
    "bin",
    "obj",
    "pkg",
    "vendor",
    "site-packages",
}

PROJECT_MARKER_FILES = (
    ".git",
    "pyproject.toml",
    "setup.py",
    "requirements.txt",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "project.godot",
    "CMakeLists.txt",
    "Makefile",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "Dockerfile",
)


def _hidden_startupinfo() -> Any:
    if sys.platform != "win32":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return si


def clean_display_path(raw: str) -> str:
    """Convert extended Windows paths (\\\\?\\F:\\...) or file:/// URIs into a clean readable path."""
    s = (raw or "").strip()
    if not s:
        return ""
    if s.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(s)
        path_part = urllib.parse.unquote(parsed.path or "")
        # file:///d%3A/workspace/demo -> /d:/workspace/demo -> d:/workspace/demo
        if sys.platform == "win32" and re.match(r"^/[a-zA-Z]:", path_part):
            path_part = path_part[1:]
        s = path_part
    if s.startswith("\\\\?\\UNC\\"):
        s = "\\\\" + s[8:]
    elif s.startswith("\\\\?\\"):
        s = s[4:]
    s = s.replace("/", os.sep) if sys.platform == "win32" else s
    if sys.platform == "win32" and len(s) >= 2 and s[1] == ":":
        s = s[0].upper() + s[1:]
    # Strip trailing slash unless drive root like F:\
    if len(s) > 3:
        s = s.rstrip("\\/")
    return s


def normalize_workspace_path(raw: str) -> str:
    """Return a canonical dedup key for a workspace path across Codex, Antigravity, and local filesystem."""
    cleaned = clean_display_path(raw)
    if not cleaned:
        return ""
    norm = os.path.normpath(cleaned)
    return norm.lower() if sys.platform == "win32" else norm


def is_noise_workspace_path(raw: str) -> bool:
    """Filter out obvious non-project paths (home root, temp dirs, one-off Codex debug folders)."""
    cleaned = clean_display_path(raw)
    if not cleaned:
        return True
    norm = normalize_workspace_path(cleaned)
    if norm in ("outside-of-project", ".", "/"):
        return True
    try:
        home_norm = normalize_workspace_path(str(Path.home()))
        if norm == home_norm:
            return True
        for non_proj in (
            os.path.join(home_norm, "desktop"),
            os.path.join(home_norm, "downloads"),
            os.path.join(home_norm, "documents"),
            os.path.join(home_norm, "documents", "codex"),
        ):
            if norm == non_proj or norm.startswith(os.path.join(home_norm, "documents", "codex") + os.sep):
                return True
        tmp_env = os.environ.get("TEMP") or os.environ.get("TMP")
        if tmp_env and norm.startswith(normalize_workspace_path(tmp_env)):
            return True
    except Exception:
        pass
    low = norm.lower()
    if "\\windows\\system32" in low or "\\appdata\\local\\temp" in low or "\\_verify_tmp" in low:
        return True
    return False


def ts_to_ym(ts: Optional[float]) -> str:
    if not ts or ts <= 0:
        return ""
    try:
        return datetime.datetime.fromtimestamp(float(ts), tz=BEIJING_TZ).strftime("%Y-%m")
    except Exception:
        return ""


def _parse_any_ts(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        # Convert milliseconds to seconds if clearly ms
        if v > 1e12:
            v = v / 1000.0
        return v if v > 86400 else None
    s = str(val).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # Truncate >6 fractional digits (e.g. .1700681+00:00 from Go/SQLite)
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def detect_tech_stack(dir_path: Path) -> list[str]:
    """Read-only detection of primary languages and frameworks from local project manifests."""
    if not dir_path.exists() or not dir_path.is_dir():
        return []
    tags: list[str] = []

    def add(tag: str) -> None:
        if tag not in tags:
            tags.append(tag)

    # Python
    py_manifest = ""
    for fn in ("pyproject.toml", "requirements.txt", "setup.py"):
        f = dir_path / fn
        if f.exists() and f.is_file():
            add("Python")
            try:
                py_manifest += "\n" + f.read_text(encoding="utf-8", errors="ignore")[:8192].lower()
            except OSError:
                pass
    if py_manifest:
        for needle, label in (
            ("fastapi", "FastAPI"),
            ("django", "Django"),
            ("flask", "Flask"),
            ("torch", "PyTorch"),
            ("tensorflow", "TensorFlow"),
            ("transformers", "Transformers"),
            ("vllm", "vLLM"),
            ("langchain", "LangChain"),
            ("pydantic", "Pydantic"),
            ("uvicorn", "Uvicorn"),
            ("pytest", "Pytest"),
            ("pyinstaller", "PyInstaller"),
            ("numpy", "NumPy"),
            ("pandas", "Pandas"),
            ("streamlit", "Streamlit"),
        ):
            if needle in py_manifest:
                add(label)

    # Node / JS / TS
    pkg_json = dir_path / "package.json"
    if pkg_json.exists() and pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8", errors="ignore")[:16384])
            deps = {}
            if isinstance(pkg, dict):
                deps.update(pkg.get("dependencies") or {})
                deps.update(pkg.get("devDependencies") or {})
            dep_keys = {k.lower() for k in deps.keys()}
            if "typescript" in dep_keys or (dir_path / "tsconfig.json").exists():
                add("TypeScript")
            else:
                add("JavaScript")
            for needle, label in (
                ("react", "React"),
                ("next", "Next.js"),
                ("vue", "Vue"),
                ("nuxt", "Nuxt"),
                ("svelte", "Svelte"),
                ("vite", "Vite"),
                ("electron", "Electron"),
                ("tailwindcss", "Tailwind CSS"),
                ("express", "Express"),
            ):
                if needle in dep_keys:
                    add(label)
        except Exception:
            add("JavaScript")

    # Other ecosystems
    if (dir_path / "project.godot").exists():
        add("Godot")
        add("GDScript")
    if (dir_path / "Cargo.toml").exists():
        add("Rust")
    if (dir_path / "go.mod").exists():
        add("Go")
    if (dir_path / "CMakeLists.txt").exists():
        add("C/C++")
        add("CMake")
    if (dir_path / "pom.xml").exists() or (dir_path / "build.gradle").exists() or (dir_path / "build.gradle.kts").exists():
        add("Java")
    if (dir_path / "Dockerfile").exists() or (dir_path / "docker-compose.yml").exists():
        add("Docker")
    if list(dir_path.glob("*.sln")) or list(dir_path.glob("*.csproj")):
        add("C# / .NET")

    # Quick SQLite / Web / CUDA hints if still sparse
    if not tags:
        ext_map = {
            ".py": "Python",
            ".ipynb": "Jupyter / Python",
            ".ts": "TypeScript",
            ".tsx": "TypeScript",
            ".js": "JavaScript",
            ".cpp": "C++",
            ".cc": "C++",
            ".c": "C",
            ".cu": "CUDA",
            ".rs": "Rust",
            ".go": "Go",
            ".java": "Java",
            ".gd": "GDScript",
            ".cs": "C#",
            ".html": "HTML/CSS",
        }
        try:
            for item in list(dir_path.iterdir())[:40]:
                if item.is_file() and item.suffix.lower() in ext_map:
                    add(ext_map[item.suffix.lower()])
                elif item.is_dir() and item.name in ("src", "app", "scripts") and len(tags) < 4:
                    for sub in list(item.iterdir())[:25]:
                        if sub.is_file() and sub.suffix.lower() in ext_map:
                            add(ext_map[sub.suffix.lower()])
        except OSError:
            pass

    return tags[:8]


def _run_git(dir_path: Path, args: list[str], timeout_sec: float = 2.5) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(dir_path), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            startupinfo=_hidden_startupinfo(),
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return None


def _read_git_head_and_remote_fast(dir_path: Path) -> tuple[str, str]:
    """Read branch name and origin URL directly from .git/HEAD and .git/config with zero subprocess."""
    git_dir = dir_path / ".git"
    if git_dir.is_file():
        # Worktree/submodule pointer: "gitdir: ..."
        try:
            txt = git_dir.read_text(encoding="utf-8", errors="ignore").strip()
            if txt.lower().startswith("gitdir:"):
                target = txt.split(":", 1)[1].strip()
                git_dir = (dir_path / target).resolve()
        except OSError:
            return "", ""
    if not git_dir.is_dir():
        return "", ""

    branch = ""
    try:
        head_txt = (git_dir / "HEAD").read_text(encoding="utf-8", errors="ignore").strip()
        if head_txt.startswith("ref:"):
            ref = head_txt.split(":", 1)[1].strip()
            branch = ref.split("/")[-1]
        elif head_txt:
            branch = head_txt[:8]
    except OSError:
        pass

    remote_raw = ""
    try:
        cfg_txt = (git_dir / "config").read_text(encoding="utf-8", errors="ignore")
        in_origin = False
        for ln in cfg_txt.splitlines():
            s = ln.strip()
            if s.startswith("["):
                in_origin = s.lower() == '[remote "origin"]'
                continue
            if in_origin and s.lower().startswith("url"):
                parts = s.split("=", 1)
                if len(parts) == 2:
                    remote_raw = parts[1].strip()
                    break
    except OSError:
        pass

    return branch, remote_raw


def inspect_git_fast(dir_path: Path) -> dict[str, Any]:
    """Zero-subprocess Git inspection for candidate lists (~0.2ms per repo)."""
    empty = {
        "is_git": False,
        "branch": "",
        "commit_count": 0,
        "first_commit_ts": None,
        "last_commit_ts": None,
        "remote_url": "",
        "recent_commits": [],
    }
    if not dir_path.exists() or not (dir_path / ".git").exists():
        return empty
    branch, remote_raw = _read_git_head_and_remote_fast(dir_path)
    remote_url = redact_proxy_url(remote_raw) if remote_raw else ""
    m_ssh = re.match(r"^git@([^:]+):(.+?)(?:\.git)?$", remote_url)
    if m_ssh:
        remote_url = f"https://{m_ssh.group(1)}/{m_ssh.group(2)}"
    elif remote_url.endswith(".git") and remote_url.startswith(("http://", "https://")):
        remote_url = remote_url[:-4]

    last_ts: Optional[float] = None
    first_ts: Optional[float] = None
    try:
        git_dir = dir_path / ".git"
        if git_dir.is_dir():
            log_head = git_dir / "logs" / "HEAD"
            if log_head.exists():
                lines = log_head.read_text(encoding="utf-8", errors="ignore").splitlines()
                if lines:
                    m_first = re.search(r">\s+(\d{9,11})\s+[+-]\d{4}\t", lines[0])
                    m_last = re.search(r">\s+(\d{9,11})\s+[+-]\d{4}\t", lines[-1])
                    if m_first:
                        first_ts = float(m_first.group(1))
                    if m_last:
                        last_ts = float(m_last.group(1))
            if last_ts is None:
                idx = git_dir / "index"
                if idx.exists():
                    last_ts = idx.stat().st_mtime
    except OSError:
        pass

    return {
        "is_git": True,
        "branch": branch,
        "commit_count": 0,
        "first_commit_ts": first_ts,
        "last_commit_ts": last_ts,
        "remote_url": remote_url,
        "recent_commits": [],
    }


def inspect_git_repo(dir_path: Path, timeout_sec: float = 5.0) -> dict[str, Any]:
    """Read-only Git statistics for a workspace directory without ever flashing a console."""
    empty = {
        "is_git": False,
        "branch": "",
        "commit_count": 0,
        "first_commit_ts": None,
        "last_commit_ts": None,
        "remote_url": "",
        "recent_commits": [],
    }
    if not dir_path.exists() or not (dir_path / ".git").exists():
        return empty

    branch, remote_raw = _read_git_head_and_remote_fast(dir_path)
    count_str = _run_git(dir_path, ["rev-list", "--count", "HEAD"], timeout_sec)
    commit_count = int(count_str) if (count_str and count_str.isdigit()) else 0

    recent_commits: list[dict[str, Any]] = []
    last_ts: Optional[float] = None
    first_ts: Optional[float] = None
    if commit_count > 0:
        log_out = _run_git(dir_path, ["log", "-n", "5", "--format=%h%x1f%ct%x1f%s"], timeout_sec) or ""
        for line in log_out.splitlines():
            parts = line.split("\x1f")
            if len(parts) >= 3:
                cts = _parse_any_ts(int(parts[1])) if parts[1].isdigit() else None
                if last_ts is None and cts is not None:
                    last_ts = cts
                recent_commits.append(
                    {
                        "hash": parts[0],
                        "ts": cts,
                        "subject": parts[2][:120],
                    }
                )
        if commit_count <= 5 and recent_commits:
            first_ts = recent_commits[-1].get("ts")
        elif commit_count <= 500:
            first_out = _run_git(dir_path, ["log", "--reverse", "-n", "1", "--format=%ct"], timeout_sec)
            if first_out and first_out.splitlines() and first_out.splitlines()[0].isdigit():
                first_ts = float(first_out.splitlines()[0])
        else:
            # Avoid walking huge upstream repos (>500 commits); read local reflog start instead
            fast_meta = inspect_git_fast(dir_path)
            first_ts = fast_meta.get("first_commit_ts")

    remote_url = redact_proxy_url(remote_raw) if remote_raw else ""
    m_ssh = re.match(r"^git@([^:]+):(.+?)(?:\.git)?$", remote_url)
    if m_ssh:
        remote_url = f"https://{m_ssh.group(1)}/{m_ssh.group(2)}"
    elif remote_url.endswith(".git") and remote_url.startswith(("http://", "https://")):
        remote_url = remote_url[:-4]

    return {
        "is_git": True,
        "branch": branch,
        "commit_count": commit_count,
        "first_commit_ts": first_ts,
        "last_commit_ts": last_ts,
        "remote_url": remote_url,
        "recent_commits": recent_commits,
    }


def _discover_codex_workspaces(config: MonitorConfig) -> dict[str, dict[str, Any]]:
    codex_home = expand_path(config.tokens.codex_home)
    db_file = codex_home / "state_5.sqlite"
    found: dict[str, dict[str, Any]] = {}
    if not db_file.exists():
        return found
    try:
        uri_path = urllib.parse.quote(db_file.resolve().as_posix(), safe="/:")
        conn = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True, timeout=2.0)
        try:
            # Explicit Codex projects table (if populated)
            try:
                for pname, rpath in conn.execute(
                    "SELECT p.name, pr.path FROM projects p JOIN project_roots pr ON p.id = pr.project_id"
                ):
                    norm = normalize_workspace_path(str(rpath or ""))
                    if not norm:
                        continue
                    rec = found.setdefault(
                        norm,
                        {
                            "norm_path": norm,
                            "path": clean_display_path(str(rpath)),
                            "suggested_name": str(pname or "").strip(),
                            "sources": set(),
                            "session_ids": set(),
                            "first_ts": None,
                            "last_ts": None,
                            "recent_titles": [],
                        },
                    )
                    rec["sources"].add("codex")
                    if pname and not rec["suggested_name"]:
                        rec["suggested_name"] = str(pname).strip()
            except sqlite3.OperationalError:
                pass

            # Threads grouped by cwd
            rows = conn.execute(
                "SELECT id, cwd, title, created_at, updated_at FROM threads ORDER BY updated_at DESC"
            ).fetchall()
            for tid, cwd, title, c_at, u_at in rows:
                norm = normalize_workspace_path(str(cwd or ""))
                if not norm:
                    continue
                rec = found.setdefault(
                    norm,
                    {
                        "norm_path": norm,
                        "path": clean_display_path(str(cwd)),
                        "suggested_name": "",
                        "sources": set(),
                        "session_ids": set(),
                        "first_ts": None,
                        "last_ts": None,
                        "recent_titles": [],
                    },
                )
                rec["sources"].add("codex")
                if tid:
                    rec["session_ids"].add(str(tid))
                ct = _parse_any_ts(c_at)
                ut = _parse_any_ts(u_at) or ct
                if ct and (rec["first_ts"] is None or ct < rec["first_ts"]):
                    rec["first_ts"] = ct
                if ut and (rec["last_ts"] is None or ut > rec["last_ts"]):
                    rec["last_ts"] = ut
                tclean = str(title or "").strip()
                if tclean and len(rec["recent_titles"]) < 6 and tclean not in rec["recent_titles"]:
                    rec["recent_titles"].append(tclean[:90])
        finally:
            conn.close()
    except Exception:
        pass
    return found


def _discover_antigravity_workspaces(config: MonitorConfig) -> dict[str, dict[str, Any]]:
    agy_home = expand_path(config.tokens.antigravity_home)
    db_file = agy_home / "conversation_summaries.db"
    found: dict[str, dict[str, Any]] = {}
    if not db_file.exists():
        return found
    try:
        uri_path = urllib.parse.quote(db_file.resolve().as_posix(), safe="/:")
        conn = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT conversation_id, title, last_modified_time, workspace_uris FROM conversation_summaries ORDER BY last_modified_time DESC"
            ).fetchall()
            for cid, title, lm_time, ws_raw in rows:
                uris: list[str] = []
                ws_str = str(ws_raw or "").strip()
                if ws_str.startswith("["):
                    try:
                        parsed = json.loads(ws_str)
                        if isinstance(parsed, list):
                            uris = [str(u) for u in parsed if u]
                    except Exception:
                        pass
                elif ws_str:
                    uris = [ws_str]
                ts = _parse_any_ts(lm_time)
                for u in uris:
                    norm = normalize_workspace_path(u)
                    if not norm:
                        continue
                    rec = found.setdefault(
                        norm,
                        {
                            "norm_path": norm,
                            "path": clean_display_path(u),
                            "suggested_name": "",
                            "sources": set(),
                            "session_ids": set(),
                            "first_ts": None,
                            "last_ts": None,
                            "recent_titles": [],
                        },
                    )
                    rec["sources"].add("antigravity")
                    if cid:
                        rec["session_ids"].add(str(cid))
                    if ts and (rec["first_ts"] is None or ts < rec["first_ts"]):
                        rec["first_ts"] = ts
                    if ts and (rec["last_ts"] is None or ts > rec["last_ts"]):
                        rec["last_ts"] = ts
                    tclean = str(title or "").strip()
                    if tclean and len(rec["recent_titles"]) < 6 and tclean not in rec["recent_titles"]:
                        rec["recent_titles"].append(tclean[:90])
        finally:
            conn.close()
    except Exception:
        pass
    return found


def _has_project_marker(d: Path) -> bool:
    for m in PROJECT_MARKER_FILES:
        if (d / m).exists():
            return True
    try:
        for item in d.iterdir():
            if item.is_file() and item.suffix.lower() in (".sln", ".csproj"):
                return True
    except OSError:
        pass
    return False


def _scan_local_roots(scan_roots: list[str], max_depth: int = 3, max_found: int = 120) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    if not scan_roots:
        return found

    def _walk(cur: Path, depth: int) -> None:
        if len(found) >= max_found or depth > max_depth:
            return
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for entry in entries:
            if len(found) >= max_found:
                return
            if not entry.is_dir():
                continue
            low_name = entry.name.lower()
            if low_name in SKIP_DIR_NAMES or entry.name.startswith("."):
                continue
            if _has_project_marker(entry):
                norm = normalize_workspace_path(str(entry))
                if norm and norm not in found:
                    try:
                        mtime = entry.stat().st_mtime
                    except OSError:
                        mtime = None
                    found[norm] = {
                        "norm_path": norm,
                        "path": clean_display_path(str(entry)),
                        "suggested_name": entry.name,
                        "sources": {"local_scan"},
                        "session_ids": set(),
                        "first_ts": mtime,
                        "last_ts": mtime,
                        "recent_titles": [],
                    }
                # Stop recursing into discovered project directory
                continue
            if depth < max_depth:
                _walk(entry, depth + 1)

    for raw_root in scan_roots:
        r = expand_path(str(raw_root or "").strip())
        if not r.exists() or not r.is_dir():
            continue
        if _has_project_marker(r):
            norm = normalize_workspace_path(str(r))
            if norm and norm not in found:
                found[norm] = {
                    "norm_path": norm,
                    "path": clean_display_path(str(r)),
                    "suggested_name": r.name,
                    "sources": {"local_scan"},
                    "session_ids": set(),
                    "first_ts": None,
                    "last_ts": None,
                    "recent_titles": [],
                }
        else:
            _walk(r, 1)
    return found


class ProjectTrackerService:
    """Combines permanent SQLite project records with cached local Git / AI session / root discovery."""

    CACHE_TTL_SEC = 120.0

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._discovery_ts: float = 0.0
        self._discovery_key: tuple[Any, ...] = ()
        self._workspaces: dict[str, dict[str, Any]] = {}
        self._dir_meta_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def invalidate_cache(self) -> None:
        with self._lock:
            self._discovery_ts = 0.0
            self._dir_meta_cache.clear()

    def _inspect_dir_cached(self, display_path: str, force: bool = False, full_git: bool = False) -> dict[str, Any]:
        norm = normalize_workspace_path(display_path)
        cache_key = f"{norm}|{'full' if full_git else 'fast'}"
        now = time.time()
        with self._lock:
            cached = self._dir_meta_cache.get(cache_key)
            if not force and cached and (now - cached[0]) < self.CACHE_TTL_SEC:
                return cached[1]
            # Reuse full_git result when fast is requested
            if not full_git and not force:
                full_cached = self._dir_meta_cache.get(f"{norm}|full")
                if full_cached and (now - full_cached[0]) < self.CACHE_TTL_SEC:
                    return full_cached[1]
        p = Path(display_path)
        exists = p.exists() and p.is_dir()
        if exists:
            git_info = inspect_git_repo(p) if full_git else inspect_git_fast(p)
        else:
            git_info = {
                "is_git": False,
                "branch": "",
                "commit_count": 0,
                "first_commit_ts": None,
                "last_commit_ts": None,
                "remote_url": "",
                "recent_commits": [],
            }
        meta = {
            "exists": exists,
            "tech_stack": detect_tech_stack(p) if exists else [],
            "git": git_info,
        }
        with self._lock:
            self._dir_meta_cache[cache_key] = (now, meta)
        return meta

    def _get_discovered_workspaces(self, config: MonitorConfig, force: bool = False) -> dict[str, dict[str, Any]]:
        key = (
            config.tokens.codex_home,
            config.tokens.antigravity_home,
            tuple(config.projects.scan_roots),
            config.projects.max_scan_depth,
        )
        now = time.time()
        with self._lock:
            if not force and self._workspaces and self._discovery_key == key and (now - self._discovery_ts) < self.CACHE_TTL_SEC:
                return self._workspaces

        merged: dict[str, dict[str, Any]] = {}
        for src_map in (
            _discover_codex_workspaces(config),
            _discover_antigravity_workspaces(config),
            _scan_local_roots(config.projects.scan_roots, max_depth=config.projects.max_scan_depth),
        ):
            for norm, item in src_map.items():
                rec = merged.get(norm)
                if rec is None:
                    merged[norm] = {
                        "norm_path": norm,
                        "path": item["path"],
                        "suggested_name": item.get("suggested_name") or Path(item["path"]).name or item["path"],
                        "sources": set(item.get("sources") or set()),
                        "session_ids": set(item.get("session_ids") or set()),
                        "first_ts": item.get("first_ts"),
                        "last_ts": item.get("last_ts"),
                        "recent_titles": list(item.get("recent_titles") or []),
                    }
                else:
                    rec["sources"].update(item.get("sources") or set())
                    rec["session_ids"].update(item.get("session_ids") or set())
                    if item.get("suggested_name") and not rec.get("suggested_name"):
                        rec["suggested_name"] = item["suggested_name"]
                    if item.get("first_ts") and (rec["first_ts"] is None or item["first_ts"] < rec["first_ts"]):
                        rec["first_ts"] = item["first_ts"]
                    if item.get("last_ts") and (rec["last_ts"] is None or item["last_ts"] > rec["last_ts"]):
                        rec["last_ts"] = item["last_ts"]
                    for t in item.get("recent_titles") or []:
                        if len(rec["recent_titles"]) < 8 and t not in rec["recent_titles"]:
                            rec["recent_titles"].append(t)

        with self._lock:
            self._workspaces = merged
            self._discovery_key = key
            self._discovery_ts = now
        return merged

    def get_overview_payload(
        self,
        config: MonitorConfig,
        db: MonitorDB,
        force_discover: bool = False,
    ) -> dict[str, Any]:
        now = time.time()
        active_window_sec = max(1, int(config.projects.active_window_days)) * 86400
        usd_to_cny = float(config.display.usd_to_cny_rate or 7.25)

        discovered = self._get_discovered_workspaces(config, force=force_discover)
        stored_projects = db.list_projects()
        ignored_rows = db.list_ignored_paths()
        ignored_norms = {r["norm_path"] for r in ignored_rows}

        bound_norms: set[str] = set()
        # Pre-warm formal projects' full Git metadata in parallel; candidates use instant zero-subprocess Git inspection
        norm_roots = [normalize_workspace_path(str(expand_path(r))) for r in config.projects.scan_roots if str(r or "").strip()]
        formal_paths: list[str] = []
        seen_formal: set[str] = set()
        for proj in stored_projects:
            for x in proj.get("workspace_paths") or []:
                cp = clean_display_path(x)
                np = normalize_workspace_path(cp)
                if cp and np and np not in seen_formal:
                    seen_formal.add(np)
                    formal_paths.append(cp)
        if len(formal_paths) > 1:
            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(lambda p: self._inspect_dir_cached(p, force=force_discover, full_git=True), formal_paths))

        enriched_projects: list[dict[str, Any]] = []

        for proj in stored_projects:
            p = dict(proj)
            ws_paths = [clean_display_path(x) for x in p.get("workspace_paths") or [] if clean_display_path(x)]
            p["workspace_paths"] = ws_paths

            matched_sessions: set[str] = set()
            matched_sources: set[str] = set()
            git_commit_total = 0
            git_first_ts: Optional[float] = None
            git_last_ts: Optional[float] = None
            git_branch = ""
            git_remote = ""
            git_commits: list[dict[str, Any]] = []
            is_git_any = False
            detected_stack: list[str] = []
            ai_fallback_last_ts: Optional[float] = None
            ai_fallback_titles: list[str] = []
            path_exists_any = False

            for wp in ws_paths:
                norm = normalize_workspace_path(wp)
                if not norm:
                    continue
                bound_norms.add(norm)
                disc = discovered.get(norm)
                if disc:
                    matched_sessions.update(disc["session_ids"])
                    matched_sources.update(disc["sources"])
                    if disc["last_ts"] and (ai_fallback_last_ts is None or disc["last_ts"] > ai_fallback_last_ts):
                        ai_fallback_last_ts = disc["last_ts"]
                    for t in disc["recent_titles"]:
                        if len(ai_fallback_titles) < 8 and t not in ai_fallback_titles:
                            ai_fallback_titles.append(t)

                dmeta = self._inspect_dir_cached(wp, force=force_discover, full_git=True)
                if dmeta["exists"]:
                    path_exists_any = True
                for tag in dmeta["tech_stack"]:
                    if tag not in detected_stack:
                        detected_stack.append(tag)
                g = dmeta["git"]
                if g.get("is_git"):
                    is_git_any = True
                    git_commit_total += int(g.get("commit_count") or 0)
                    if g.get("branch") and not git_branch:
                        git_branch = g["branch"]
                    if g.get("remote_url") and not git_remote:
                        git_remote = g["remote_url"]
                    if g.get("first_commit_ts") and (git_first_ts is None or g["first_commit_ts"] < git_first_ts):
                        git_first_ts = g["first_commit_ts"]
                    if g.get("last_commit_ts") and (git_last_ts is None or g["last_commit_ts"] > git_last_ts):
                        git_last_ts = g["last_commit_ts"]
                    git_commits.extend(g.get("recent_commits") or [])

            git_commits.sort(key=lambda c: float(c.get("ts") or 0.0), reverse=True)
            ai_stats = db.get_token_stats_by_session_ids(matched_sessions, usd_to_cny=usd_to_cny)
            ai_stats["discovered_session_count"] = max(ai_stats["session_count"], len(matched_sessions))
            ai_stats["sources"] = sorted(matched_sources)
            ai_stats["fallback_titles"] = ai_fallback_titles

            activity_candidates = [x for x in (git_last_ts, ai_stats.get("last_ts"), ai_fallback_last_ts) if x]
            last_activity_ts = max(activity_candidates) if activity_candidates else None

            inactive_days: Optional[int] = None
            stale_active_hint = False
            if last_activity_ts is not None:
                inactive_days = max(0, int((now - last_activity_ts) // 86400))
                if p["status"] == "active" and (now - last_activity_ts) > active_window_sec:
                    stale_active_hint = True

            ms = p.get("milestones") or []
            ms_done = sum(1 for m in ms if m.get("done"))

            p["git"] = {
                "is_git": is_git_any,
                "branch": git_branch,
                "commit_count": git_commit_total,
                "first_commit_ts": git_first_ts,
                "last_commit_ts": git_last_ts,
                "remote_url": git_remote,
                "recent_commits": git_commits[:6],
            }
            p["ai_stats"] = ai_stats
            p["detected_tech_stack"] = detected_stack
            p["path_exists"] = path_exists_any if ws_paths else None
            p["last_activity_ts"] = last_activity_ts
            p["inactive_days"] = inactive_days
            p["stale_active_hint"] = stale_active_hint
            p["milestone_progress"] = {"done": ms_done, "total": len(ms)}
            p["resume_markdown"] = format_single_project_markdown(p)
            enriched_projects.append(p)

        # Build candidates (not yet adopted, not ignored, not noise unless explicitly inside user scan_roots)
        candidates: list[dict[str, Any]] = []
        for norm, disc in discovered.items():
            if norm in bound_norms or norm in ignored_norms:
                continue
            in_explicit_root = any(norm == nr or norm.startswith(nr + os.sep) for nr in norm_roots if nr)
            if not in_explicit_root and is_noise_workspace_path(disc["path"]):
                continue
            dmeta = self._inspect_dir_cached(disc["path"], force=force_discover, full_git=False)
            g = dmeta["git"]
            # Skip non-existent paths that have neither Git nor >1 AI sessions (reduces one-off typo noise)
            if not dmeta["exists"] and len(disc["session_ids"]) < 2:
                continue
            act_ts_vals = [x for x in (g.get("last_commit_ts"), disc.get("last_ts")) if x]
            first_ts_vals = [x for x in (g.get("first_commit_ts"), disc.get("first_ts")) if x]
            last_act = max(act_ts_vals) if act_ts_vals else None
            first_act = min(first_ts_vals) if first_ts_vals else None
            is_recent = bool(last_act and (now - last_act) <= active_window_sec)
            suggested_status = "active" if is_recent else "completed"
            candidates.append(
                {
                    "norm_path": norm,
                    "path": disc["path"],
                    "exists": dmeta["exists"],
                    "suggested_name": disc.get("suggested_name") or Path(disc["path"]).name or disc["path"],
                    "suggested_status": suggested_status,
                    "suggested_start_date": ts_to_ym(first_act),
                    "suggested_end_date": "" if suggested_status == "active" else ts_to_ym(last_act),
                    "sources": sorted(disc["sources"]),
                    "tech_stack": dmeta["tech_stack"],
                    "git": g,
                    "ai_session_count": len(disc["session_ids"]),
                    "recent_titles": disc.get("recent_titles") or [],
                    "last_activity_ts": last_act,
                }
            )

        candidates.sort(key=lambda c: (float(c.get("last_activity_ts") or 0.0), c.get("ai_session_count", 0)), reverse=True)

        counts = {
            "active": sum(1 for p in enriched_projects if p["status"] == "active"),
            "completed": sum(1 for p in enriched_projects if p["status"] == "completed"),
            "paused": sum(1 for p in enriched_projects if p["status"] == "paused"),
            "featured": sum(1 for p in enriched_projects if p["resume_featured"]),
            "candidates": len(candidates),
            "ignored": len(ignored_rows),
        }
        return {
            "projects": enriched_projects,
            "candidates": candidates[:80],
            "ignored_paths": ignored_rows,
            "scan_roots": list(config.projects.scan_roots),
            "active_window_days": config.projects.active_window_days,
            "counts": counts,
            "discovered_at": self._discovery_ts,
        }

    def get_active_brief(self, db: MonitorDB, limit: int = 4) -> dict[str, Any]:
        """Fast SQLite-only summary for Overview tab & WebSocket snapshot (zero filesystem/Git I/O)."""
        all_proj = db.list_projects()
        active = [p for p in all_proj if p["status"] == "active"]
        completed_count = sum(1 for p in all_proj if p["status"] in ("completed", "paused"))
        featured_count = sum(1 for p in all_proj if p["resume_featured"])
        brief_items = []
        for p in active[:limit]:
            ms = p.get("milestones") or []
            brief_items.append(
                {
                    "id": p["id"],
                    "name": p["name"],
                    "role": p["role"],
                    "category": p["category"],
                    "summary": p["summary"],
                    "start_date": p["start_date"],
                    "tech_stack": (p.get("tech_stack") or [])[:4],
                    "resume_featured": p["resume_featured"],
                    "milestone_done": sum(1 for m in ms if m.get("done")),
                    "milestone_total": len(ms),
                    "updated_at": p["updated_at"],
                }
            )
        return {
            "active_count": len(active),
            "completed_count": completed_count,
            "featured_count": featured_count,
            "total_count": len(all_proj),
            "active_items": brief_items,
        }
