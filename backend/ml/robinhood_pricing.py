#!/usr/bin/env python3
"""
RobinHood AI - Price Engine v2 (tuned, leakage-free, zero-pandas runtime)

Tuned from tune_pricing.py (2025-10-01 -> 2026-04-21):
  - anchor_window (W) = 3 days (median over last 3 days once matched)
  - fresh_window (F)  = 14 days
  - stale_window      = 60 days
  - typo filter (k)   = 6.0x from commodity-state median
  - ladder order      = M0:fresh > M1:fresh > M0:stale > M1:stale >
                        L2:fresh > L3:fresh > L2:stale > L3:stale >
                        L4:fresh > L5:fresh > L6:fresh > L5:stale > L6:stale

Production bundle (price_bundle.joblib) stores plain numpy/dict structures only
so FastAPI/Render requires zero pandas and zero scikit-learn at runtime.
"""
import argparse
import datetime as dt
import difflib
import glob
import json
import os
import sys
import warnings

import joblib
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

LEVELS = {
    "L0": ["Commodity", "State", "District", "Market", "Variety"],
    "L1": ["Commodity", "State", "District", "Market"],
    "L2": ["Commodity", "State", "District", "Variety"],
    "L3": ["Commodity", "State", "District"],
    "L4": ["Commodity", "State", "Variety"],
    "L5": ["Commodity", "State"],
    "L6": ["Commodity"],
}
# Tuned ladder: same-mandi stale beats broad district fallback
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
LK_LEVELS = [
    ["Commodity", "State", "District", "Variety"],
    ["Commodity", "State", "District"],
    ["Commodity", "State"],
    ["Commodity"],
]
DEFAULT_PARAMS = {"anchor_window": 3, "fresh_window": 14, "stale_window": 60, "clip_k": 6.0}
AGE_EDGES = [2.5, 7.5, 14.5]
KEY_COLS = ["Commodity", "State", "District", "Market", "Variety"]
EPOCH_ORD = dt.date(1970, 1, 1).toordinal()


def to_day(x):
    return np.asarray(x).astype("datetime64[D]").astype("int64")


def date_str_to_day(date_str: str) -> int:
    return dt.date.fromisoformat(str(date_str)[:10]).toordinal() - EPOCH_ORD


def make_key(df, cols):
    k = df[cols[0]].astype(str)
    for c in cols[1:]:
        k = k + "|" + df[c].astype(str)
    return k


def load_data(args):
    files = sorted(sum([glob.glob(p) for p in args.data], []))
    if not files:
        sys.exit(f"No files matched {args.data}")
    frames = [pd.read_parquet(f) if f.endswith(".parquet") else pd.read_csv(f) for f in files]
    df = pd.concat(frames, ignore_index=True)
    colmap = {
        args.commodity_col: "Commodity", args.state_col: "State", args.district_col: "District",
        args.market_col: "Market", args.variety_col: "Variety",
        args.date_col: "Date", args.price_col: "Price",
    }
    df = df.rename(columns=colmap)
    missing = [c for c in ["Commodity", "State", "District", "Variety", "Date", "Price"] if c not in df.columns]
    if missing:
        sys.exit(f"Missing columns {missing}. Fix with --*-col flags. Found: {list(df.columns)}")
    if "Market" not in df.columns:
        df["Market"] = "Unknown"
    for c in KEY_COLS:
        df[c] = df[c].astype(str).str.strip().replace({"": "Unknown", "nan": "Unknown", "None": "Unknown"})
    df["Date"] = pd.to_datetime(
        df["Date"],
        errors="coerce",
        format="mixed" if args.dayfirst else None,
        dayfirst=args.dayfirst,
    )
    df["Price"] = pd.to_numeric(df["Price"], errors="coerce")
    df = df.dropna(subset=["Date", "Price"])
    df = df[(df["Price"] > 0) & (df["Date"] >= pd.Timestamp(args.start))]
    df = df[KEY_COLS + ["Date", "Price"]].reset_index(drop=True)
    print(f"Loaded {len(df):,} rows | {df.Date.min().date()} -> {df.Date.max().date()} | "
          f"{df.Commodity.nunique()} commodities | {df.State.nunique()} states")
    return df


