#!/usr/bin/env python3
"""
RobinHood AI - leakage-free evaluation + baselines for the mandi price model.

What this does
--------------
1. Trains the price model ONLY on rows before the cutoff date.
2. Builds the Agmarknet lookup tables ONLY from rows before the cutoff
   (the original report built them over the whole window = leakage).
3. Compares against honest baselines:
     frozen_last   last price at the same mandi/variety before the cutoff
     asof_last     last price at the same mandi/variety before each test day
     asof_7d_med   7-day median at the same mandi/variety before each test day
     lookup_full / lookup_recent60   hierarchical medians (train-only)
4. Tunes the ML/lookup blend weight on a VALIDATION window (not on test).
5. Shows what the old leaked hybrid would have scored, so you can see the gap.
6. Adds a split-conformal 80% price band and reports its real coverage.
7. Reports worst-10 / best-10 crops, and supports rolling-origin folds.

Usage
-----
  python eval_leakage_free.py --data "data/raw/*.parquet"
  python eval_leakage_free.py --data "data/raw/*.parquet" --start 2025-01-01 --train-sample 350000
  python eval_leakage_free.py --data "data/raw/*.parquet" --cutoffs 2025-09-01,2025-11-15,2026-01-15,2026-03-01
"""
import argparse
import glob
import os
import sys
import warnings

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import TargetEncoder

warnings.filterwarnings("ignore")

MARKET_KEYS = ["Commodity", "State", "District", "Market", "Variety"]
LEVELS = [
    ["Commodity", "State", "District", "Variety"],
    ["Commodity", "State", "District"],
    ["Commodity", "State"],
    ["Commodity"],
]
CATS = ["Commodity", "State", "District", "Variety", "CommState"]
NUM = ["month_sin", "month_cos", "year"]


# --------------------------------------------------------------------- data
def load_data(args):
    files = sorted(sum([glob.glob(p) for p in args.data], []))
    if not files:
        sys.exit(f"No files matched {args.data}")
    frames = [pd.read_parquet(f) if f.endswith(".parquet") else pd.read_csv(f) for f in files]
    df = pd.concat(frames, ignore_index=True)

    colmap = {
        args.commodity_col: "Commodity", args.state_col: "State",
        args.district_col: "District", args.market_col: "Market",
        args.variety_col: "Variety", args.date_col: "Date", args.price_col: "Price",
    }
    df = df.rename(columns=colmap)
    missing = [c for c in ["Commodity", "State", "District", "Variety", "Date", "Price"] if c not in df.columns]
    if missing:
        sys.exit(f"Missing columns {missing}. Fix with --*-col flags. Found: {list(df.columns)}")
    if "Market" not in df.columns:
        df["Market"] = "Unknown"

    for c in ["Commodity", "State", "District", "Market", "Variety"]:
        df[c] = df[c].astype(str).str.strip().replace({"": "Unknown", "nan": "Unknown", "None": "Unknown"})
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce", dayfirst=args.dayfirst)
    df["Price"] = pd.to_numeric(df["Price"], errors="coerce")
    df = df.dropna(subset=["Date", "Price"])
    df = df[(df["Price"] > 0) & (df["Date"] >= pd.Timestamp(args.start))].copy()

    df["CommState"] = df["Commodity"] + "||" + df["State"]
    m = df["Date"].dt.month
    df["month_sin"] = np.sin(2 * np.pi * m / 12)
    df["month_cos"] = np.cos(2 * np.pi * m / 12)
    df["year"] = df["Date"].dt.year
    df = df.sort_values("Date").reset_index(drop=True)
    print(f"Loaded {len(df):,} rows | {df.Date.min().date()} -> {df.Date.max().date()} | "
          f"{df.Commodity.nunique()} commodities | {df.State.nunique()} states")
    return df


# ------------------------------------------------------------------ models
def fit_ml(train, sample, seed):
    if sample and len(train) > sample:
        train = train.sample(sample, random_state=seed)
    pre = ColumnTransformer(
        [("te", TargetEncoder(target_type="continuous", random_state=seed), CATS)],
        remainder="passthrough",
    )
    model = Pipeline([
        ("pre", pre),
        ("gbr", HistGradientBoostingRegressor(max_iter=400, learning_rate=0.08, random_state=seed)),
    ])
    model.fit(train[CATS + NUM], np.log1p(train["Price"]))
    return model


def ml_predict(model, df):
    return np.expm1(model.predict(df[CATS + NUM]))


def build_lookups(train, days=None):
    if days:
        train = train[train["Date"] >= train["Date"].max() - pd.Timedelta(days=days)]
    return [(k, train.groupby(k)["Price"].median().rename("p").reset_index()) for k in LEVELS]


def two_tier(train):
    """Per level: recent-60-day median first, then all-train median."""
    recent, full = build_lookups(train, 60), build_lookups(train)
    return [x for pair in zip(recent, full) for x in pair]


def lookup_predict(df, tables):
    pred = pd.Series(np.nan, index=df.index)
    for keys, t in tables:
        m = df[keys].merge(t, on=keys, how="left")["p"].to_numpy()
        pred = pred.fillna(pd.Series(m, index=df.index))
    return pred.to_numpy()


