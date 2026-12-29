import csv
import logging
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import joblib
import requests

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from ml import refresh_live_bundle as rlb  # noqa: E402


def _make_response(status_code: int = 200, json_data=None, headers=None, json_error: bool = False):
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.headers = headers or {}
    if json_error:
        resp.json.side_effect = ValueError("Invalid JSON")
    else:
        resp.json.return_value = json_data
    if status_code >= 400:
        err = requests.exceptions.HTTPError(
            f"{status_code} Client/Server Error for url: https://api.data.gov.in/resource/x?api-key=SUPER_SECRET_KEY"
        )
        resp.raise_for_status.side_effect = err
    else:
        resp.raise_for_status.return_value = None
    return resp


def _sample_record(
    state: str = "Madhya Pradesh",
    district: str = "Narsinghpur",
    market: str = "Narsinghpur APMC",
    commodity: str = "Wheat",
    variety: str = "Lokwan",
    arrival_date: str = "28/12/2026",
    modal_price: str = "2650",
) -> dict[str, str]:
    return {
        "state": state,
        "district": district,
        "market": market,
        "commodity": commodity,
        "variety": variety,
        "arrival_date": arrival_date,
        "modal_price": modal_price,
    }


def _valid_bundle_dict(data_through: str = "2026-12-28", built_rows: int = 123) -> dict:
    return {
        "params": {"anchor_window": 3, "fresh_window": 14, "stale_window": 60, "clip_k": 6.0},
        "bounds": {"cs": {"wheat||madhya pradesh": 2500.0}, "c": {"wheat": 2500.0}},
        "band": {"base": {}, "base_tier": {}, "base_global": 0.1, "scale": {}, "c": 1.0, "min_hw": 0.03},
        "names": {"Commodity": ["Wheat"], "State": ["Madhya Pradesh"]},
        "stores": {"L0": {"days": [], "P": [], "index": {}}},
        "meta": {"data_through": data_through, "built_rows": built_rows, "keep_days": 365},
    }