# ---------------------------------------------------------------- cleaning
def fit_bounds(df):
    """Typical price per commodity-state and per commodity as plain dicts (zero-pandas runtime)."""
    t = pd.DataFrame({
        "Commodity": df["Commodity"].to_numpy(),
        "State": df["State"].to_numpy(),
        "Price": df["Price"].to_numpy(dtype=np.float64),
    })
    cs_g = t.groupby(["Commodity", "State"])["Price"].agg(med="median", n="size").reset_index()
    cs_g = cs_g[cs_g["n"] >= 30]
    cs_dict = {f"{r.Commodity.lower()}||{r.State.lower()}": float(r.med) for r in cs_g.itertuples(index=False)}
    c_g = t.groupby("Commodity")["Price"].median().reset_index()
    c_dict = {str(r.Commodity).lower(): float(r.Price) for r in c_g.itertuples(index=False)}
    return {"cs": cs_dict, "c": c_dict}


def bounds_mask(df, bounds, k):
    if not k:
        return np.ones(len(df), dtype=bool)
    cs_map = bounds["cs"]
    c_map = bounds["c"]
    comms = df["Commodity"].astype(str).str.lower().to_numpy()
    states = df["State"].astype(str).str.lower().to_numpy()
    centers = np.array(
        [cs_map.get(f"{c}||{s}", c_map.get(c, np.nan)) for c, s in zip(comms, states)],
        dtype=np.float64,
    )
    prices = df["Price"].to_numpy(dtype=np.float64)
    ratio = prices / centers
    return np.isnan(centers) | ((ratio <= k) & (ratio >= 1.0 / k))


# ------------------------------------------------------------ daily tables
def daily_levels(df):
    out = {}
    for lv, cols in LEVELS.items():
        k = make_key(df, cols).astype("category")
        g = (pd.DataFrame({"k": k, "Date": df["Date"], "P": df["Price"]})
             .groupby(["k", "Date"], observed=True)["P"].median().reset_index())
        g["k"] = g["k"].astype(str)
        out[lv] = g.sort_values(["k", "Date"]).reset_index(drop=True)
    return out


def make_store(D, min_day):
    D = D[to_day(D["Date"]) >= min_day]
    k = D["k"].to_numpy()
    days = to_day(D["Date"]).astype(np.int32)
    P = D["P"].to_numpy(dtype=np.float32)
    if len(k) == 0:
        return {"days": days, "P": P, "index": {}}
    chg = np.flatnonzero(k[1:] != k[:-1]) + 1
    start = np.r_[0, chg]
    end = np.r_[chg, len(k)]
    return {"days": days, "P": P, "index": {k[s]: (int(s), int(e)) for s, e in zip(start, end)}}


def _step_batch(q, D, cols, window, anchor_w, min_obs):
    k = make_key(q, cols)
    lo = q["AsOf"].min() - pd.Timedelta(days=window)
    hi = q["AsOf"].max()
    Ds = D[(D["Date"] > lo) & (D["Date"] <= hi)]
    codes, _ = pd.factorize(pd.concat([Ds["k"], k], ignore_index=True))
    nD = len(Ds)
    left = pd.DataFrame({"qid": q["qid"].to_numpy(), "AsOf": q["AsOf"].to_numpy(), "c": codes[nD:]})
    right = pd.DataFrame({"c": codes[:nD], "Date": Ds["Date"].to_numpy(), "P": Ds["P"].to_numpy()})
    m = left.merge(right, on="c")
    m = m[(m["Date"] <= m["AsOf"]) & (m["Date"] > m["AsOf"] - pd.Timedelta(days=window))]
    if m.empty:
        return pd.DataFrame(columns=["P", "n", "last"])
    last_dates = m.groupby("qid")["Date"].transform("max")
    # Use recent anchor_w days from the latest observation (or all if fewer than min_obs)
    recent_mask = m["Date"] > (last_dates - pd.Timedelta(days=anchor_w))
    m_rec = m[recent_mask]
    g_rec = m_rec.groupby("qid").agg(P=("P", "median"), n=("P", "size"), last=("Date", "max"))
    g_all = m.groupby("qid").agg(P=("P", "median"), n=("P", "size"), last=("Date", "max"))
    valid_rec = g_rec[g_rec["n"] >= min_obs]
    fallback_ids = g_all.index.difference(valid_rec.index)
    g_fb = g_all.loc[fallback_ids]
    g_fb = g_fb[g_fb["n"] >= min_obs]
    return pd.concat([valid_rec, g_fb])


