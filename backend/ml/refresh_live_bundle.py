"""
Nightly Bundle Refresher for PriceEngine v2.

Fetches the latest daily Agmarknet records from data.gov.in (requires DATA_GOV_API_KEY),
appends them to backend/ml/data/raw/live_daily_append.csv, and rebuilds
backend/app/artifacts/price_bundle.joblib using robinhood_pricing.py.
"""

from __future__ import annotations

import csv
import os
import subprocess
import sys
from pathlib import Path
import requests

ML_DIR = Path(__file__).resolve().parent
RAW_DIR = ML_DIR / "data" / "raw"
LIVE_CSV = RAW_DIR / "live_daily_append.csv"
BUNDLE_OUT = ML_DIR.parent / "app" / "artifacts" / "price_bundle.joblib"
RESOURCE_ID = "9ef84268-d588-465a-a308-a864a43d0070"


def fetch_latest_data_gov(api_key: str, max_records: int = 10000) -> int:
    url = f"https://api.data.gov.in/resource/{RESOURCE_ID}"
    all_rows: list[dict] = []
    offset = 0
    batch = 1000
    while offset < max_records:
        resp = requests.get(
            url,
            params={"api-key": api_key, "format": "json", "limit": batch, "offset": offset},
            timeout=30,
        )
        resp.raise_for_status()
        recs = resp.json().get("records", [])
        if not recs:
            break
        all_rows.extend(recs)
        if len(recs) < batch:
            break
        offset += batch

    if not all_rows:
        return 0

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    fieldnames = ["State", "District", "Market", "Commodity", "Variety", "Arrival_Date", "Modal_Price"]
    existing_keys: set[tuple[str, ...]] = set()
    if LIVE_CSV.exists():
        with open(LIVE_CSV, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                existing_keys.add(tuple(row.get(k, "") for k in fieldnames))

    new_rows = 0
    write_header = not LIVE_CSV.exists()
    with open(LIVE_CSV, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if write_header:
            writer.writeheader()
        for r in all_rows:
            mapped = {
                "State": str(r.get("state", "")).strip(),
                "District": str(r.get("district", "")).strip(),
                "Market": str(r.get("market", "")).strip(),
                "Commodity": str(r.get("commodity", "")).strip(),
                "Variety": str(r.get("variety", "")).strip(),
                "Arrival_Date": str(r.get("arrival_date", "")).strip(),
                "Modal_Price": str(r.get("modal_price", "")).strip(),
            }
            key = tuple(mapped[k] for k in fieldnames)
            if key not in existing_keys and mapped["Commodity"] and mapped["Modal_Price"]:
                writer.writerow(mapped)
                existing_keys.add(key)
                new_rows += 1
    return new_rows


def main() -> None:
    api_key = os.environ.get("DATA_GOV_API_KEY", "").strip()
    if not api_key:
        print("DATA_GOV_API_KEY not set; skipping live fetch.")
        return

    added = fetch_latest_data_gov(api_key)
    print(f"Fetched and appended {added} new daily Agmarknet rows -> {LIVE_CSV}")
    if added == 0:
        return

    data_files = [str(p) for p in sorted(RAW_DIR.glob("mandi_daily_*.parquet"))]
    data_files.append(str(LIVE_CSV))
    cmd = [
        sys.executable,
        str(ML_DIR / "robinhood_pricing.py"),
        "build",
        "--data",
        *data_files,
        "--start",
        "2025-10-01",
        "--keep-days",
        "365",
        "--dayfirst",
        "--out",
        str(BUNDLE_OUT),
    ]
    subprocess.run(cmd, check=True)


if __name__ == "__main__":
    main()
