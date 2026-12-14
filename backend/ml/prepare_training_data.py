"""
Step 1 of local crop pricing pipeline (runs with pandas + pyarrow):
Reads raw 2025-2026 Agmarknet parquet files, computes hierarchical market
benchmarks + trends across all ~6.4M rows, and saves a compact training sample
(JSON/NPZ) so train_crop_price_model.py can fit the sklearn regressor cleanly
using backend/venv without needing pandas or pyarrow at runtime.
"""

from __future__ import annotations

import json
from pathlib import Path
import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
RAW_DIR = BASE_DIR / "data" / "raw"
PROCESSED_DIR = BASE_DIR / "data" / "processed"
PROCESSED_DIR.mkdir(parents=True, exist_ok=True)


def compute_trend(group_recent: float | None, group_prior: float | None) -> tuple[float, str]:
    if not group_recent or not group_prior or group_prior <= 0:
        return 0.0, "stable"
    pct = ((group_recent - group_prior) / group_prior) * 100.0
    if pct >= 5.0:
        return round(float(pct), 2), "rising"
    if pct <= -5.0:
        return round(float(pct), 2), "falling"
    return round(float(pct), 2), "stable"


def summarize_stats(df: pd.DataFrame, group_cols: list[str], latest_cutoff: pd.Timestamp, prior_cutoff: pd.Timestamp) -> dict:
    # Base quantiles across full dataset (vectorized C-level pandas aggregations)
    g = df.groupby(group_cols, observed=True)["Modal_Price"]
    agg = g.agg(median="median", min="min", max="max", count="count").reset_index()
    p25 = g.quantile(0.25).rename("p25")
    p75 = g.quantile(0.75).rename("p75")

    recent_df = df[df["Arrival_Date"] >= latest_cutoff]
    prior_df = df[(df["Arrival_Date"] >= prior_cutoff) & (df["Arrival_Date"] < latest_cutoff)]

    recent_med = recent_df.groupby(group_cols, observed=True)["Modal_Price"].median().rename("recent_median")
    prior_med = prior_df.groupby(group_cols, observed=True)["Modal_Price"].median().rename("prior_median")

    agg = (
        agg.merge(p25, on=group_cols, how="left")
        .merge(p75, on=group_cols, how="left")
        .merge(recent_med, on=group_cols, how="left")
        .merge(prior_med, on=group_cols, how="left")
    )

    out: dict[str, dict] = {}
    for row in agg.itertuples(index=False):
        keys = [str(getattr(row, c)) for c in group_cols]
        key = "||".join(k.lower() for k in keys)
        recent_val = None if pd.isna(row.recent_median) else float(row.recent_median)
        prior_val = None if pd.isna(row.prior_median) else float(row.prior_median)
        trend_pct, trend_label = compute_trend(recent_val, prior_val)
        out[key] = {
            "median": round(float(row.median), 2),
            "p25": round(float(row.p25), 2),
            "p75": round(float(row.p75), 2),
            "min": round(float(row.min), 2),
            "max": round(float(row.max), 2),
            "recent_median": round(recent_val, 2) if recent_val is not None else round(float(row.median), 2),
            "trend_pct": trend_pct,
            "trend": trend_label,
            "count": int(row.count),
        }
    return out


