"""
Nightly Bundle Refresher for PriceEngine v2.

Fetches the latest daily Agmarknet records from data.gov.in (requires DATA_GOV_API_KEY),
safely deduplicates and applies price corrections into backend/ml/data/raw/live_daily_append.csv,
and atomically rebuilds & validates backend/app/artifacts/price_bundle.joblib via robinhood_pricing.py.
"""

from __future__ import annotations

import csv
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import joblib
import requests

ML_DIR = Path(__file__).resolve().parent
RAW_DIR = ML_DIR / "data" / "raw"
LIVE_CSV = RAW_DIR / "live_daily_append.csv"
BUNDLE_OUT = ML_DIR.parent / "app" / "artifacts" / "price_bundle.joblib"
RESOURCE_ID = "9ef84268-d588-465a-a308-a864a43d0070"
API_URL = f"https://api.data.gov.in/resource/{RESOURCE_ID}"

FIELDNAMES = [
    "State",
    "District",
    "Market",
    "Commodity",
    "Variety",
    "Arrival_Date",
    "Modal_Price",
]
OBS_KEY_FIELDS = [
    "State",
    "District",
    "Market",
    "Commodity",
    "Variety",
    "Arrival_Date",
]
REQUIRED_BUNDLE_KEYS = {"params", "bounds", "band", "names", "stores", "meta"}

DEFAULT_MAX_RECORDS = 10000
DEFAULT_BATCH_SIZE = 1000
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_READ_TIMEOUT = 60.0
DEFAULT_MAX_RETRIES = 4
DEFAULT_BACKOFF_BASE = 2.0
DEFAULT_BACKOFF_MAX = 30.0
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

logger = logging.getLogger("refresh_live_bundle")


@dataclass
class FetchStats:
    fetched: int = 0
    valid: int = 0
    malformed_skipped: int = 0
    pages: int = 0


@dataclass
class RefreshStats:
    fetched: int = 0
    appended: int = 0
    corrected: int = 0
    duplicates_skipped: int = 0
    malformed_skipped: int = 0
    total_csv_rows: int = 0
    pages: int = 0


def _redact_secret(text: str, secret: str) -> str:
    redacted = str(text)
    if secret:
        redacted = redacted.replace(secret, "***REDACTED***")
    redacted = re.sub(r"(api[-_]?key=)[^&\s'\"]+", r"\1***REDACTED***", redacted, flags=re.IGNORECASE)
    return redacted