class TestRefreshLiveBundle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.csv_path = self.tmp_dir / "live_daily_append.csv"
        self.bundle_path = self.tmp_dir / "price_bundle.joblib"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _read_csv_rows(self) -> list[dict[str, str]]:
        if not self.csv_path.exists():
            return []
        with open(self.csv_path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def test_01_successful_api_fetch_uses_session_and_split_timeout(self) -> None:
        session = MagicMock(spec=requests.Session)
        session.get.return_value = _make_response(200, {"records": [_sample_record()]})

        stats = rlb.fetch_latest_data_gov(
            "test-key",
            max_records=100,
            batch_size=50,
            csv_path=self.csv_path,
            session=session,
            connect_timeout=7.5,
            read_timeout=45.0,
        )

        self.assertEqual(stats.fetched, 1)
        self.assertEqual(stats.appended, 1)
        self.assertEqual(stats.corrected, 0)
        self.assertEqual(stats.duplicates_skipped, 0)
        self.assertEqual(session.get.call_count, 1)
        _, kwargs = session.get.call_args
        self.assertEqual(kwargs["timeout"], (7.5, 45.0))
        self.assertEqual(kwargs["headers"]["Accept"], "application/json")
        self.assertIn("Mozilla/5.0", kwargs["headers"]["User-Agent"])
        self.assertEqual(kwargs["params"]["limit"], 50)
        self.assertEqual(kwargs["params"]["offset"], 0)
        rows = self._read_csv_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Modal_Price"], "2650")

    def test_02_read_timeout_retries_with_backoff_and_succeeds(self) -> None:
        session = MagicMock(spec=requests.Session)
        session.get.side_effect = [
            requests.exceptions.ReadTimeout("Read timed out. (read timeout=60)"),
            requests.exceptions.ReadTimeout("Read timed out. (read timeout=60)"),
            _make_response(200, {"records": [_sample_record()]}),
        ]
        sleeps: list[float] = []

        stats = rlb.fetch_latest_data_gov(
            "test-key",
            csv_path=self.csv_path,
            session=session,
            max_retries=3,
            backoff_base=2.0,
            sleep_fn=sleeps.append,
        )

        self.assertEqual(stats.appended, 1)
        self.assertEqual(session.get.call_count, 3)
        self.assertEqual(sleeps, [2.0, 4.0])

    def test_03_api_failure_after_exhausting_retries_preserves_csv(self) -> None:
        # Seed existing CSV row
        rlb.merge_records_into_csv(
            [rlb._normalize_record(_sample_record(arrival_date="27/12/2026", modal_price="2600"))],
            csv_path=self.csv_path,
        )
        before = self.csv_path.read_text(encoding="utf-8")

        session = MagicMock(spec=requests.Session)
        session.get.side_effect = requests.exceptions.ReadTimeout(
            "Read timed out for api-key=MY_SECRET_TOKEN_123"
        )
        sleeps: list[float] = []

        with self.assertRaises(RuntimeError) as ctx:
            rlb.fetch_latest_data_gov(
                "MY_SECRET_TOKEN_123",
                csv_path=self.csv_path,
                session=session,
                max_retries=2,
                backoff_base=1.0,
                sleep_fn=sleeps.append,
            )

        self.assertNotIn("MY_SECRET_TOKEN_123", str(ctx.exception))
        self.assertIn("***REDACTED***", str(ctx.exception))
        self.assertEqual(session.get.call_count, 3)  # initial + 2 retries
        self.assertEqual(sleeps, [1.0, 2.0])
        self.assertEqual(self.csv_path.read_text(encoding="utf-8"), before)

    def test_04_http_429_5xx_retried_and_401_not_retried(self) -> None:
        session = MagicMock(spec=requests.Session)
        session.get.side_effect = [
            _make_response(429, headers={"Retry-After": "3"}),
            _make_response(503),
            _make_response(502),
            _make_response(200, {"records": [_sample_record()]}),
        ]
        sleeps: list[float] = []

        stats = rlb.fetch_latest_data_gov(
            "test-key",
            csv_path=self.csv_path,
            session=session,
            max_retries=4,
            backoff_base=2.0,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(stats.appended, 1)
        self.assertEqual(session.get.call_count, 4)
        self.assertEqual(sleeps, [3.0, 4.0, 8.0])

        # Permanent 401 must fail immediately without retrying or leaking secret
        session_401 = MagicMock(spec=requests.Session)
        session_401.get.return_value = _make_response(401)
        sleeps_401: list[float] = []
        with self.assertRaises(RuntimeError) as ctx:
            rlb.fetch_latest_data_gov(
                "SUPER_SECRET_KEY",
                csv_path=self.csv_path,
                session=session_401,
                max_retries=4,
                sleep_fn=sleeps_401.append,
            )
        self.assertEqual(session_401.get.call_count, 1)
        self.assertEqual(sleeps_401, [])
        self.assertNotIn("SUPER_SECRET_KEY", str(ctx.exception))

    def test_05_empty_api_response_leaves_csv_untouched(self) -> None:
        session = MagicMock(spec=requests.Session)
        session.get.return_value = _make_response(200, {"records": []})

        stats = rlb.fetch_latest_data_gov("test-key", csv_path=self.csv_path, session=session)
        self.assertEqual(stats.fetched, 0)
        self.assertEqual(stats.appended, 0)
        self.assertFalse(self.csv_path.exists())

    def test_06_pagination_across_multiple_pages_and_max_records_clamp(self) -> None:
        page1 = [_sample_record(market=f"Mandi-{i}") for i in range(2)]
        page2 = [_sample_record(market=f"Mandi-{i}") for i in range(2, 4)]
        page3 = [_sample_record(market="Mandi-4")]

        session = MagicMock(spec=requests.Session)
        session.get.side_effect = [
            _make_response(200, {"records": page1}),
            _make_response(200, {"records": page2}),
            _make_response(200, {"records": page3}),
        ]

        stats = rlb.fetch_latest_data_gov(
            "test-key",
            max_records=5,
            batch_size=2,
            csv_path=self.csv_path,
            session=session,
        )

        self.assertEqual(stats.pages, 3)
        self.assertEqual(stats.fetched, 5)
        self.assertEqual(stats.appended, 5)
        offsets_and_limits = [
            (call.kwargs["params"]["offset"], call.kwargs["params"]["limit"])
            for call in session.get.call_args_list
        ]
        self.assertEqual(offsets_and_limits, [(0, 2), (2, 2), (4, 1)])

    def test_07_duplicate_record_detection_handles_numeric_equivalence(self) -> None:
        first = _sample_record(modal_price="2650")
        dup_same = _sample_record(modal_price="2650.0")
        session = MagicMock(spec=requests.Session)
        session.get.side_effect = [
            _make_response(200, {"records": [first]}),
            _make_response(200, {"records": [dup_same]}),
        ]

        s1 = rlb.fetch_latest_data_gov("test-key", csv_path=self.csv_path, session=session)
        s2 = rlb.fetch_latest_data_gov("test-key", csv_path=self.csv_path, session=session)

        self.assertEqual(s1.appended, 1)
        self.assertEqual(s2.appended, 0)
        self.assertEqual(s2.corrected, 0)
        self.assertEqual(s2.duplicates_skipped, 1)
        self.assertEqual(len(self._read_csv_rows()), 1)

    def test_08_corrected_price_updates_existing_observation_without_duplicating(self) -> None:
        old_hist = _sample_record(arrival_date="27/12/2026", modal_price="2600")
        orig = _sample_record(arrival_date="28/12/2026", modal_price="2650")
        corrected = _sample_record(arrival_date="28/12/2026", modal_price="2685")

        session = MagicMock(spec=requests.Session)
        session.get.side_effect = [
            _make_response(200, {"records": [old_hist, orig]}),
            _make_response(200, {"records": [corrected]}),
        ]

        rlb.fetch_latest_data_gov("test-key", csv_path=self.csv_path, session=session)
        s2 = rlb.fetch_latest_data_gov("test-key", csv_path=self.csv_path, session=session)

        self.assertEqual(s2.appended, 0)
        self.assertEqual(s2.corrected, 1)
        rows = self._read_csv_rows()
        self.assertEqual(len(rows), 2)
        by_date = {r["Arrival_Date"]: r["Modal_Price"] for r in rows}
        self.assertEqual(by_date["27/12/2026"], "2600")
        self.assertEqual(by_date["28/12/2026"], "2685")

    def test_09_zero_new_records_still_rebuilds_bundle(self) -> None:
        # Seed CSV already containing the exact API record (simulating prior build failure recovery)
        rlb.merge_records_into_csv([rlb._normalize_record(_sample_record())], csv_path=self.csv_path)
        zero_stats = rlb.RefreshStats(fetched=1, appended=0, corrected=0, duplicates_skipped=1, total_csv_rows=1)

        with (
            patch.object(rlb, "fetch_latest_data_gov", return_value=zero_stats),
            patch.object(rlb, "rebuild_bundle_atomically", return_value={"data_through": "2026-12-28"}) as mock_build,
        ):
            meta = rlb.run_refresh(
                "test-key",
                raw_dir=self.tmp_dir,
                live_csv=self.csv_path,
                bundle_out=self.bundle_path,
            )

        self.assertEqual(meta, {"data_through": "2026-12-28"})
        mock_build.assert_called_once()
        self.assertIn(str(self.csv_path), mock_build.call_args.args[0])

    def test_10_bundle_generation_failure_preserves_previous_artifact_and_cleans_temp(self) -> None:
        prev_bundle = _valid_bundle_dict(data_through="2026-12-27", built_rows=100)
        joblib.dump(prev_bundle, self.bundle_path)
        original_bytes = self.bundle_path.read_bytes()

        # Case A: subprocess build failure
        def fail_runner(cmd, check=True):
            out_path = Path(cmd[cmd.index("--out") + 1])
            out_path.write_bytes(b"partial-corrupt-data")
            raise subprocess.CalledProcessError(returncode=1, cmd=cmd)

        with self.assertRaises(subprocess.CalledProcessError):
            rlb.rebuild_bundle_atomically(["dummy.parquet"], bundle_out=self.bundle_path, runner=fail_runner)
        self.assertEqual(self.bundle_path.read_bytes(), original_bytes)
        self.assertEqual(list(self.tmp_dir.glob("*.tmp.joblib")), [])

        # Case B: subprocess exits 0 but writes corrupt/incomplete bundle
        def corrupt_runner(cmd, check=True):
            out_path = Path(cmd[cmd.index("--out") + 1])
            joblib.dump({"bad": "schema"}, out_path)

        with self.assertRaises(RuntimeError):
            rlb.rebuild_bundle_atomically(["dummy.parquet"], bundle_out=self.bundle_path, runner=corrupt_runner)
        self.assertEqual(self.bundle_path.read_bytes(), original_bytes)
        self.assertEqual(list(self.tmp_dir.glob("*.tmp.joblib")), [])

        # Case C: subprocess writes non-finite NaN conformal band (archive gap bug regression)
        def nan_band_runner(cmd, check=True):
            out_path = Path(cmd[cmd.index("--out") + 1])
            bad = _valid_bundle_dict(data_through="2026-12-28", built_rows=100)
            bad["band"]["base_global"] = float("nan")
            bad["band"]["c"] = float("nan")
            joblib.dump(bad, out_path)

        with self.assertRaises(RuntimeError):
            rlb.rebuild_bundle_atomically(["dummy.parquet"], bundle_out=self.bundle_path, runner=nan_band_runner)
        self.assertEqual(self.bundle_path.read_bytes(), original_bytes)
        self.assertEqual(list(self.tmp_dir.glob("*.tmp.joblib")), [])

    def test_11_successful_atomic_replacement_preserves_robinhood_cli_flags(self) -> None:
        prev_bundle = _valid_bundle_dict(data_through="2026-12-27", built_rows=100)
        joblib.dump(prev_bundle, self.bundle_path)
        captured_cmds: list[list[str]] = []

        def ok_runner(cmd, check=True):
            captured_cmds.append(list(cmd))
            out_path = Path(cmd[cmd.index("--out") + 1])
            joblib.dump(_valid_bundle_dict(data_through="2026-12-28", built_rows=150), out_path)

        meta = rlb.rebuild_bundle_atomically(
            ["a.parquet", "live_daily_append.csv"],
            bundle_out=self.bundle_path,
            runner=ok_runner,
        )

        self.assertEqual(meta["data_through"], "2026-12-28")
        loaded = joblib.load(self.bundle_path)
        self.assertEqual(loaded["meta"]["built_rows"], 150)
        self.assertEqual(list(self.tmp_dir.glob("*.tmp.joblib")), [])

        cmd = captured_cmds[0]
        self.assertEqual(cmd[2], "build")
        self.assertIn("--start", cmd)
        self.assertEqual(cmd[cmd.index("--start") + 1], "2025-10-01")
        self.assertIn("--keep-days", cmd)
        self.assertEqual(cmd[cmd.index("--keep-days") + 1], "365")
        self.assertIn("--dayfirst", cmd)
        self.assertNotEqual(cmd[cmd.index("--out") + 1], str(self.bundle_path))

    def test_12_malformed_api_responses_and_records_handled_safely(self) -> None:
        # Non-JSON body
        s_nonjson = MagicMock(spec=requests.Session)
        s_nonjson.get.return_value = _make_response(200, json_error=True)
        with self.assertRaises(RuntimeError):
            rlb.fetch_latest_data_gov("test-key", csv_path=self.csv_path, session=s_nonjson)

        # Missing 'records' key
        s_missing = MagicMock(spec=requests.Session)
        s_missing.get.return_value = _make_response(200, {"data": []})
        with self.assertRaises(RuntimeError):
            rlb.fetch_latest_data_gov("test-key", csv_path=self.csv_path, session=s_missing)

        # API status=error payload
        s_err = MagicMock(spec=requests.Session)
        s_err.get.return_value = _make_response(200, {"status": "error", "message": "Invalid key MY_SECRET"})
        with self.assertRaises(RuntimeError) as ctx:
            rlb.fetch_latest_data_gov("MY_SECRET", csv_path=self.csv_path, session=s_err)
        self.assertNotIn("MY_SECRET", str(ctx.exception))

        # Mixed valid and malformed records: only valid row persisted
        s_mixed = MagicMock(spec=requests.Session)
        s_mixed.get.return_value = _make_response(
            200,
            {
                "records": [
                    "not-a-dict",
                    _sample_record(commodity=""),
                    _sample_record(modal_price="N/A"),
                    _sample_record(modal_price="-100"),
                    _sample_record(arrival_date=""),
                    _sample_record(market="Good APMC", modal_price="2650"),
                ]
            },
        )
        stats = rlb.fetch_latest_data_gov("test-key", csv_path=self.csv_path, session=s_mixed)
        self.assertEqual(stats.fetched, 6)
        self.assertEqual(stats.malformed_skipped, 5)
        self.assertEqual(stats.appended, 1)
        rows = self._read_csv_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Market"], "Good APMC")

    def test_13_partial_pagination_failure_does_not_write_partial_csv(self) -> None:
        session = MagicMock(spec=requests.Session)
        session.get.side_effect = [
            _make_response(200, {"records": [_sample_record(market="P1-A"), _sample_record(market="P1-B")]}),
            requests.exceptions.ReadTimeout("timeout on page 2"),
            requests.exceptions.ReadTimeout("timeout on page 2"),
        ]
        with self.assertRaises(RuntimeError):
            rlb.fetch_latest_data_gov(
                "test-key",
                max_records=4,
                batch_size=2,
                max_retries=1,
                backoff_base=0.0,
                csv_path=self.csv_path,
                session=session,
                sleep_fn=lambda _: None,
            )
        self.assertFalse(self.csv_path.exists())

    def test_14_release_asset_sync_swaps_newer_and_rejects_older_corrupt_or_404(self) -> None:
        import asyncio
        from app.services.market_price_service import MarketPriceService

        initial_bundle = _valid_bundle_dict(data_through="2026-12-27", built_rows=100)
        joblib.dump(initial_bundle, self.bundle_path)
        svc = MarketPriceService(bundle_path=self.bundle_path)
        self.assertEqual(svc.engine.meta["data_through"], "2026-12-27")

        def _make_async_client(status_code: int, payload_bytes: bytes):
            mock_resp = MagicMock()
            mock_resp.status_code = status_code
            mock_resp.raise_for_status = MagicMock()
            if status_code >= 400 and status_code != 404:
                mock_resp.raise_for_status.side_effect = RuntimeError(f"HTTP {status_code}")

            async def _aiter_bytes(chunk_size=65536):
                if payload_bytes:
                    yield payload_bytes

            mock_resp.aiter_bytes = _aiter_bytes
            stream_cm = MagicMock()
            stream_cm.__aenter__ = lambda _self: asyncio.sleep(0, result=mock_resp)
            stream_cm.__aexit__ = lambda _self, *a: asyncio.sleep(0, result=False)

            mock_client = MagicMock()
            mock_client.stream.return_value = stream_cm
            client_cm = MagicMock()
            client_cm.__aenter__ = lambda _self: asyncio.sleep(0, result=mock_client)
            client_cm.__aexit__ = lambda _self, *a: asyncio.sleep(0, result=False)
            return client_cm

        def _dump_bytes(obj) -> bytes:
            p = self.tmp_dir / "_src.joblib"
            joblib.dump(obj, p)
            return p.read_bytes()

        # 1. 404 keeps current bundle
        with patch("app.services.market_price_service.httpx.AsyncClient", return_value=_make_async_client(404, b"")):
            updated = asyncio.run(svc.refresh_from_url("https://example.invalid/price_bundle.joblib"))
        self.assertFalse(updated)
        self.assertEqual(svc.engine.meta["data_through"], "2026-12-27")

        # 2. Corrupt bytes rejected cleanly
        with patch("app.services.market_price_service.httpx.AsyncClient", return_value=_make_async_client(200, b"not-a-joblib")):
            updated = asyncio.run(svc.refresh_from_url("https://example.invalid/price_bundle.joblib"))
        self.assertFalse(updated)
        self.assertEqual(svc.engine.meta["data_through"], "2026-12-27")

        # 3. Older remote bundle ignored
        older = _dump_bytes(_valid_bundle_dict(data_through="2026-12-20", built_rows=90))
        with patch("app.services.market_price_service.httpx.AsyncClient", return_value=_make_async_client(200, older)):
            updated = asyncio.run(svc.refresh_from_url("https://example.invalid/price_bundle.joblib"))
        self.assertFalse(updated)
        self.assertEqual(svc.engine.meta["data_through"], "2026-12-27")

        # 4. Newer valid bundle atomically replaces disk & reloads in-memory engine
        newer = _dump_bytes(_valid_bundle_dict(data_through="2026-12-28", built_rows=150))
        with patch("app.services.market_price_service.httpx.AsyncClient", return_value=_make_async_client(200, newer)):
            updated = asyncio.run(svc.refresh_from_url("https://example.invalid/price_bundle.joblib"))
        self.assertTrue(updated)
        self.assertEqual(svc.engine.meta["data_through"], "2026-12-28")
        self.assertEqual(joblib.load(self.bundle_path)["meta"]["built_rows"], 150)
        self.assertEqual(list(self.tmp_dir.glob("*.dl.joblib")), [])


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    unittest.main(verbosity=2)
