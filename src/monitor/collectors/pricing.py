"""3-tier offline-first model pricing lookup: user overrides -> TokenTracker cache -> bundled pricing.builtin.json."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from ..config import MonitorConfig, PROJECT_ROOT, expand_path


def _extract_rates(entry: dict[str, Any]) -> dict[str, float]:
    in_rate = float(entry.get("input_cost_per_token") or 0.0)
    out_rate = float(entry.get("output_cost_per_token") or 0.0)
    cr_rate = float(entry.get("cache_read_input_token_cost") or (in_rate * 0.1))
    cw_rate = float(entry.get("cache_creation_input_token_cost") or (in_rate * 1.25))
    return {"in": in_rate, "out": out_rate, "cache_read": cr_rate, "cache_write": cw_rate}


def _match_in_map(ml: str, raw_map: dict[str, dict[str, Any]], lower_map: dict[str, str]) -> Optional[str]:
    hit_key = lower_map.get(ml)
    if not hit_key and "/" in ml:
        hit_key = lower_map.get(ml.split("/", 1)[1])
    if not hit_key:
        for cand in (
            f"openai/{ml}",
            f"gemini/{ml}",
            f"google/{ml}",
            f"anthropic/{ml}",
            f"deepseek/{ml}",
            ml.rsplit("-", 1)[0] if "-" in ml else "",
        ):
            if cand and cand in lower_map:
                hit_key = lower_map[cand]
                break
    return hit_key


class PricingEngine:
    """Computes USD token costs offline using 3-tier fallback without requiring external tools."""

    def __init__(self, builtin_path: Optional[Path] = None) -> None:
        self._builtin_path = Path(builtin_path) if builtin_path else (PROJECT_ROOT / "pricing.builtin.json")
        self._builtin_meta: dict[str, Any] = {}
        self._builtin_map: dict[str, dict[str, Any]] = {}
        self._builtin_lower: dict[str, str] = {}
        self._load_builtin()

        self._cache_path: Optional[Path] = None
        self._cache_mtime: float = 0.0
        self._litellm_map: dict[str, dict[str, Any]] = {}
        self._lower_map: dict[str, str] = {}

    def _load_builtin(self) -> None:
        if not self._builtin_path.exists():
            return
        try:
            data = json.loads(self._builtin_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                self._builtin_meta = data.get("_meta") if isinstance(data.get("_meta"), dict) else {}
                self._builtin_map = {k: v for k, v in data.items() if k != "_meta" and isinstance(v, dict)}
                self._builtin_lower = {k.lower(): k for k in self._builtin_map}
        except Exception:
            pass

    def get_builtin_meta(self) -> dict[str, Any]:
        return {
            **self._builtin_meta,
            "builtin_model_count": len(self._builtin_map),
            "tokentracker_loaded": bool(self._litellm_map),
            "tokentracker_model_count": len(self._litellm_map),
        }

    def _ensure_loaded(self, config: MonitorConfig) -> None:
        p = expand_path(config.tokens.tokentracker_home) / "cache" / "pricing.json"
        if not p.exists():
            self._cache_path = None
            self._cache_mtime = 0.0
            self._litellm_map = {}
            self._lower_map = {}
            return
        try:
            mtime = p.stat().st_mtime
            if self._cache_path == p and self._cache_mtime == mtime and self._litellm_map:
                return
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                self._litellm_map = {k: v for k, v in data.items() if k != "_meta" and isinstance(v, dict)}
                self._lower_map = {k.lower(): k for k in self._litellm_map}
                self._cache_path = p
                self._cache_mtime = mtime
        except Exception:
            pass

    def lookup_with_source(self, model: str, config: MonitorConfig) -> tuple[Optional[dict[str, float]], bool, str]:
        """Return (rates_dict, is_estimated, source_tier) where source_tier is override|tokentracker|builtin|none."""
        self._ensure_loaded(config)
        m = (model or "").strip()
        if not m or m.lower() == "unknown":
            return None, True, "none"

        ml = m.lower()
        # 1. Exact user overrides first (case-insensitive)
        for k, ov in config.tokens.pricing_overrides.items():
            if k.lower() == ml:
                return {
                    "in": float(ov.input_cost_per_token),
                    "out": float(ov.output_cost_per_token),
                    "cache_read": float(ov.cache_read_input_token_cost),
                    "cache_write": float(ov.cache_creation_input_token_cost),
                }, bool(ov.estimated), "override"

        # 2. TokenTracker LiteLLM pricing cache (if present on machine)
        if self._litellm_map:
            hit_key = _match_in_map(ml, self._litellm_map, self._lower_map)
            if hit_key:
                return _extract_rates(self._litellm_map[hit_key]), False, "tokentracker"

        # 3. Bundled offline pricing.builtin.json (exact / provider-stripped / variant-stripped)
        if self._builtin_map:
            hit_builtin = _match_in_map(ml, self._builtin_map, self._builtin_lower)
            if hit_builtin:
                entry = self._builtin_map[hit_builtin]
                return _extract_rates(entry), bool(entry.get("estimated", False)), "builtin"

        # 4. Prefix match in user overrides (longest key first, e.g. gemini-4-neon-xhigh before gemini-4-neon)
        for k, ov in sorted(config.tokens.pricing_overrides.items(), key=lambda kv: len(kv[0]), reverse=True):
            if ml.startswith(k.lower()):
                return {
                    "in": float(ov.input_cost_per_token),
                    "out": float(ov.output_cost_per_token),
                    "cache_read": float(ov.cache_read_input_token_cost),
                    "cache_write": float(ov.cache_creation_input_token_cost),
                }, True, "override"

        # 5. Prefix match in bundled offline pricing table (longest key first)
        if self._builtin_map:
            for k in sorted(self._builtin_map.keys(), key=len, reverse=True):
                kl = k.lower()
                if ml.startswith(kl) or (("/" in ml) and ml.split("/", 1)[1].startswith(kl)):
                    return _extract_rates(self._builtin_map[k]), True, "builtin"

        return None, True, "none"

    def lookup(self, model: str, config: MonitorConfig) -> tuple[Optional[dict[str, float]], bool]:
        """Return (rates_dict, is_estimated) for model."""
        rates, estimated, _ = self.lookup_with_source(model, config)
        return rates, estimated

    def compute_cost(
        self,
        model: str,
        uncached_input: int,
        cached_input: int,
        cache_write: int,
        output_tokens: int,
        config: MonitorConfig,
    ) -> tuple[float, bool]:
        """Compute (cost_usd, is_estimated) using standardized non-overlapping input buckets."""
        rates, estimated = self.lookup(model, config)
        if not rates:
            return 0.0, True
        cost = (
            max(0, uncached_input) * rates["in"]
            + max(0, cached_input) * rates["cache_read"]
            + max(0, cache_write) * rates["cache_write"]
            + max(0, output_tokens) * rates["out"]
        )
        return round(cost, 6), estimated
