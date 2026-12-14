"""
Fetch open-source Indian agricultural mandi price and farmer negotiation datasets
from Hugging Face into backend/ml/data/raw/ using streaming HTTP downloads.
"""

from pathlib import Path
import requests

BASE_DIR = Path(__file__).resolve().parent
RAW_DIR = BASE_DIR / "data" / "raw"
RAW_DIR.mkdir(parents=True, exist_ok=True)

FILES = [
    (
        "https://huggingface.co/datasets/StackOverflowed512/indian-farmer-negotiation-data/resolve/main/data/train.jsonl",
        RAW_DIR / "negotiation_train.jsonl",
    ),
    (
        "https://huggingface.co/datasets/Devapriyaraja/mandi-india-daily-prices-2001-2026/resolve/main/data/mandi_daily_by_year/mandi_daily_2026.parquet",
        RAW_DIR / "mandi_daily_2026.parquet",
    ),
    (
        "https://huggingface.co/datasets/Devapriyaraja/mandi-india-daily-prices-2001-2026/resolve/main/data/mandi_daily_by_year/mandi_daily_2025.parquet",
        RAW_DIR / "mandi_daily_2025.parquet",
    ),
]


def download_file(url: str, dest: Path) -> None:
    if dest.exists() and dest.stat().st_size > 100_000:
        print(f"Skipping existing {dest.name} ({dest.stat().st_size / 1e6:.2f} MB)")
        return

    print(f"Downloading {dest.name}...")
    tmp = dest.with_suffix(dest.suffix + ".part")
    with requests.get(url, stream=True, timeout=60) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("content-length", 0))
        downloaded = 0
        with open(tmp, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 256):
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
        tmp.replace(dest)
    size_mb = dest.stat().st_size / (1024 * 1024)
    total_mb = total / (1024 * 1024) if total else size_mb
    print(f"  Saved {dest.name} ({size_mb:.2f} / {total_mb:.2f} MB)")


def main() -> None:
    for url, dest in FILES:
        download_file(url, dest)
    print("All datasets ready.")


if __name__ == "__main__":
    main()
