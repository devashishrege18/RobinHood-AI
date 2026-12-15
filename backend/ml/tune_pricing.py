#!/usr/bin/env python3
"""
RobinHood AI - tune the price-engine ladder WITHOUT touching the test window.

What this script does
---------------------
  * Builds, for every row, the anchor each rung WOULD give (or NaN if it has none).
  * Searches (anchor window W, freshness threshold F, rung order) using ONLY a
    validation window that ends before the cutoff.
  * Compares every ordering on the SAME rows (a row's answer = first available
    rung in the order), so differences are real, not population effects.
  * Only moves a rung if the validation gain is larger than --min-gain, so it
    does not chase noise.
  * Touches the test window once, at the end, to report tuned vs default vs
    the proposed reorder vs last-single-price.
  * Calibrates an 80% range per rung on validation and reports test coverage.
"""
import argparse
import glob
import json
import os
import sys
import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

LEVELS = {
    "M0": ["Commodity", "State", "District", "Market", "Variety"],
    "M1": ["Commodity", "State", "District", "Market"],
    "D0": ["Commodity", "State", "District", "Variety"],
    "D1": ["Commodity", "State", "District"],
    "S": ["Commodity", "State"],
    "N": ["Commodity"],
}
LEVEL_NAMES = list(LEVELS)
RUNGS = [(l, f) for l in LEVEL_NAMES for f in (True, False)]
RNAME = [f"{l}:{'fresh' if f else 'stale'}" for l, f in RUNGS]
RIDX = {n: i for i, n in enumerate(RNAME)}

DEFAULT_ORDER = ["M0:fresh", "M1:fresh", "D0:fresh", "D1:fresh",
                 "M0:stale", "M1:stale", "D0:stale", "D1:stale",
                 "S:fresh", "S:stale", "N:fresh", "N:stale"]
PROPOSED_ORDER = ["M0:fresh", "M1:fresh", "M0:stale", "M1:stale",
                  "D0:fresh", "D1:fresh", "D0:stale", "D1:stale",
                  "S:fresh", "S:stale", "N:fresh", "N:stale"]


# --------------------------------------------------------------------- data
def load_data(a):
    files = sorted(sum([glob.glob(p) for p in a.data], []))
    if not files:
        sys.exit(f"No files matched {a.data}")
    df = pd.concat([pd.read_parquet(f) if f.endswith(".parquet") else pd.read_csv(f)
                    for f in files], ignore_index=True)
    df = df.rename(columns={a.commodity_col: "Commodity", a.state_col: "State",
                            a.district_col: "District", a.market_col: "Market",
                            a.variety_col: "Variety", a.date_col: "Date",
                            a.price_col: "Price"})
    need = ["Commodity", "State", "District", "Variety", "Date", "Price"]
    miss = [c for c in need if c not in df.columns]
    if miss:
        sys.exit(f"Missing columns {miss}. Found: {list(df.columns)}")
    if "Market" not in df.columns:
        df["Market"] = "Unknown"
    for c in ["Commodity", "State", "District", "Market", "Variety"]:
        df[c] = df[c].astype(str).str.strip().replace(
            {"": "Unknown", "nan": "Unknown", "None": "Unknown"})
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce", dayfirst=a.dayfirst)
    df["Price"] = pd.to_numeric(df["Price"], errors="coerce")
    df = df.dropna(subset=["Date", "Price"])
    df = df[(df.Price > 0) & (df.Date >= pd.Timestamp(a.start))].copy()
    print(f"Loaded {len(df):,} rows | {df.Date.min().date()} -> {df.Date.max().date()}")
    return df.reset_index(drop=True)


def typo_filter(df, ref_end, k):
    """Drop prices > k x away from the commodity-state median. Reference is built
    ONLY from rows before ref_end, so the rule uses no future information."""
    ref = df[df.Date < ref_end]
    cs = ref.groupby(["Commodity", "State"])["Price"].median().rename("cs")
    c = ref.groupby("Commodity")["Price"].median().rename("c")
    t = df.join(cs, on=["Commodity", "State"]).join(c, on="Commodity")
    base = t["cs"].fillna(t["c"])
    ratio = t["Price"] / base
    keep = ~((ratio > k) | (ratio < 1.0 / k)).fillna(False)
    print(f"Typo filter (k={k}): dropped {100 * (~keep).mean():.2f}% of rows")
    return df[keep.to_numpy()].reset_index(drop=True)