# ------------------------------------------------------------------ engine
class PriceEngine:
    def __init__(self, tables=None, stores=None, params=None, bounds=None, band=None, names=None, meta=None):
        self.tables, self.stores = tables, stores
        self.params = {**DEFAULT_PARAMS, **(params or {})}
        self.bounds, self.band, self.names, self.meta = bounds, band, names or {}, meta or {}

    def _window(self, mode):
        return self.params["fresh_window"] if mode == "fresh" else self.params["stale_window"]

    def quote_batch(self, rows, h):
        q = rows[KEY_COLS + ["Date"]].reset_index(drop=True).copy()
        n = len(q)
        q["qid"] = np.arange(n)
        q["AsOf"] = q["Date"] - pd.Timedelta(days=h)
        anchor = np.full(n, np.nan)
        step = np.full(n, -1)
        nobs = np.zeros(n, dtype=int)
        last = np.full(n, np.datetime64("NaT"), dtype="datetime64[ns]")
        todo = q
        aw = int(self.params.get("anchor_window", 3))
        for si, (lv, mode, _tier) in enumerate(PLAN):
            if todo.empty:
                break
            g = _step_batch(todo, self.tables[lv], LEVELS[lv], self._window(mode), aw, MIN_OBS[lv])
            if len(g):
                idx = g.index.to_numpy()
                anchor[idx] = g["P"].to_numpy()
                step[idx] = si
                nobs[idx] = g["n"].to_numpy()
                last[idx] = g["last"].to_numpy().astype("datetime64[ns]")
                todo = todo[~todo["qid"].isin(idx)]
        age = (q["Date"].to_numpy().astype("datetime64[ns]") - last) / np.timedelta64(1, "D")
        tier = np.array([PLAN[s][2] if s >= 0 else None for s in step], dtype=object)
        ageb = np.where(np.isfinite(age), np.digitize(np.nan_to_num(age), AGE_EDGES), -1)
        return pd.DataFrame({"anchor": anchor, "step": step, "n_obs": nobs, "age": age,
                             "tier": tier, "ageb": ageb})

    def calibrate(self, rows, hs=(1, 7, 14), level=0.8, min_n=100, min_hw=0.03):
        parts = []
        for h in hs:
            r = self.quote_batch(rows, h)
            ok = r["anchor"].notna().to_numpy()
            y = rows["Price"].to_numpy()[ok]
            parts.append(pd.DataFrame({
                "tier": r["tier"].to_numpy()[ok], "ageb": r["ageb"].to_numpy()[ok],
                "Commodity": rows["Commodity"].to_numpy()[ok],
                "ares": np.abs(np.log(y / r["anchor"].to_numpy()[ok]))}))
        C = pd.concat(parts, ignore_index=True)
        if len(C) == 0:
            self.band = {
                "base": {},
                "base_tier": {},
                "base_global": 0.18,
                "scale": {},
                "c": 1.0,
                "min_hw": min_hw,
                "level": level,
                "n_cal": 0,
            }
            return self.band

        base = {
            (t, int(a)): float(g["ares"].quantile(level))
            for (t, a), g in C.groupby(["tier", "ageb"])
            if len(g) >= min_n and np.isfinite(g["ares"].quantile(level))
        }
        base_tier = {
            t: float(g["ares"].quantile(level))
            for t, g in C.groupby("tier")
            if len(g) >= min_n and np.isfinite(g["ares"].quantile(level))
        }
        raw_global = float(C["ares"].quantile(level))
        base_global = raw_global if np.isfinite(raw_global) else 0.18
        C["b"] = [base.get((t, int(a)), base_tier.get(t, base_global)) for t, a in zip(C["tier"], C["ageb"])]
        C["ratio"] = C["ares"] / np.maximum(C["b"], 1e-6)
        raw_ref = float(C["ratio"].quantile(level))
        ref = raw_ref if (np.isfinite(raw_ref) and raw_ref > 0) else 1.0
        scale = {}
        for c, g in C.groupby("Commodity"):
            q_val = float(g["ratio"].quantile(level))
            s = (q_val / ref) if (ref > 0 and np.isfinite(q_val)) else 1.0
            s = float(np.clip(s, 0.25, 4.0))
            scale[c] = (len(g) * s + 100 * 1.0) / (len(g) + 100)
        C["scaled"] = C["ratio"] / C["Commodity"].map(scale).fillna(1.0)
        raw_cmult = float(C["scaled"].quantile(level))
        cmult = raw_cmult if (np.isfinite(raw_cmult) and raw_cmult > 0) else 1.0
        self.band = {
            "base": base,
            "base_tier": base_tier,
            "base_global": base_global,
            "scale": scale,
            "c": cmult,
            "min_hw": min_hw,
            "level": level,
            "n_cal": int(len(C)),
        }
        return self.band

    def halfwidth(self, tier, ageb, commodity):
        b = self.band
        base = b["base"].get((tier, int(ageb)), b["base_tier"].get(tier, b["base_global"]))
        return max(base * b["scale"].get(commodity, 1.0) * b["c"], b["min_hw"])

    def halfwidth_batch(self, tier, ageb, commodity):
        return np.array([self.halfwidth(t, a, c) if t is not None else np.nan
                         for t, a, c in zip(tier, ageb, commodity)])

    def build_stores(self, min_day):
        self.stores = {lv: make_store(D, min_day) for lv, D in self.tables.items()}

    def _anchor_one(self, f, asof_day):
        aw = int(self.params.get("anchor_window", 3))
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
            hi = np.searchsorted(days, asof_day, side="right")
            lo = np.searchsorted(days, asof_day - w, side="right")
            if hi - lo >= MIN_OBS[lv]:
                last_day = int(days[hi - 1])
                lo_rec = np.searchsorted(days, last_day - aw, side="right")
                lo_use = max(lo, lo_rec) if (hi - max(lo, lo_rec)) >= MIN_OBS[lv] else lo
                prices_slice = self.stores[lv]["P"][s:e][lo_use:hi]
                # Compute 60-day trend inside the same store slice
                lo_prior = np.searchsorted(days, last_day - 60, side="right")
                lo_30 = np.searchsorted(days, last_day - 30, side="right")
                trend_pct = 0.0
                if lo_prior < lo_30 < hi:
                    p_rec = float(np.median(self.stores[lv]["P"][s:e][lo_30:hi]))
                    p_old = float(np.median(self.stores[lv]["P"][s:e][lo_prior:lo_30]))
                    if p_old > 0:
                        trend_pct = round(((p_rec - p_old) / p_old) * 100.0, 2)
                return float(np.median(prices_slice)), si, int(hi - lo_use), last_day, trend_pct
        return None

    def _resolve(self, col, value):
        if value is None or str(value).strip() == "":
            return None
        low = self.names.get("_low_" + col)
        if low is None:
            low = {c.lower(): c for c in self.names.get(col, [])}
            self.names["_low_" + col] = low
        v = str(value).strip().lower()
        if v in low:
            return low[v]
        m = difflib.get_close_matches(v, list(low), n=1, cutoff=0.8)
        return low[m[0]] if m else None

    def quote(self, commodity, state=None, district=None, market=None, variety=None, as_of=None, offer=None):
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
        anchor, si, n, last_day, trend_pct = r
        tier, age = PLAN[si][2], day - last_day
        ageb = int(np.digitize([age], AGE_EDGES)[0])
        hw = self.halfwidth(tier, ageb, com)
        lo, hi = anchor * np.exp(-hw), anchor * np.exp(hw)
        level, mode = PLAN[si][0], PLAN[si][1]
        trend = "rising" if trend_pct >= 5.0 else ("falling" if trend_pct <= -5.0 else "stable")
        conf = ("high" if tier == "mandi" and age <= 2 else
                "medium" if (tier in ("mandi", "district") and age <= 7) else "low")
        out = {
            "ok": True,
            "commodity": com,
            "state": sta or "All India",
            "unit": "Rs/quintal",
            "fair_price": round(anchor, 2),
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
        }
        data_age = day - data_through_day
        out["data_age_days"] = data_age
        if data_age > 3:
            out["warning"] = (
                f"snapshot data is {data_age} days old; enable DATA_GOV_API_KEY or nightly refresh for live mandi quotes."
            )
            out["confidence"] = "low"
        if offer is not None:
            out["offer"] = offer
            out["offer_vs_fair_pct"] = round(100 * (offer / anchor - 1), 1)
            out["offer_position"] = ("below_range" if offer < lo else "above_range" if offer > hi else "within_range")
        return out

    def is_valid_price(self, commodity: str, state: str | None, price: float) -> bool:
        if not self.bounds or price <= 0:
            return price > 0
        k = float(self.params.get("clip_k", 6.0))
        if not k:
            return True
        c_low = commodity.lower()
        s_low = state.lower() if state else ""
        center = self.bounds["cs"].get(f"{c_low}||{s_low}", self.bounds["c"].get(c_low))
        if not center or center <= 0:
            return True
        ratio = price / center
        return (1.0 / k) <= ratio <= k

    def save(self, path):
        clean_names = {k: v for k, v in self.names.items() if not k.startswith("_low_")}
        joblib.dump(
            {
                "params": self.params,
                "bounds": self.bounds,
                "band": self.band,
                "names": clean_names,
                "stores": self.stores,
                "meta": self.meta,
            },
            path,
            compress=3,
        )

    @classmethod
    def load(cls, path):
        b = joblib.load(path)
        return cls(
            stores=b["stores"],
            params=b["params"],
            bounds=b["bounds"],
            band=b["band"],
            names=b["names"],
            meta=b["meta"],
        )


