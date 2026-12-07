"""Local privacy utilities: credential/log redaction, IP masking, and Windows DPAPI secret storage."""

from __future__ import annotations

import base64
import ctypes
import logging
import os
import re
import sys
from typing import Any

if sys.platform == "win32":
    import ctypes.wintypes as wt
else:
    wt = None  # type: ignore[assignment]

DPAPI_PREFIX = "dpapi:"

_RE_PROXY_CREDS = re.compile(r"([a-zA-Z0-9+.-]+://)([^/\s@]+)@")
_RE_WININET_CREDS = re.compile(r"((?:https?|socks\d?)=)([^;\s@]+)@", re.IGNORECASE)
_RE_OPENAI_KEY = re.compile(r"\bsk-[A-Za-z0-9_-]{10,}\b")
_RE_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_RE_KV_SECRET = re.compile(
    r"((?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret|password|authorization)\s*[=:]\s*['\"]?)([^\s,;'\"]+)",
    re.IGNORECASE,
)
_RE_WIN_USER_PATH = re.compile(r"([A-Za-z]:\\Users\\)([^\\/\s\"']+)", re.IGNORECASE)
_RE_POSIX_USER_PATH = re.compile(r"(/Users/|/home/)([^/\s\"']+)")


def redact_proxy_url(value: str) -> str:
    """Mask any user:pass@ credentials inside a proxy URL or WinINET ProxyServer string."""
    if not value:
        return value
    s = str(value)
    s = _RE_PROXY_CREDS.sub(r"\1***:***@", s)
    s = _RE_WININET_CREDS.sub(r"\1***:***@", s)
    return s


def mask_ip(ip: str) -> str:
    """Mask last segments of an IPv4 or IPv6 address for safe sharing / privacy mode."""
    if not ip:
        return ""
    s = ip.strip()
    if "." in s:
        parts = s.split(".")
        if len(parts) == 4:
            return f"{parts[0]}.{parts[1]}.*.*"
    if ":" in s:
        parts = s.split(":")
        head = ":".join(parts[:2])
        return f"{head}:*:*"
    return "***"


def redact_text(text: str) -> str:
    """Redact API keys, Bearer tokens, proxy passwords, and local Windows user profile names."""
    if not text:
        return ""
    s = str(text)
    s = redact_proxy_url(s)
    s = _RE_OPENAI_KEY.sub("sk-***REDACTED***", s)
    s = _RE_BEARER.sub(r"\1***REDACTED***", s)
    s = _RE_KV_SECRET.sub(r"\1***REDACTED***", s)
    s = _RE_WIN_USER_PATH.sub(r"\1<USER>", s)
    s = _RE_POSIX_USER_PATH.sub(r"\1<USER>", s)
    username = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if len(username) >= 3:
        # Also catch forward-slash Windows paths like C:/Users/alice
        s = re.sub(rf"([A-Za-z]:/Users/){re.escape(username)}", r"\1<USER>", s, flags=re.IGNORECASE)
    return s


def is_dpapi_encrypted(value: str) -> bool:
    return isinstance(value, str) and value.startswith(DPAPI_PREFIX)


if sys.platform == "win32":
    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]
else:
    _DATA_BLOB = None  # type: ignore[assignment,misc]


def dpapi_encrypt(plaintext: str) -> str:
    """Encrypt a secret string for the current Windows user via CryptProtectData."""
    if not plaintext:
        return ""
    if is_dpapi_encrypted(plaintext):
        return plaintext
    if sys.platform != "win32":
        # Non-Windows fallback (for unit tests on Linux/macOS if ever run)
        return DPAPI_PREFIX + "b64:" + base64.b64encode(plaintext.encode("utf-8")).decode("ascii")

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]

    raw = plaintext.encode("utf-8")
    buf = ctypes.create_string_buffer(raw, len(raw))
    blob_in = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()

    CRYPTPROTECT_UI_FORBIDDEN = 0x01
    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        "AI-Net-Token-Monitor",
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        raise OSError(f"CryptProtectData failed with winerror={ctypes.get_last_error()}")
    try:
        enc_bytes = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return DPAPI_PREFIX + base64.b64encode(enc_bytes).decode("ascii")
    finally:
        kernel32.LocalFree(blob_out.pbData)


def dpapi_decrypt(stored: str) -> str:
    """Decrypt a DPAPI-encrypted secret string; passes through legacy plaintext safely."""
    if not stored:
        return ""
    if not is_dpapi_encrypted(stored):
        return stored
    payload = stored[len(DPAPI_PREFIX) :]
    if payload.startswith("b64:"):
        return base64.b64decode(payload[4:]).decode("utf-8", errors="replace")
    if sys.platform != "win32":
        return ""

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]

    try:
        enc_bytes = base64.b64decode(payload)
    except Exception:
        return ""
    buf = ctypes.create_string_buffer(enc_bytes, len(enc_bytes))
    blob_in = _DATA_BLOB(len(enc_bytes), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()

    CRYPTPROTECT_UI_FORBIDDEN = 0x01
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        return ""
    try:
        plain = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return plain.decode("utf-8", errors="replace")
    finally:
        kernel32.LocalFree(blob_out.pbData)


class RedactingLogFilter(logging.Filter):
    """Logging filter that strips secrets, proxy passwords, and local usernames before writing logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            redacted = redact_text(msg)
            if redacted != msg:
                record.msg = redacted
                record.args = ()
        except Exception:
            pass
        return True


def sanitize_dict_urls(mapping: dict[str, Any]) -> dict[str, Any]:
    return {k: redact_proxy_url(v) if isinstance(v, str) else v for k, v in mapping.items()}