# ------------------------------------------------------------ anchor tables
def daily_roll(df, keys, W):
    """Daily median per key, then a W-day rolling median ending on each obs date."""
    d = (df.groupby(keys + ["Date"], sort=False)["Price"].median().reset_index())
    d = d.sort_values(keys + ["Date"]).reset_index(drop=True)
    if W <= 1:
        d["roll"] = d["Price"]
        return d[keys + ["Date", "roll"]]
    r = d.groupby(keys, sort=False).rolling(f"{W}D", on="Date")["Price"].median()
    out = r.reset_index().rename(columns={"Price": "roll"})
    return out[keys + ["Date", "roll"]]


def asof_anchor(tgt, d, keys, h):
    left = tgt[keys].copy()
    left["AsOf"] = (tgt["Date"] - pd.Timedelta(days=h)).to_numpy()
    left["_i"] = np.arange(len(tgt))
    left = left.sort_values("AsOf")
    m = pd.merge_asof(left, d.sort_values("Date"), left_on="AsOf", right_on="Date",
                      by=keys, direction="backward").sort_values("_i")
    val = m["roll"].to_numpy(float)
    age = ((m["AsOf"] - m["Date"]) / np.timedelta64(1, "D")).to_numpy(float)
    return val, age


def raw_anchors(hist, tgt, W, h):
    return {lvl: asof_anchor(tgt, daily_roll(hist, keys, W), keys, h)
            for lvl, keys in LEVELS.items()}


def rung_matrix(raw, F, max_stale):
    cols = []
    for lvl, fresh in RUNGS:
        v, age = raw[lvl]
        ok = (age <= F) if fresh else ((age > F) & (age <= max_stale))
        cols.append(np.where(ok & np.isfinite(v), v, np.nan))
    return np.column_stack(cols)


# ------------------------------------------------------------------- chains
def chain_pred(P, order_names):
    idx = [RIDX[n] for n in order_names]
    M = P[:, idx]
    ok = np.isfinite(M)
    first = ok.argmax(1)
    has = ok.any(1)
    pred = np.where(has, M[np.arange(len(M)), first], np.nan)
    return pred, np.where(has, np.array(idx)[first], -1)


def loss(P, y, order):
    pred, _ = chain_pred(P, order)
    ok = np.isfinite(pred)
    return float(np.minimum(np.abs(pred[ok] - y[ok]) / y[ok], 1.0).mean())


def search_order(P, y, start, min_gain):
    best, bl = list(start), loss(P, y, start)
    improved = True
    while improved:
        improved = False
        for i in range(len(best)):
            for j in range(len(best)):
                if i == j:
                    continue
                cand = best.copy()
                cand.insert(j, cand.pop(i))
                l = loss(P, y, cand)
                if l < bl - min_gain:
                    best, bl, improved = cand, l, True
                    break
            if improved:
                break
    return best, bl


def head_to_head(P, y, a, b):
    pa, pb = P[:, RIDX[a]], P[:, RIDX[b]]
    both = np.isfinite(pa) & np.isfinite(pb)
    if both.sum() < 50:
        return None
    ea, eb = np.abs(pa[both] - y[both]) / y[both], np.abs(pb[both] - y[both]) / y[both]
    return {"n_both": int(both.sum()), f"{a} medAPE%": 100 * np.median(ea),
            f"{b} medAPE%": 100 * np.median(eb),
            f"{a} wins%": 100 * (ea < eb).mean(), f"{b} wins%": 100 * (eb < ea).mean()}


def metrics(y, p):
    ok = np.isfinite(p)
    y, p = y[ok], p[ok]
    ape = np.abs(p - y) / y
    return {"n": len(y), "R2": 1 - ((y - p) ** 2).sum() / ((y - y.mean()) ** 2).sum(),
            "MedAcc%": 100 - 100 * np.median(ape), "Within10%": 100 * (ape <= .1).mean(),
            "Within20%": 100 * (ape <= .2).mean(), "MeanAPE_cap1%": 100 * np.minimum(ape, 1).mean()}