def blend(ml, lk, w):
    return np.where(np.isfinite(lk), w * ml + (1 - w) * lk, ml)


# --------------------------------------------------------------- baselines
def daily_agg(hist, keys):
    return hist.groupby(["Date"] + keys, sort=False)["Price"].median().reset_index()


def asof(test, daily, keys, col):
    left = test[["Date"] + keys].copy()
    left["_i"] = test.index
    left = left.sort_values("Date")
    right = daily[["Date"] + keys + [col]].sort_values("Date")
    m = pd.merge_asof(left, right, on="Date", by=keys, allow_exact_matches=False)
    return m.set_index("_i")[col].reindex(test.index).to_numpy()


def add_roll7(daily, keys):
    d = daily.sort_values(keys + ["Date"]).reset_index(drop=True)
    r = d.groupby(keys, sort=False).rolling("7D", on="Date")["Price"].median()
    return r.reset_index().rename(columns={"Price": "roll7"})[keys + ["Date", "roll7"]]


# ----------------------------------------------------------------- metrics
def metrics(y, p):
    y, p = np.asarray(y, float), np.asarray(p, float)
    ok = np.isfinite(p) & (y > 0)
    y, p = y[ok], p[ok]
    ape = np.abs(p - y) / y
    ss_tot = ((y - y.mean()) ** 2).sum()
    return {
        "n": len(y),
        "R2": 1 - ((y - p) ** 2).sum() / ss_tot,
        "MAE": np.abs(y - p).mean(),
        "MedAE": np.median(np.abs(y - p)),
        "MeanAcc%": 100 - 100 * ape.mean(),
        "MedAcc%": 100 - 100 * np.median(ape),
        "Within20%": 100 * (ape <= 0.20).mean(),
        "Within30%": 100 * (ape <= 0.30).mean(),
    }