def _parse_positive_price(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    raw = str(value).strip().replace(",", "")
    if not raw:
        return None
    try:
        parsed = float(raw)
    except ValueError:
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def _prices_equal(a: str, b: str) -> bool:
    pa = _parse_positive_price(a)
    pb = _parse_positive_price(b)
    if pa is not None and pb is not None:
        return math.isclose(pa, pb, rel_tol=1e-9, abs_tol=1e-6)
    return a.strip() == b.strip()


def _normalize_record(record: Any) -> dict[str, str] | None:
    if not isinstance(record, dict):
        return None

    mapped = {
        "State": str(record.get("state") or "").strip(),
        "District": str(record.get("district") or "").strip(),
        "Market": str(record.get("market") or "").strip(),
        "Commodity": str(record.get("commodity") or "").strip(),
        "Variety": str(record.get("variety") or "").strip(),
        "Arrival_Date": str(record.get("arrival_date") or "").strip(),
        "Modal_Price": str(record.get("modal_price") or "").strip(),
    }
    if not mapped["Commodity"] or not mapped["State"] or not mapped["Arrival_Date"]:
        return None
    price = _parse_positive_price(mapped["Modal_Price"])
    if price is None:
        return None
    return mapped


def _obs_key(row: dict[str, str]) -> tuple[str, ...]:
    return tuple(row.get(k, "").strip() for k in OBS_KEY_FIELDS)


def _retry_after_seconds(resp: requests.Response, default_delay: float, max_delay: float) -> float:
    raw = resp.headers.get("Retry-After") if getattr(resp, "headers", None) else None
    if raw:
        try:
            delay = float(str(raw).strip())
            if math.isfinite(delay) and delay >= 0:
                return min(delay, max_delay)
        except ValueError:
            pass
    return min(default_delay, max_delay)


def _request_page_with_retry(
    session: requests.Session,
    api_key: str,
    limit: int,
    offset: int,
    *,
    url: str = API_URL,
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
    read_timeout: float = DEFAULT_READ_TIMEOUT,
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_base: float = DEFAULT_BACKOFF_BASE,
    backoff_max: float = DEFAULT_BACKOFF_MAX,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[Any]:
    params = {"api-key": api_key, "format": "json", "limit": limit, "offset": offset}
    timeout = (connect_timeout, read_timeout)

    for attempt in range(max_retries + 1):
        try:
            resp = session.get(url, params=params, headers=DEFAULT_HEADERS, timeout=timeout)
        except (
            requests.exceptions.ReadTimeout,
            requests.exceptions.ConnectTimeout,
            requests.exceptions.ConnectionError,
        ) as exc:
            err_msg = _redact_secret(str(exc), api_key)
            if attempt >= max_retries:
                logger.error(
                    "data.gov.in request failed after %d retries (offset=%d, limit=%d): %s",
                    max_retries,
                    offset,
                    limit,
                    err_msg,
                )
                raise RuntimeError(
                    f"data.gov.in request failed at offset={offset} after {max_retries} retries: {err_msg}"
                ) from exc
            delay = min(backoff_base * (2 ** attempt), backoff_max)
            logger.warning(
                "Transient API error at offset=%d (attempt %d/%d): %s; retrying in %.1fs",
                offset,
                attempt + 1,
                max_retries + 1,
                err_msg,
                delay,
            )
            sleep_fn(delay)
            continue

        status = resp.status_code
        if status in RETRYABLE_STATUS_CODES:
            if attempt >= max_retries:
                logger.error(
                    "data.gov.in returned HTTP %d after %d retries (offset=%d, limit=%d)",
                    status,
                    max_retries,
                    offset,
                    limit,
                )
                raise RuntimeError(
                    f"data.gov.in returned HTTP {status} at offset={offset} after {max_retries} retries"
                )
            delay = _retry_after_seconds(resp, backoff_base * (2 ** attempt), backoff_max)
            logger.warning(
                "Retryable HTTP %d from data.gov.in at offset=%d (attempt %d/%d); retrying in %.1fs",
                status,
                offset,
                attempt + 1,
                max_retries + 1,
                delay,
            )
            sleep_fn(delay)
            continue

        if status >= 400:
            logger.error(
                "Non-retryable HTTP %d from data.gov.in at offset=%d (limit=%d); aborting.",
                status,
                offset,
                limit,
            )
            try:
                resp.raise_for_status()
            except requests.exceptions.HTTPError as exc:
                raise RuntimeError(
                    f"Non-retryable HTTP {status} from data.gov.in at offset={offset}: "
                    f"{_redact_secret(str(exc), api_key)}"
                ) from exc

        try:
            payload = resp.json()
        except ValueError as exc:
            raise RuntimeError(
                f"Malformed non-JSON response from data.gov.in at offset={offset}"
            ) from exc

        if not isinstance(payload, dict):
            raise RuntimeError(
                f"Malformed API payload from data.gov.in at offset={offset}: expected JSON object"
            )
        if str(payload.get("status", "")).strip().lower() == "error":
            msg = _redact_secret(str(payload.get("message", "unknown API error")), api_key)
            raise RuntimeError(f"data.gov.in API reported error at offset={offset}: {msg}")
        if "records" not in payload or not isinstance(payload["records"], list):
            raise RuntimeError(
                f"Malformed API payload from data.gov.in at offset={offset}: missing 'records' list"
            )

        return payload["records"]

    raise RuntimeError(f"Exhausted retries requesting data.gov.in at offset={offset}")


def fetch_all_records(
    api_key: str,
    *,
    max_records: int = DEFAULT_MAX_RECORDS,
    batch_size: int = DEFAULT_BATCH_SIZE,
    session: requests.Session | None = None,
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
    read_timeout: float = DEFAULT_READ_TIMEOUT,
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_base: float = DEFAULT_BACKOFF_BASE,
    backoff_max: float = DEFAULT_BACKOFF_MAX,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[list[dict[str, str]], FetchStats]:
    if max_records <= 0:
        return [], FetchStats()
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")

    own_session = session is None
    http = session or requests.Session()
    if own_session:
        http.headers.update(DEFAULT_HEADERS)
    valid_rows: list[dict[str, str]] = []
    stats = FetchStats()
    offset = 0

    try:
        while stats.fetched < max_records:
            page_limit = min(batch_size, max_records - stats.fetched)
            recs = _request_page_with_retry(
                http,
                api_key,
                limit=page_limit,
                offset=offset,
                connect_timeout=connect_timeout,
                read_timeout=read_timeout,
                max_retries=max_retries,
                backoff_base=backoff_base,
                backoff_max=backoff_max,
                sleep_fn=sleep_fn,
            )
            stats.pages += 1

            if not recs:
                logger.info("Pagination ended: empty page at offset=%d (total fetched=%d)", offset, stats.fetched)
                break

            page_valid = 0
            page_malformed = 0
            for raw in recs:
                normalized = _normalize_record(raw)
                if normalized is None:
                    page_malformed += 1
                else:
                    valid_rows.append(normalized)
                    page_valid += 1

            stats.fetched += len(recs)
            stats.valid += page_valid
            stats.malformed_skipped += page_malformed
            logger.info(
                "Fetched page %d (offset=%d, received=%d, valid=%d, malformed=%d, total_fetched=%d/%d)",
                stats.pages,
                offset,
                len(recs),
                page_valid,
                page_malformed,
                stats.fetched,
                max_records,
            )

            if len(recs) < page_limit:
                logger.info("Pagination ended: short page (%d < %d) at offset=%d", len(recs), page_limit, offset)
                break
            offset += len(recs)
    finally:
        if own_session:
            http.close()

    return valid_rows, stats


def merge_records_into_csv(
    records: list[dict[str, str]],
    csv_path: Path = LIVE_CSV,
    *,
    fetch_stats: FetchStats | None = None,
) -> RefreshStats:
    """
    Merge normalized records into CSV atomically using observation key
    (State, District, Market, Commodity, Variety, Arrival_Date).

    - Identical observation + identical price -> skipped as duplicate.
    - Same observation + different positive price -> updated in place as a correction.
    - Unseen observation -> appended.
    """
    stats = RefreshStats(
        fetched=fetch_stats.fetched if fetch_stats else len(records),
        malformed_skipped=fetch_stats.malformed_skipped if fetch_stats else 0,
        pages=fetch_stats.pages if fetch_stats else 0,
    )

    rows_by_key: dict[tuple[str, ...], dict[str, str]] = {}
    if csv_path.exists():
        with open(csv_path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                cleaned = {k: str(row.get(k) or "").strip() for k in FIELDNAMES}
                if cleaned["Commodity"] and cleaned["Modal_Price"]:
                    rows_by_key[_obs_key(cleaned)] = cleaned

    for rec in records:
        key = _obs_key(rec)
        existing = rows_by_key.get(key)
        if existing is None:
            rows_by_key[key] = {k: rec.get(k, "") for k in FIELDNAMES}
            stats.appended += 1
        elif _prices_equal(existing["Modal_Price"], rec["Modal_Price"]):
            stats.duplicates_skipped += 1
        else:
            existing["Modal_Price"] = rec["Modal_Price"]
            stats.corrected += 1

    stats.total_csv_rows = len(rows_by_key)

    if stats.appended == 0 and stats.corrected == 0:
        logger.info(
            "No CSV changes needed (fetched=%d, duplicates=%d, malformed=%d, existing_rows=%d)",
            stats.fetched,
            stats.duplicates_skipped,
            stats.malformed_skipped,
            stats.total_csv_rows,
        )
        return stats

    csv_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            newline="",
            encoding="utf-8",
            dir=csv_path.parent,
            prefix=f".{csv_path.stem}.",
            suffix=".tmp.csv",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            writer = csv.DictWriter(tmp_file, fieldnames=FIELDNAMES)
            writer.writeheader()
            writer.writerows(rows_by_key.values())
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, csv_path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    logger.info(
        "Atomically updated %s (appended=%d, corrected=%d, duplicates=%d, malformed=%d, total_rows=%d)",
        csv_path,
        stats.appended,
        stats.corrected,
        stats.duplicates_skipped,
        stats.malformed_skipped,
        stats.total_csv_rows,
    )
    return stats


def fetch_latest_data_gov(
    api_key: str,
    max_records: int = DEFAULT_MAX_RECORDS,
    *,
    csv_path: Path = LIVE_CSV,
    batch_size: int = DEFAULT_BATCH_SIZE,
    session: requests.Session | None = None,
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
    read_timeout: float = DEFAULT_READ_TIMEOUT,
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_base: float = DEFAULT_BACKOFF_BASE,
    backoff_max: float = DEFAULT_BACKOFF_MAX,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> RefreshStats:
    records, fetch_stats = fetch_all_records(
        api_key,
        max_records=max_records,
        batch_size=batch_size,
        session=session,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
        max_retries=max_retries,
        backoff_base=backoff_base,
        backoff_max=backoff_max,
        sleep_fn=sleep_fn,
    )
    if not records:
        logger.warning(
            "No valid live records fetched (pages=%d, raw_fetched=%d, malformed=%d); existing CSV preserved.",
            fetch_stats.pages,
            fetch_stats.fetched,
            fetch_stats.malformed_skipped,
        )
        return RefreshStats(
            fetched=fetch_stats.fetched,
            malformed_skipped=fetch_stats.malformed_skipped,
            pages=fetch_stats.pages,
        )
    return merge_records_into_csv(records, csv_path=csv_path, fetch_stats=fetch_stats)


def validate_bundle(bundle_path: Path) -> dict[str, Any]:
    if not bundle_path.exists():
        raise RuntimeError(f"Built bundle missing at {bundle_path}")
    size = bundle_path.stat().st_size
    if size <= 0:
        raise RuntimeError(f"Built bundle is empty at {bundle_path}")

    bundle = joblib.load(bundle_path)
    if not isinstance(bundle, dict):
        raise RuntimeError("Built bundle is not a dictionary")
    missing = REQUIRED_BUNDLE_KEYS - set(bundle.keys())
    if missing:
        raise RuntimeError(f"Built bundle missing required keys: {sorted(missing)}")
    if not isinstance(bundle.get("stores"), dict) or not bundle["stores"]:
        raise RuntimeError("Built bundle 'stores' is empty or invalid")
    names = bundle.get("names")
    if not isinstance(names, dict) or not names.get("Commodity"):
        raise RuntimeError("Built bundle 'names.Commodity' is empty or invalid")
    meta = bundle.get("meta")
    if not isinstance(meta, dict) or not meta.get("data_through"):
        raise RuntimeError("Built bundle 'meta.data_through' is missing")
    band = bundle.get("band")
    if not isinstance(band, dict):
        raise RuntimeError("Built bundle 'band' is missing or invalid")
    for key in ("base_global", "c"):
        val = band.get(key)
        if not isinstance(val, (int, float)) or not math.isfinite(float(val)) or float(val) <= 0:
            raise RuntimeError(f"Built bundle 'band.{key}' is non-finite or invalid: {val!r}")
    return meta


def collect_data_files(raw_dir: Path = RAW_DIR, live_csv: Path = LIVE_CSV) -> list[str]:
    files = [str(p) for p in sorted(raw_dir.glob("mandi_daily_*.parquet"))]
    if live_csv.exists() and live_csv.stat().st_size > 0:
        files.append(str(live_csv))
    return files


def rebuild_bundle_atomically(
    data_files: list[str],
    bundle_out: Path = BUNDLE_OUT,
    *,
    runner: Callable[..., Any] = subprocess.run,
    validator: Callable[[Path], dict[str, Any]] = validate_bundle,
) -> dict[str, Any]:
    if not data_files:
        raise RuntimeError("No historical parquet or live CSV data files available to build bundle")

    bundle_out.parent.mkdir(parents=True, exist_ok=True)
    had_existing = bundle_out.exists()
    tmp_fd, tmp_name = tempfile.mkstemp(
        dir=bundle_out.parent,
        prefix=f".{bundle_out.stem}.",
        suffix=".tmp.joblib",
    )
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)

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
        str(tmp_path),
    ]

    started = time.monotonic()
    logger.info("Starting atomic bundle rebuild with %d input file(s) -> temp %s", len(data_files), tmp_path.name)
    try:
        runner(cmd, check=True)
        meta = validator(tmp_path)
        size_mb = tmp_path.stat().st_size / 1e6
        os.replace(tmp_path, bundle_out)
        elapsed = time.monotonic() - started
        updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        logger.info(
            "Bundle rebuilt & replaced atomically: %s (%.2f MB, data_through=%s, built_rows=%s, duration=%.2fs, updated_at=%s)",
            bundle_out,
            size_mb,
            meta.get("data_through"),
            meta.get("built_rows"),
            elapsed,
            updated_at,
        )
        return meta
    except Exception:
        elapsed = time.monotonic() - started
        logger.exception(
            "Bundle rebuild/validation failed after %.2fs; previous production bundle retained=%s",
            elapsed,
            had_existing,
        )
        raise
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def run_refresh(
    api_key: str,
    *,
    max_records: int = DEFAULT_MAX_RECORDS,
    raw_dir: Path = RAW_DIR,
    live_csv: Path = LIVE_CSV,
    bundle_out: Path = BUNDLE_OUT,
) -> dict[str, Any] | None:
    run_started = time.monotonic()
    logger.info("Nightly mandi price refresh started (max_records=%d)", max_records)
    try:
        stats = fetch_latest_data_gov(api_key, max_records=max_records, csv_path=live_csv)
    except Exception:
        logger.exception(
            "Live API fetch failed; live CSV unchanged and previous production bundle retained=%s",
            bundle_out.exists(),
        )
        raise

    logger.info(
        "Live fetch summary: fetched=%d, appended=%d, corrected=%d, duplicates_skipped=%d, malformed_skipped=%d, total_csv_rows=%d",
        stats.fetched,
        stats.appended,
        stats.corrected,
        stats.duplicates_skipped,
        stats.malformed_skipped,
        stats.total_csv_rows,
    )

    # Always attempt bundle rebuild after a successful fetch — even when appended == 0 —
    # so recovery runs rebuild after a prior run appended CSV rows and then failed during build.
    data_files = collect_data_files(raw_dir=raw_dir, live_csv=live_csv)
    if not data_files:
        logger.warning(
            "No dataset files available after fetch; skipping build (previous bundle retained=%s)",
            bundle_out.exists(),
        )
        return None

    meta = rebuild_bundle_atomically(data_files, bundle_out=bundle_out)
    logger.info("Nightly mandi price refresh completed in %.2fs", time.monotonic() - run_started)
    return meta


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    api_key = os.environ.get("DATA_GOV_API_KEY", "").strip()
    if not api_key:
        logger.info("DATA_GOV_API_KEY not set; skipping live fetch.")
        return

    max_records_env = os.environ.get("DATA_GOV_MAX_RECORDS", "").strip()
    max_records = int(max_records_env) if max_records_env else DEFAULT_MAX_RECORDS
    run_refresh(api_key, max_records=max_records)


if __name__ == "__main__":
    main()