def metrics(y, p):
    y, p = np.asarray(y, float), np.asarray(p, float)
    ok = np.isfinite(p) & (y > 0)
    y, p = y[ok], p[ok]
    ape = np.abs(p - y) / y
    ss_tot = ((y - y.mean()) ** 2).sum()
    return {
        "n": len(y),
        "R2": 1 - ((y - p) ** 2).sum() / ss_tot if ss_tot > 0 else np.nan,
        "MAE": np.abs(y - p).mean(),
        "MedAE": np.median(np.abs(y - p)),
        "MedAcc%": 100 - 100 * np.median(ape),
        "MeanAcc%": 100 - 100 * ape.mean(),
        "Within10%": 100 * (ape <= 0.10).mean(),
        "Within20%": 100 * (ape <= 0.20).mean(),
    }


def cmd_backtest(args):
    df_raw = load_data(args)
    cutoff = pd.Timestamp(args.cutoff)
    test_end = cutoff + pd.Timedelta(days=args.horizon_days)
    df_all = df_raw[df_raw["Date"] < test_end]
    bounds = fit_bounds(df_all[df_all["Date"] < cutoff])
    keep = bounds_mask(df_all, bounds, args.clip_k)
    df = df_all[keep]
    print(f"Cleaning rule: drop prices > x{args.clip_k:g}; dropped {100*(1-keep.mean()):.2f}% of rows")

    test_raw = df_all[df_all["Date"] >= cutoff]
    if len(test_raw) > args.test_sample:
        test_raw = test_raw.sample(args.test_sample, random_state=args.seed)
    test_raw = test_raw.reset_index(drop=True)
    label_ok = bounds_mask(test_raw, bounds, args.clip_k)

    print("Building daily tables...")
    eng = PriceEngine(
        tables=daily_levels(df),
        params={
            "anchor_window": args.anchor_window,
            "fresh_window": args.fresh_window,
            "stale_window": args.stale_window,
            "clip_k": args.clip_k,
        },
        bounds=bounds,
    )
    cal = df[(df["Date"] >= cutoff - pd.Timedelta(days=args.val_days)) & (df["Date"] < cutoff)]
    if len(cal) > args.cal_sample:
        cal = cal.sample(args.cal_sample, random_state=args.seed)
    eng.calibrate(cal.reset_index(drop=True), hs=(1, 7, 14))

    y = test_raw["Price"].to_numpy()
    hs = [int(x) for x in args.horizons.split(",")]
    summary = []
    for h in hs:
        r = eng.quote_batch(test_raw, h)
        anchor = r["anchor"].to_numpy()
        have = np.isfinite(anchor)
        sc = have & label_ok
        m = metrics(y[sc], anchor[sc])
        m["method"] = "ENGINE v2 (tuned)"
        m["h"] = h
        summary.append(m)
        print(f"h={h:>2}d | quoted={100*have.mean():.1f}% | R2={m['R2']:.3f} | "
              f"MedAcc={m['MedAcc%']:.2f}% | Within20={m['Within20%']:.1f}%")

    os.makedirs(args.out, exist_ok=True)
    pd.DataFrame(summary).to_csv(os.path.join(args.out, "engine_summary.csv"), index=False)