def main() -> None:
    cols = ["State", "District", "Commodity", "Variety", "Arrival_Date", "Min_Price", "Max_Price", "Modal_Price"]
    print("Loading 2025 and 2026 Agmarknet parquet files...")
    df25 = pd.read_parquet(RAW_DIR / "mandi_daily_2025.parquet", columns=cols)
    df26 = pd.read_parquet(RAW_DIR / "mandi_daily_2026.parquet", columns=cols)
    df = pd.concat([df25, df26], ignore_index=True)
    del df25, df26

    print(f"Raw combined rows: {len(df):,}")
    df = df.dropna(subset=["State", "District", "Commodity", "Arrival_Date", "Modal_Price"])
    df["Modal_Price"] = pd.to_numeric(df["Modal_Price"], errors="coerce")
    df = df[(df["Modal_Price"] >= 100.0) & (df["Modal_Price"] <= 150000.0)].copy()

    df["Arrival_Date"] = pd.to_datetime(df["Arrival_Date"], errors="coerce")
    df = df.dropna(subset=["Arrival_Date"])
    df["Variety"] = df["Variety"].fillna("Other").astype(str)
    df["State"] = df["State"].astype(str).str.strip()
    df["District"] = df["District"].astype(str).str.strip()
    df["Commodity"] = df["Commodity"].astype(str).str.strip()
    df["Month"] = df["Arrival_Date"].dt.month.astype(np.int8)
    df["Year"] = df["Arrival_Date"].dt.year.astype(np.int16)

    # Filter out extreme per-commodity outliers (keep 1st-99th percentile per commodity)
    q01 = df.groupby("Commodity")["Modal_Price"].transform(lambda s: s.quantile(0.01))
    q99 = df.groupby("Commodity")["Modal_Price"].transform(lambda s: s.quantile(0.99))
    df = df[(df["Modal_Price"] >= q01) & (df["Modal_Price"] <= q99)].copy()
    print(f"Cleaned rows: {len(df):,}")

    max_date = df["Arrival_Date"].max()
    latest_cutoff = max_date - pd.Timedelta(days=60)
    prior_cutoff = max_date - pd.Timedelta(days=120)
    print(f"Date range: {df['Arrival_Date'].min().date()} -> {max_date.date()}")

    print("Computing hierarchical mandi lookup tables...")
    commodity_stats = summarize_stats(df, ["Commodity"], latest_cutoff, prior_cutoff)
    commodity_state_stats = summarize_stats(df, ["Commodity", "State"], latest_cutoff, prior_cutoff)

    # Monthly medians for seasonality lookup (only combinations with >= 5 samples)
    csm = (
        df.groupby(["Commodity", "State", "Month"], observed=True)["Modal_Price"]
        .agg(["median", "count"])
        .reset_index()
    )
    csm = csm[csm["count"] >= 5]
    commodity_state_month = {
        f"{r.Commodity.lower()}||{r.State.lower()}||{int(r.Month)}": round(float(r.median), 2)
        for r in csm.itertuples(index=False)
    }

    cm = (
        df.groupby(["Commodity", "Month"], observed=True)["Modal_Price"]
        .agg(["median", "count"])
        .reset_index()
    )
    cm = cm[cm["count"] >= 5]
    commodity_month = {
        f"{r.Commodity.lower()}||{int(r.Month)}": round(float(r.median), 2)
        for r in cm.itertuples(index=False)
    }

    stats_payload = {
        "max_date": str(max_date.date()),
        "total_rows_analyzed": int(len(df)),
        "commodities": sorted(df["Commodity"].unique().tolist()),
        "states": sorted(df["State"].unique().tolist()),
        "districts_by_state": (
            df.groupby("State")["District"].unique().apply(lambda x: sorted(x.tolist())).to_dict()
        ),
        "commodity_stats": commodity_stats,
        "commodity_state_stats": commodity_state_stats,
        "commodity_state_month": commodity_state_month,
        "commodity_month": commodity_month,
    }
    stats_path = PROCESSED_DIR / "mandi_stats.json"
    stats_path.write_text(json.dumps(stats_payload), encoding="utf-8")
    print(f"Saved {stats_path} ({stats_path.stat().st_size / 1e6:.2f} MB)")

    # Build stratified temporal train/test sample for sklearn regressor
    # Train: 2025 + Jan-Feb 2026 (up to 350,000 rows); Test: Mar-Apr 2026 (up to 80,000 rows)
    split_date = pd.Timestamp("2026-03-01")
    train_pool = df[df["Arrival_Date"] < split_date]
    test_pool = df[df["Arrival_Date"] >= split_date]

    train_sample = train_pool.sample(n=min(350_000, len(train_pool)), random_state=42)
    test_sample = test_pool.sample(n=min(80_000, len(test_pool)), random_state=42)

    np.savez_compressed(
        PROCESSED_DIR / "mandi_train_test.npz",
        X_train_cat=train_sample[["Commodity", "State", "District", "Variety"]].to_numpy(dtype=str),
        X_train_num=train_sample[["Month", "Year"]].to_numpy(dtype=np.float32),
        y_train=train_sample["Modal_Price"].to_numpy(dtype=np.float32),
        X_test_cat=test_sample[["Commodity", "State", "District", "Variety"]].to_numpy(dtype=str),
        X_test_num=test_sample[["Month", "Year"]].to_numpy(dtype=np.float32),
        y_test=test_sample["Modal_Price"].to_numpy(dtype=np.float32),
    )
    print(f"Saved mandi_train_test.npz (train={len(train_sample):,}, test={len(test_sample):,})")


if __name__ == "__main__":
    main()