# -------------------------------------------------------------------- fold
def run_fold(df, cutoff, args):
    cutoff = pd.Timestamp(cutoff)
    val_start = cutoff - pd.Timedelta(days=args.val_days)
    test_end = cutoff + pd.Timedelta(days=args.horizon_days)

    train = df[df.Date < cutoff]
    val = df[(df.Date >= val_start) & (df.Date < cutoff)]
    test = df[(df.Date >= cutoff) & (df.Date < test_end)]
    if len(train) == 0 or len(test) == 0 or len(val) == 0:
        print(f"[{cutoff.date()}] skipped (empty train/val/test)")
        return None
    if len(test) > args.test_sample:
        test = test.sample(args.test_sample, random_state=args.seed)
    if len(val) > args.test_sample:
        val = val.sample(args.test_sample, random_state=args.seed)
    print(f"\n=== Fold cutoff {cutoff.date()} | train {len(train):,} | val {len(val):,} | test {len(test):,} ===")

    # ---- stage 1: validation (everything built from data before val_start) ----
    sub = df[df.Date < val_start]
    if len(sub) == 0:
        print("  no data before validation window; use an earlier --start or later cutoff")
        return None
    ml_v = fit_ml(sub, args.train_sample, args.seed)
    lk_v = lookup_predict(val, two_tier(sub))
    pm_v = ml_predict(ml_v, val)
    yv = val["Price"].to_numpy()
    grid = np.round(np.arange(0, 1.01, 0.1), 2)
    med_ape = [np.nanmedian(np.abs(blend(pm_v, lk_v, w) - yv) / yv) for w in grid]
    w = float(grid[int(np.argmin(med_ape))])
    print(f"  blend weight on ML chosen on validation window: w={w}")

    # split-conformal band in log1p space
    resid = np.abs(np.log1p(yv) - np.log1p(blend(pm_v, lk_v, w)))
    n = len(resid)
    q = np.quantile(resid, min(1.0, np.ceil((n + 1) * args.band_level) / n), method="higher")

    # ---- stage 2: test (everything built from data before cutoff) ----
    ml = fit_ml(train, args.train_sample, args.seed)
    tabs = two_tier(train)
    y = test["Price"].to_numpy()
    p_ml = ml_predict(ml, test)
    p_lk_full = lookup_predict(test, build_lookups(train))
    p_lk_rec = lookup_predict(test, tabs)

    preds = {"ml_only (strict)": p_ml, "lookup_full": p_lk_full, "lookup_recent60": p_lk_rec}
    fallback = {}

    d_train = daily_agg(train, MARKET_KEYS)
    p = asof(test, d_train, MARKET_KEYS, "Price")
    fallback["frozen_last"] = np.isnan(p).mean()
    preds["frozen_last"] = np.where(np.isfinite(p), p, p_lk_rec)

    hist = df[df.Date < test_end]
    d_all = daily_agg(hist, MARKET_KEYS)
    p = asof(test, d_all, MARKET_KEYS, "Price")
    fallback["asof_last"] = np.isnan(p).mean()
    preds["asof_last"] = np.where(np.isfinite(p), p, p_lk_rec)

    if not args.skip_rolling:
        d_roll = add_roll7(d_all, MARKET_KEYS)
        p = asof(test, d_roll, MARKET_KEYS, "roll7")
        fallback["asof_7d_median"] = np.isnan(p).mean()
        preds["asof_7d_median"] = np.where(np.isfinite(p), p, p_lk_rec)

    hybrid = blend(p_ml, p_lk_rec, w)
    preds["HYBRID (honest)"] = hybrid

    # what the old report effectively did: lookups built over the test window too
    leaked_tabs = build_lookups(df[df.Date < test_end])
    preds["hybrid_LEAKED (old way)"] = blend(p_ml, lookup_predict(test, leaked_tabs), w)

    # compare all methods on the same rows
    common = np.isfinite(p_lk_full)
    rows = []
    for name, pr in preds.items():
        m = metrics(y[common], pr[common])
        m["method"] = name
        m["fallback%"] = round(100 * fallback.get(name, 0.0), 1) if name in fallback else 0.0
        rows.append(m)
    summary = pd.DataFrame(rows).set_index("method")
    summary.insert(0, "cutoff", str(cutoff.date()))
    print(f"  (compared on {common.sum():,} rows whose commodity exists in train)")
    print(summary.drop(columns="cutoff").round(3).to_string())

    lo = np.expm1(np.log1p(hybrid) - q)
    hi = np.expm1(np.log1p(hybrid) + q)
    cov = ((y >= lo) & (y <= hi))[common].mean() * 100
    width = np.median(((hi - lo) / hybrid)[common]) * 100
    print(f"  {int(args.band_level*100)}% conformal band: real coverage {cov:.1f}% | "
          f"median width {width:.0f}% of predicted price")

    # per-crop breakdown for the honest hybrid and the strongest simple baseline
    t = test.assign(hybrid=hybrid, asof_p=preds["asof_last"], y=y)
    t = t[common]
    t["ape_h"] = np.abs(t.hybrid - t.y) / t.y
    t["ape_b"] = np.abs(t.asof_p - t.y) / t.y
    crop = t.groupby("Commodity").agg(
        n=("y", "size"),
        hybrid_MedAcc=("ape_h", lambda s: 100 - 100 * s.median()),
        hybrid_Within20=("ape_h", lambda s: 100 * (s <= 0.2).mean()),
        asof_last_MedAcc=("ape_b", lambda s: 100 - 100 * s.median()),
    ).round(1)
    crop = crop[crop.n >= args.min_crop_n].sort_values("hybrid_MedAcc")
    print(f"\n  WORST 10 crops (n>={args.min_crop_n}):\n" + crop.head(10).to_string())
    print(f"\n  BEST 10 crops:\n" + crop.tail(10).iloc[::-1].to_string())

    return summary.reset_index(), crop.reset_index().assign(cutoff=str(cutoff.date()))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", nargs="+", required=True, help="parquet/csv path(s) or glob(s)")
    ap.add_argument("--start", default="2025-01-01", help="earliest date to use (try 2022-01-01)")
    ap.add_argument("--cutoffs", default="2026-03-01", help="comma-separated; several = rolling-origin")
    ap.add_argument("--horizon-days", type=int, default=52)
    ap.add_argument("--val-days", type=int, default=28)
    ap.add_argument("--train-sample", type=int, default=350000, help="0 = use all train rows")
    ap.add_argument("--test-sample", type=int, default=80000)
    ap.add_argument("--band-level", type=float, default=0.8)
    ap.add_argument("--min-crop-n", type=int, default=100)
    ap.add_argument("--skip-rolling", action="store_true", help="skip 7-day median baseline (slow)")
    ap.add_argument("--dayfirst", action="store_true")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", default="eval_out")
    for flag, default in [("commodity", "Commodity"), ("state", "State"), ("district", "District"),
                          ("market", "Market"), ("variety", "Variety"),
                          ("date", "Arrival_Date"), ("price", "Modal_Price")]:
        ap.add_argument(f"--{flag}-col", default=default)
    args = ap.parse_args()

    df = load_data(args)
    os.makedirs(args.out, exist_ok=True)
    sums, crops = [], []
    for c in [c.strip() for c in args.cutoffs.split(",")]:
        res = run_fold(df, c, args)
        if res:
            sums.append(res[0])
            crops.append(res[1])
    if not sums:
        sys.exit("No fold produced results.")
    S = pd.concat(sums)
    S.to_csv(os.path.join(args.out, "summary.csv"), index=False)
    pd.concat(crops).to_csv(os.path.join(args.out, "per_crop.csv"), index=False)
    if len(sums) > 1:
        print("\n=== Rolling-origin: median accuracy % by method and cutoff ===")
        print(S.pivot(index="method", columns="cutoff", values="MedAcc%").round(1).to_string())
        print("\nMean across folds:")
        print(S.groupby("method")[["R2", "MedAcc%", "Within20%"]].mean().round(3).to_string())
    print(f"\nSaved results to {args.out}/")


if __name__ == "__main__":
    main()