def cmd_build(args):
    df = load_data(args)
    through = pd.Timestamp(args.through) if args.through else df["Date"].max()
    df = df[df["Date"] <= through]
    bounds = fit_bounds(df)
    keep = bounds_mask(df, bounds, args.clip_k)
    df = df[keep]
    print(f"Cleaning dropped {100*(1-keep.mean()):.2f}% of rows | data through {through.date()}")
    eng = PriceEngine(
        tables=daily_levels(df),
        bounds=bounds,
        params={
            "anchor_window": args.anchor_window,
            "fresh_window": args.fresh_window,
            "stale_window": args.stale_window,
            "clip_k": args.clip_k,
        },
    )
    cal = df[df["Date"] >= through - pd.Timedelta(days=args.val_days)]
    if len(cal) < 5000 and len(df) >= 5000:
        dense_end = df["Date"].sort_values().iloc[-5000]
        cal = df[(df["Date"] <= dense_end) & (df["Date"] >= dense_end - pd.Timedelta(days=args.val_days))]
    if len(cal) > args.cal_sample:
        cal = cal.sample(args.cal_sample, random_state=args.seed)
    band = eng.calibrate(cal.reset_index(drop=True), hs=(1, 7, 14))
    # If recent live spike sits after an archive gap (> stale_window), fall back to latest dense archive window
    if band.get("n_cal", 0) < 500:
        day_counts = df.groupby("Date").size().sort_index()
        dense_dates = day_counts[day_counts >= 200].index
        dates_arr = df["Date"].to_numpy()
        for cand_end in reversed(dense_dates):
            win_lo = (cand_end - pd.Timedelta(days=args.val_days)).to_datetime64()
            win_hi = cand_end.to_datetime64()
            prior_count = int(((dates_arr >= win_lo) & (dates_arr < win_hi)).sum())
            if prior_count >= 1000:
                cal_fallback = df[(df["Date"] <= cand_end) & (df["Date"] >= cand_end - pd.Timedelta(days=args.val_days))]
                if len(cal_fallback) > args.cal_sample:
                    cal_fallback = cal_fallback.sample(args.cal_sample, random_state=args.seed)
                eng.calibrate(cal_fallback.reset_index(drop=True), hs=(1, 7, 14))
                break
    eng.build_stores(min_day=int(to_day([(through - pd.Timedelta(days=args.keep_days)).to_datetime64()])[0]))
    districts_by_state = (
        df.groupby("State")["District"].unique().apply(lambda x: sorted(x.tolist())).to_dict()
    )
    eng.names = {c: sorted(df[c].unique().tolist()) for c in KEY_COLS}
    eng.names["districts_by_state"] = districts_by_state
    eng.meta = {
        "data_through": str(through.date()),
        "built_rows": int(len(df)),
        "keep_days": args.keep_days,
    }
    eng.tables = None
    eng.save(args.out)
    print(f"Saved {args.out} ({os.path.getsize(args.out)/1e6:.2f} MB)")


