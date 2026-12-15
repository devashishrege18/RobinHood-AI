#!/usr/bin/env python3
"""
RobinHood AI - "change from last price" model + evaluation by forecast horizon.

Idea
----
Mandi prices are very sticky, so "last known price" is a hard baseline to beat.
Instead of predicting the price level, this model predicts the CHANGE from the
last known price:   target = log(price_at_t / last_price_known_at_(t-h))
and the price forecast is   last_price * exp(predicted_change).
If the model has nothing useful to add, its prediction collapses toward 0 change
(= persistence), so it should rarely be much worse than the baseline.

For each horizon h (days between the last information date and the price date):
  * features use ONLY data up to day (t - h)  -> no look-ahead
  * train targets are all before the cutoff; test targets come after it
  * baselines: persistence (last known price) and train-only recent-60d lookup
  * 80% split-conformal price band, with measured coverage
  * results split into: mandi HAS history vs mandi has NO history (the place ML
    should matter most), plus per-crop gain/loss vs persistence

Usage
-----
  python eval_delta_model.py --data "data/raw/*.parquet" --start 2025-01-01
  python eval_delta_model.py --data "data/raw/*.parquet" --horizons 1,7,14,30 --train-sample 250000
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
DELTA_NUM = ["h", "base_is_cs", "log_base", "age", "r7", "r30",
             "cs_r7", "cs_r30", "m_vs_cs", "month_sin", "month_cos"]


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
    df["mid"] = df.groupby(MARKET_KEYS, sort=False).ngroup()          # mandi-level series id
    df["cid"] = df.groupby(["Commodity", "State"], sort=False).ngroup()  # commodity-state series id
    df = df.sort_values("Date").reset_index(drop=True)
    print(f"Loaded {len(df):,} rows | {df.Date.min().date()} -> {df.Date.max().date()} | "
          f"{df.Commodity.nunique()} commodities | {df.mid.nunique():,} mandi series")
    return df


def daily_table(df, key):
    d = df.groupby([key, "Date"], sort=False)["Price"].median().reset_index().rename(columns={"Price": "P"})
    return d.sort_values("Date").reset_index(drop=True)


# ------------------------------------------------------------ lookup (ref.)
def build_lookups(train, days=None):
    if days:
        train = train[train["Date"] >= train["Date"].max() - pd.Timedelta(days=days)]
    return [(k, train.groupby(k)["Price"].median().rename("p").reset_index()) for k in LEVELS]


def two_tier(train):
    recent, full = build_lookups(train, 60), build_lookups(train)
    return [x for pair in zip(recent, full) for x in pair]


def lookup_predict(df, tables):
    pred = pd.Series(np.nan, index=df.index)
    for keys, t in tables:
        m = df[keys].merge(t, on=keys, how="left")["p"].to_numpy()
        pred = pred.fillna(pd.Series(m, index=df.index))
    return pred.to_numpy()


# ---------------------------------------------------------------- features
def asof_feat(tgt, D, key, shift_days):
    """Last known price for each target row as of (target date - shift_days)."""
    left = pd.DataFrame({
        "AsOf": (tgt["Date"] - pd.Timedelta(days=shift_days)).to_numpy(),
        key: tgt[key].to_numpy(),
        "_i": np.arange(len(tgt)),
    }).sort_values("AsOf")
    m = pd.merge_asof(left, D, left_on="AsOf", right_on="Date", by=key,
                      direction="backward", allow_exact_matches=True).sort_values("_i")
    return m["P"].to_numpy(dtype=float), m["Date"].to_numpy()


def build_X(tgt, h, Dm, Dc):
    asof0 = (tgt["Date"] - pd.Timedelta(days=h)).to_numpy()
    res = {}
    for lvl, D, key in (("m", Dm, "mid"), ("c", Dc, "cid")):
        p0, d0 = asof_feat(tgt, D, key, h)
        p7, _ = asof_feat(tgt, D, key, h + 7)
        p30, _ = asof_feat(tgt, D, key, h + 30)
        age = (asof0 - d0) / np.timedelta64(1, "D")
        res[lvl] = (p0, p7, p30, age)
    mp0, mp7, mp30, mage = res["m"]
    cp0, cp7, cp30, cage = res["c"]
    use_m = np.isfinite(mp0)
    base = np.where(use_m, mp0, cp0)
    l7 = np.where(use_m, mp7, cp7)
    l30 = np.where(use_m, mp30, cp30)
    X = tgt[CATS].reset_index(drop=True).copy()
    X["h"] = h
    X["base_is_cs"] = (~use_m).astype(int)
    X["log_base"] = np.log(base)
    X["age"] = np.where(use_m, mage, cage)
    X["r7"] = np.log(base / l7)
    X["r30"] = np.log(base / l30)
    X["cs_r7"] = np.log(cp0 / cp7)
    X["cs_r30"] = np.log(cp0 / cp30)
    X["m_vs_cs"] = np.log(mp0 / cp0)
    X["month_sin"] = tgt["month_sin"].to_numpy()
    X["month_cos"] = tgt["month_cos"].to_numpy()
    return X[CATS + DELTA_NUM], base, use_m


def make_set(rows, h, Dm, Dc):
    X, base, use_m = build_X(rows, h, Dm, Dc)
    ok = np.isfinite(base)
    return (X[ok].reset_index(drop=True), base[ok], use_m[ok],
            rows["Price"].to_numpy()[ok], rows[ok])


def fit_delta(X, y, seed, loss):
    pre = ColumnTransformer(
        [("te", TargetEncoder(target_type="continuous", random_state=seed), CATS)],
        remainder="passthrough")
    model = Pipeline([("pre", pre),
                      ("gbr", HistGradientBoostingRegressor(loss=loss, max_iter=300,
                                                            learning_rate=0.08, random_state=seed))])
    model.fit(X, y)
    return model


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
        "MedAcc%": 100 - 100 * np.median(ape),
        "MeanAcc%": 100 - 100 * ape.mean(),
        "Within10%": 100 * (ape <= 0.10).mean(),
        "Within20%": 100 * (ape <= 0.20).mean(),
    }


def samp(d, n, seed):
    return d.sample(n, random_state=seed) if n and len(d) > n else d


# ----------------------------------------------------------------- horizon
def run_horizon(df, Dm, Dc, tabs, cutoff, h, args):
    val_start = cutoff - pd.Timedelta(days=args.val_days)
    test_end = cutoff + pd.Timedelta(days=args.horizon_days)
    tr_stage1 = df[df.Date < val_start]
    va_all = df[(df.Date >= val_start) & (df.Date < cutoff)]
    tr_full = df[df.Date < cutoff]
    te_all = df[(df.Date >= cutoff) & (df.Date < test_end)]
    if min(len(tr_stage1), len(va_all), len(te_all)) == 0:
        print(f"[h={h}] skipped: empty train/val/test; use earlier --start or other --cutoff")
        return None

    # stage 1: model on data before the validation window -> conformal width
    X1, b1, _, y1, _ = make_set(samp(tr_stage1, args.train_sample, args.seed), h, Dm, Dc)
    m1 = fit_delta(X1, np.log(y1 / b1), args.seed, args.loss)
    Xv, bv, _, yv, _ = make_set(samp(va_all, args.test_sample, args.seed), h, Dm, Dc)
    pv = bv * np.exp(m1.predict(Xv))
    resid = np.abs(np.log(yv / pv))
    n = len(resid)
    q = np.quantile(resid, min(1.0, np.ceil((n + 1) * args.band_level) / n), method="higher")

    # stage 2: model on everything before the cutoff -> test
    X2, b2, _, y2, _ = make_set(samp(tr_full, args.train_sample, args.seed), h, Dm, Dc)
    m2 = fit_delta(X2, np.log(y2 / b2), args.seed, args.loss)
    te = samp(te_all, args.test_sample, args.seed)
    Xt, bt, use_m, yt, rows_t = make_set(te, h, Dm, Dc)
    p_ml = bt * np.exp(m2.predict(Xt))
    p_lk = lookup_predict(rows_t, tabs)
    cover_rows = len(Xt) / len(te) * 100

    common = np.isfinite(p_lk)
    out = []
    print(f"\n--- horizon h={h} days | test rows {len(te):,} | with any history {cover_rows:.1f}% | "
          f"mandi has history {100*use_m.mean():.1f}% ---")
    for label, mask in (("mandi_has_history", use_m & common), ("no_mandi_history", (~use_m) & common)):
        if mask.sum() < 50:
            continue
        for name, pr in (("persistence (last price)", bt), ("ML change-model", p_ml),
                         ("lookup_recent60 (ref)", p_lk)):
            mm = metrics(yt[mask], pr[mask])
            mm.update(method=name, subset=label, h=h)
            out.append(mm)
        t = pd.DataFrame([r for r in out if r["subset"] == label and r["h"] == h]).set_index("method")
        print(f"[{label}]")
        print(t.drop(columns=["subset", "h"]).round(3).to_string())

    lo, hi = p_ml * np.exp(-q), p_ml * np.exp(q)
    inb = (yt >= lo) & (yt <= hi)
    print(f"  {int(args.band_level*100)}% band coverage: all {100*inb.mean():.1f}% | "
          f"mandi history {100*inb[use_m].mean():.1f}% | "
          f"median width {100*np.median((hi-lo)/p_ml):.0f}% of predicted price")
    for r in out:
        if r["h"] == h and r["method"] == "ML change-model":
            r["band_cov%"] = 100 * (inb[use_m] if r["subset"] == "mandi_has_history" else inb[~use_m]).mean()

    # per-crop: where does ML gain or lose against persistence?
    t = rows_t.assign(p_ml=p_ml, base=bt, y=yt)[use_m & common]
    t["ape_ml"] = np.abs(t.p_ml - t.y) / t.y
    t["ape_b"] = np.abs(t.base - t.y) / t.y
    crop = t.groupby("Commodity").agg(
        n=("y", "size"),
        ml_MedAcc=("ape_ml", lambda s: 100 - 100 * s.median()),
        persist_MedAcc=("ape_b", lambda s: 100 - 100 * s.median()),
        ml_Within20=("ape_ml", lambda s: 100 * (s <= 0.2).mean()),
        persist_Within20=("ape_b", lambda s: 100 * (s <= 0.2).mean()),
    )
    crop["gain_Within20"] = crop.ml_Within20 - crop.persist_Within20
    crop = crop[crop.n >= args.min_crop_n].round(1).sort_values("gain_Within20", ascending=False)
    crop["h"] = h
    if h == max(args.hs):
        print(f"\n  Per-crop at h={h}: ML gain vs persistence (Within20 points), n>={args.min_crop_n}")
        print("  ML helps most:\n" + crop.head(10).drop(columns="h").to_string())
        print("  ML hurts most:\n" + crop.tail(10).iloc[::-1].drop(columns="h").to_string())
    return pd.DataFrame(out), crop.reset_index()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", nargs="+", required=True)
    ap.add_argument("--start", default="2025-01-01", help="earliest date to use (try 2022-01-01)")
    ap.add_argument("--cutoff", default="2026-03-01")
    ap.add_argument("--horizons", default="1,7,14,30")
    ap.add_argument("--horizon-days", type=int, default=52, help="length of test window")
    ap.add_argument("--val-days", type=int, default=28)
    ap.add_argument("--train-sample", type=int, default=400000, help="0 = all rows (slow)")
    ap.add_argument("--test-sample", type=int, default=80000)
    ap.add_argument("--loss", default="absolute_error", choices=["absolute_error", "squared_error"])
    ap.add_argument("--band-level", type=float, default=0.8)
    ap.add_argument("--min-crop-n", type=int, default=100)
    ap.add_argument("--dayfirst", action="store_true")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", default="eval_out_delta")
    for flag, default in [("commodity", "Commodity"), ("state", "State"), ("district", "District"),
                          ("market", "Market"), ("variety", "Variety"),
                          ("date", "Arrival_Date"), ("price", "Modal_Price")]:
        ap.add_argument(f"--{flag}-col", default=default)
    args = ap.parse_args()
    args.hs = [int(x) for x in args.horizons.split(",")]

    df = load_data(args)
    cutoff = pd.Timestamp(args.cutoff)
    print("Building daily history tables...")
    Dm = daily_table(df, "mid")
    Dc = daily_table(df, "cid")
    tabs = two_tier(df[df.Date < cutoff])

    os.makedirs(args.out, exist_ok=True)
    sums, crops = [], []
    for h in args.hs:
        res = run_horizon(df, Dm, Dc, tabs, cutoff, h, args)
        if res:
            sums.append(res[0])
            crops.append(res[1])
    if not sums:
        sys.exit("No horizon produced results.")
    S = pd.concat(sums, ignore_index=True)
    S.to_csv(os.path.join(args.out, "delta_summary.csv"), index=False)
    pd.concat(crops).to_csv(os.path.join(args.out, "delta_per_crop.csv"), index=False)

    for subset in ["mandi_has_history", "no_mandi_history"]:
        s = S[S.subset == subset]
        if s.empty:
            continue
        print(f"\n=== {subset}: median accuracy % by horizon ===")
        pv = s.pivot(index="method", columns="h", values="MedAcc%")
        print(pv.round(1).to_string())
        print(f"=== {subset}: within +-20% by horizon ===")
        pw = s.pivot(index="method", columns="h", values="Within20%")
        print(pw.round(1).to_string())
        if {"ML change-model", "persistence (last price)"} <= set(pw.index):
            print("ML minus persistence (Within20 points):")
            print((pw.loc["ML change-model"] - pw.loc["persistence (last price)"]).round(2).to_string())
    print(f"\nSaved results to {args.out}/")


if __name__ == "__main__":
    main()
