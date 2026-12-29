"""
Zero-pandas, zero-sklearn runtime PriceEngine v2.
Loads backend/app/artifacts/price_bundle.joblib and serves <1 ms quotes.
"""

from __future__ import annotations

import datetime as dt
import difflib
from pathlib import Path
from typing import Any

import joblib
import numpy as np

LEVELS = {
    "L0": ["Commodity", "State", "District", "Market", "Variety"],
    "L1": ["Commodity", "State", "District", "Market"],
    "L2": ["Commodity", "State", "District", "Variety"],
    "L3": ["Commodity", "State", "District"],
    "L4": ["Commodity", "State", "Variety"],
    "L5": ["Commodity", "State"],
    "L6": ["Commodity"],
}
PLAN = [
    ("L0", "fresh", "mandi"),
    ("L1", "fresh", "mandi"),
    ("L0", "stale", "stale"),
    ("L1", "stale", "stale"),
    ("L2", "fresh", "district"),
    ("L3", "fresh", "district"),
    ("L2", "stale", "stale"),
    ("L3", "stale", "stale"),
    ("L4", "fresh", "state"),
    ("L5", "fresh", "state"),
    ("L6", "fresh", "state"),
    ("L5", "stale", "stale"),
    ("L6", "stale", "stale"),
]
MIN_OBS = {"L0": 1, "L1": 1, "L2": 2, "L3": 2, "L4": 3, "L5": 3, "L6": 3}
DEFAULT_PARAMS = {"anchor_window": 3, "fresh_window": 14, "stale_window": 60, "clip_k": 6.0}
AGE_EDGES = [2.5, 7.5, 14.5]
EPOCH_ORD = dt.date(1970, 1, 1).toordinal()


def date_str_to_day(date_str: str) -> int:
    return dt.date.fromisoformat(str(date_str)[:10]).toordinal() - EPOCH_ORD