def cmd_quote(args):
    eng = PriceEngine.load(args.bundle)
    print(json.dumps(eng.quote(args.commodity, args.state, args.district, args.market, args.variety,
                               as_of=args.date, offer=args.offer), indent=2, default=str))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--data", nargs="+", required=True)
        p.add_argument("--start", default="2025-10-01")
        p.add_argument("--dayfirst", action="store_true")
        p.add_argument("--seed", type=int, default=42)
        p.add_argument("--clip-k", type=float, default=6.0)
        p.add_argument("--anchor-window", type=int, default=3)
        p.add_argument("--fresh-window", type=int, default=14)
        p.add_argument("--stale-window", type=int, default=60)
        p.add_argument("--val-days", type=int, default=28)
        p.add_argument("--cal-sample", type=int, default=100000)
        for flag, default in [("commodity", "Commodity"), ("state", "State"), ("district", "District"),
                              ("market", "Market"), ("variety", "Variety"),
                              ("date", "Arrival_Date"), ("price", "Modal_Price")]:
            p.add_argument(f"--{flag}-col", default=default)

    b = sub.add_parser("backtest")
    common(b)
    b.add_argument("--cutoff", default="2026-03-01")
    b.add_argument("--horizons", default="1,7")
    b.add_argument("--horizon-days", type=int, default=52)
    b.add_argument("--test-sample", type=int, default=80000)
    b.add_argument("--out", default="eval_out_engine")
    b.set_defaults(fn=cmd_backtest)

    bd = sub.add_parser("build")
    common(bd)
    bd.add_argument("--through", default=None)
    bd.add_argument("--keep-days", type=int, default=90)
    bd.add_argument("--out", default="price_bundle.joblib")
    bd.set_defaults(fn=cmd_build)

    q = sub.add_parser("quote")
    q.add_argument("--bundle", default="price_bundle.joblib")
    q.add_argument("--commodity", required=True)
    q.add_argument("--state")
    q.add_argument("--district")
    q.add_argument("--market")
    q.add_argument("--variety")
    q.add_argument("--date")
    q.add_argument("--offer", type=float)
    q.set_defaults(fn=cmd_quote)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