# -------------------------------------------------------------------- main
def run_h(df, h, a):
    cutoff = pd.Timestamp(a.cutoff)
    val_start = cutoff - pd.Timedelta(days=a.val_days)
    test_end = cutoff + pd.Timedelta(days=a.test_days)
    val = df[(df.Date >= val_start) & (df.Date < cutoff)]
    test = df[(df.Date >= cutoff) & (df.Date < test_end)]
    hist = df[df.Date < test_end]
    if len(val) == 0 or len(test) == 0:
        print(f"[h={h}] empty validation/test window")
        return None
    if len(val) > a.sample:
        val = val.sample(a.sample, random_state=a.seed)
    if len(test) > a.sample:
        test = test.sample(a.sample, random_state=a.seed)
    yv, yt = val.Price.to_numpy(float), test.Price.to_numpy(float)
    print(f"\n######## horizon h={h} | val {len(val):,} | test {len(test):,} ########")

    # ---- search on VALIDATION only
    grid = []
    best = None
    for W in a.windows:
        raw = raw_anchors(hist, val, W, h)
        for F in a.fresh_days:
            P = rung_matrix(raw, F, a.max_stale)
            order, l = search_order(P, yv, DEFAULT_ORDER, a.min_gain)
            l_def = loss(P, yv, DEFAULT_ORDER)
            grid.append({"W": W, "F": F, "val_loss_default": l_def, "val_loss_tuned": l})
            if best is None or l < best[0]:
                best = (l, W, F, order, P)
    G = pd.DataFrame(grid)
    print("Validation search (lower loss is better; loss = mean of min(APE,1)):")
    print(G.round(4).to_string(index=False))
    l, W, F, order, Pv = best
    print(f"\nChosen on validation: W={W}-day median, fresh<= {F} days")
    print("Tuned order:", " > ".join(order))
    moved = [n for n, d in zip(order, DEFAULT_ORDER) if n != d]
    print("Same as default order" if not moved else f"Order changed vs default ({len(moved)} positions)")

    print("\nHead-to-head on validation (rows where BOTH rungs exist):")
    for p, q in [("M0:stale", "D1:fresh"), ("M1:stale", "D1:fresh"),
                 ("M0:stale", "D0:fresh"), ("M0:fresh", "M1:fresh")]:
        r = head_to_head(Pv, yv, p, q)
        print(f"  {p} vs {q}:", "too few overlapping rows" if r is None
              else {k: round(float(v), 2) for k, v in r.items()})

    # ---- 80% range per rung from validation residuals
    pv, rv = chain_pred(Pv, order)
    ok = np.isfinite(pv)
    res = np.abs(np.log(yv[ok] / pv[ok]))
    rung_v = rv[ok]

    def qhat(r):
        n = len(r)
        return float(np.quantile(r, min(1.0, np.ceil((n + 1) * a.band) / n), method="higher"))
    qglob = qhat(res)
    qrung = {RNAME[i]: (qhat(res[rung_v == i]) if (rung_v == i).sum() >= a.min_band_n else qglob)
             for i in range(len(RNAME)) if (rung_v == i).any()}

    # ---- single look at the TEST window
    raw1 = raw_anchors(hist, test, 1, h)
    raw7 = raw_anchors(hist, test, 7, h)
    rawW = raw_anchors(hist, test, W, h) if W not in (1, 7) else (raw1 if W == 1 else raw7)
    configs = {
        "TUNED (val-chosen)": (rawW, F, order),
        "default order (W=7,F=7)": (raw7, 7, DEFAULT_ORDER),
        "proposed reorder (W=7,F=7)": (raw7, 7, PROPOSED_ORDER),
        "last single price (W=1,F=7)": (raw1, 7, DEFAULT_ORDER),
    }
    rows, tuned_pred = [], None
    for name, (raw, f, o) in configs.items():
        P = rung_matrix(raw, f, a.max_stale)
        p, r = chain_pred(P, o)
        m = metrics(yt, p)
        m["method"] = name
        rows.append(m)
        if name.startswith("TUNED"):
            tuned_pred, tuned_rung = p, r
    S = pd.DataFrame(rows).set_index("method")
    print("\nTEST window (looked at once, after all choices were fixed):")
    print(S.round(3).to_string())

    ok = np.isfinite(tuned_pred)
    qs = np.array([qrung.get(RNAME[r], qglob) if r >= 0 else qglob for r in tuned_rung])
    lo, hi = tuned_pred * np.exp(-qs), tuned_pred * np.exp(qs)
    inb = (yt >= lo) & (yt <= hi)
    print(f"\n{int(a.band * 100)}% range on test: coverage {100 * inb[ok].mean():.1f}% | "
          f"median width {100 * np.median(((hi - lo) / tuned_pred)[ok]):.0f}% of price")
    by = pd.DataFrame({"rung": [RNAME[r] if r >= 0 else "none" for r in tuned_rung],
                       "inb": inb, "w": (hi - lo) / tuned_pred, "ape": np.abs(tuned_pred - yt) / yt})[ok]
    T = by.groupby("rung").agg(share=("inb", lambda s: 100 * len(s) / ok.sum()),
                               n=("inb", "size"), coverage=("inb", lambda s: 100 * s.mean()),
                               med_width=("w", lambda s: 100 * s.median()),
                               MedAcc=("ape", lambda s: 100 - 100 * s.median()),
                               Within20=("ape", lambda s: 100 * (s <= .2).mean())).round(1)
    print("\nTest by rung used (tuned config):")
    print(T.sort_values("n", ascending=False).to_string())

    cfg = {"horizon_days": h, "anchor_window_days": int(W), "fresh_days": int(F),
           "max_stale_days": a.max_stale, "order": order,
           "range_log_halfwidth_by_rung": qrung, "range_log_halfwidth_global": qglob,
           "range_level": a.band, "typo_k": a.typo_k, "tuned_on": f"{val_start.date()}..{cutoff.date()}"}
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, f"tuned_config_h{h}.json"), "w") as fh:
        json.dump(cfg, fh, indent=2)
    S.reset_index().assign(h=h).to_csv(os.path.join(a.out, f"tuned_test_h{h}.csv"), index=False)
    return S


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", nargs="+", required=True)
    ap.add_argument("--start", default="2025-10-01")
    ap.add_argument("--cutoff", default="2026-03-01")
    ap.add_argument("--horizons", default="1")
    ap.add_argument("--val-days", type=int, default=42)
    ap.add_argument("--test-days", type=int, default=52)
    ap.add_argument("--windows", default="1,3,7")
    ap.add_argument("--fresh-days", default="2,4,7,14")
    ap.add_argument("--max-stale", type=int, default=60)
    ap.add_argument("--min-gain", type=float, default=2e-4)
    ap.add_argument("--typo-k", type=float, default=6.0)
    ap.add_argument("--band", type=float, default=0.8)
    ap.add_argument("--min-band-n", type=int, default=200)
    ap.add_argument("--sample", type=int, default=60000)
    ap.add_argument("--dayfirst", action="store_true")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", default="tune_out")
    for f, d in [("commodity", "Commodity"), ("state", "State"), ("district", "District"),
                 ("market", "Market"), ("variety", "Variety"),
                 ("date", "Arrival_Date"), ("price", "Modal_Price")]:
        ap.add_argument(f"--{f}-col", default=d)
    a = ap.parse_args()
    a.windows = [int(x) for x in a.windows.split(",")]
    a.fresh_days = [int(x) for x in a.fresh_days.split(",")]

    df = load_data(a)
    cutoff = pd.Timestamp(a.cutoff)
    df = typo_filter(df, cutoff - pd.Timedelta(days=a.val_days), a.typo_k)
    for h in [int(x) for x in a.horizons.split(",")]:
        run_h(df, h, a)
    print(f"\nSaved to {a.out}/")


if __name__ == "__main__":
    main()