class RuntimePriceEngine:
    """Fast pure-NumPy/dict PriceEngine v2 loaded from price_bundle.joblib."""

    def __init__(self, bundle: dict[str, Any]) -> None:
        self.stores = bundle["stores"]
        self.params = {**DEFAULT_PARAMS, **(bundle.get("params") or {})}
        self.bounds = bundle.get("bounds") or {"cs": {}, "c": {}}
        self.band = bundle["band"]
        self.names = bundle.get("names") or {}
        self.meta = bundle.get("meta") or {}
        self._low_cache: dict[str, dict[str, str]] = {}

    @classmethod
    def load(cls, path: Path | str) -> "RuntimePriceEngine":
        return cls(joblib.load(path))

    def _window(self, mode: str) -> int:
        return int(self.params["fresh_window"] if mode == "fresh" else self.params["stale_window"])

    def halfwidth(self, tier: str, ageb: int, commodity: str) -> float:
        b = self.band
        raw_global = float(b.get("base_global", 0.18))
        base_global = raw_global if np.isfinite(raw_global) and raw_global > 0 else 0.18
        raw_base = b.get("base", {}).get((tier, int(ageb)), b.get("base_tier", {}).get(tier, base_global))
        base = float(raw_base) if np.isfinite(raw_base) and float(raw_base) > 0 else base_global
        raw_scale = b.get("scale", {}).get(commodity, 1.0)
        scale = float(raw_scale) if np.isfinite(raw_scale) and float(raw_scale) > 0 else 1.0
        raw_c = float(b.get("c", 1.0))
        cmult = raw_c if np.isfinite(raw_c) and raw_c > 0 else 1.0
        min_hw = float(b.get("min_hw", 0.03))
        return float(max(base * scale * cmult, min_hw))

    def _resolve(self, col: str, value: str | None) -> str | None:
        if value is None or str(value).strip() == "":
            return None
        low = self._low_cache.get(col)
        if low is None:
            low = {str(c).lower(): str(c) for c in self.names.get(col, [])}
            self._low_cache[col] = low
        v = str(value).strip().lower()
        if v in low:
            return low[v]
        m = difflib.get_close_matches(v, list(low), n=1, cutoff=0.8)
        return low[m[0]] if m else None

    def _extract_stats(self, lv: str, s: int, e: int, days: np.ndarray, lo: int, hi: int, si: int):
        aw = int(self.params.get("anchor_window", 3))
        last_day = int(days[hi - 1])
        lo_rec = int(np.searchsorted(days, last_day - aw, side="right"))
        lo_use = max(lo, lo_rec) if (hi - max(lo, lo_rec)) >= MIN_OBS[lv] else lo
        prices_slice = self.stores[lv]["P"][s:e][lo_use:hi]

        lo_prior = int(np.searchsorted(days, last_day - 60, side="right"))
        lo_30 = int(np.searchsorted(days, last_day - 30, side="right"))
        trend_pct = 0.0
        if lo_prior < lo_30 < hi:
            p_rec = float(np.median(self.stores[lv]["P"][s:e][lo_30:hi]))
            p_old = float(np.median(self.stores[lv]["P"][s:e][lo_prior:lo_30]))
            if p_old > 0:
                trend_pct = round(((p_rec - p_old) / p_old) * 100.0, 2)

        spread_slice = self.stores[lv]["P"][s:e][lo_30:hi] if lo_30 < hi else prices_slice
        p25 = float(np.percentile(spread_slice, 25))
        p75 = float(np.percentile(spread_slice, 75))
        return float(np.median(prices_slice)), p25, p75, si, int(hi - lo_use), last_day, trend_pct

    def _anchor_one(self, f: dict[str, str | None], asof_day: int):
        for si, (lv, mode, _tier) in enumerate(PLAN):
            cols = LEVELS[lv]
            if any(f.get(c) is None for c in cols):
                continue
            ix = self.stores[lv]["index"].get("|".join(str(f[c]) for c in cols))
            if ix is None:
                continue
            s, e = ix
            days = self.stores[lv]["days"][s:e]
            w = self._window(mode)
            hi = int(np.searchsorted(days, asof_day, side="right"))
            lo = int(np.searchsorted(days, asof_day - w, side="right"))
            if hi - lo >= MIN_OBS[lv]:
                return self._extract_stats(lv, s, e, days, lo, hi, si)

        # Archive fallback if sparse live appends push asof_day > stale_window past a historical gap
        stale_si_by_lv = {lv: si for si, (lv, mode, _t) in enumerate(PLAN) if mode == "stale"}
        for lv in ("L0", "L1", "L2", "L3", "L4", "L5", "L6"):
            cols = LEVELS[lv]
            if any(f.get(c) is None for c in cols):
                continue
            ix = self.stores[lv]["index"].get("|".join(str(f[c]) for c in cols))
            if ix is None:
                continue
            s, e = ix
            days = self.stores[lv]["days"][s:e]
            hi = int(np.searchsorted(days, asof_day, side="right"))
            if hi >= 1:
                si = stale_si_by_lv.get(lv, len(PLAN) - 1)
                return self._extract_stats(lv, s, e, days, 0, hi, si)
        return None

    def is_valid_price(self, commodity: str, state: str | None, price: float) -> bool:
        if price <= 0:
            return False
        k = float(self.params.get("clip_k", 6.0))
        if not k:
            return True
        c_low = commodity.lower()
        s_low = state.lower() if state else ""
        center = self.bounds.get("cs", {}).get(f"{c_low}||{s_low}", self.bounds.get("c", {}).get(c_low))
        if not center or center <= 0:
            return True
        ratio = price / center
        return (1.0 / k) <= ratio <= k

    def quote(
        self,
        commodity: str,
        state: str | None = None,
        district: str | None = None,
        market: str | None = None,
        variety: str | None = None,
        as_of: str | None = None,
        offer: float | None = None,
    ) -> dict[str, Any]:
        com = self._resolve("Commodity", commodity)
        if com is None:
            return {"ok": False, "reason": f"unknown commodity '{commodity}'"}
        sta = self._resolve("State", state) if state else None
        f = {
            "Commodity": com,
            "State": sta,
            "District": self._resolve("District", district),
            "Market": self._resolve("Market", market),
            "Variety": self._resolve("Variety", variety),
        }
        data_through_str = str(self.meta.get("data_through", "2026-04-21"))[:10]
        data_through_day = date_str_to_day(data_through_str)
        day = date_str_to_day(as_of) if as_of else (data_through_day + 1)

        r = self._anchor_one(f, day)
        if r is None:
            return {"ok": False, "reason": "no recent price data for this crop"}
        anchor, p25, p75, si, n, last_day, trend_pct = r
        tier, age = PLAN[si][2], day - last_day
        ageb = int(np.digitize([age], AGE_EDGES)[0])
        hw = self.halfwidth(tier, ageb, com)
        lo, hi = anchor * np.exp(-hw), anchor * np.exp(hw)
        level, mode = PLAN[si][0], PLAN[si][1]
        trend = "rising" if trend_pct >= 5.0 else ("falling" if trend_pct <= -5.0 else "stable")
        # Calibrate confidence by tier, recency, sample depth, and 80% interval half-width
        if tier not in ("mandi", "district") or age > 7 or n < 1 or hw >= 0.40 or not sta:
            conf = "low"
        elif tier == "mandi" and age <= 2 and n >= 3 and hw <= 0.25:
            conf = "high"
        else:
            conf = "medium"
        return {
            "ok": True,
            "commodity": com,
            "state": sta or "All India",
            "district": f["District"] or "",
            "market": f["Market"] or "",
            "variety": f["Variety"] or "",
            "unit": "Rs/quintal",
            "fair_price": round(anchor, 2),
            "p25_price": round(p25, 2),
            "p75_price": round(p75, 2),
            "range_low": round(float(lo), 2),
            "range_high": round(float(hi), 2),
            "fair_price_per_kg": round(anchor / 100.0, 2),
            "trend": trend,
            "trend_pct": trend_pct,
            "source": f"{level}:{mode}",
            "tier": tier,
            "n_obs": n,
            "anchor_age_days": age,
            "confidence": conf,
            "matched": {k: v for k, v in f.items() if v},
            "data_through": data_through_str,
            "data_age_days": day - data_through_day,
        }
