from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from orderflow_edge_lab import core_voltarget_forward, cross_asset_trend_forward, mexc_history


class CoreSourceBlockerTests(unittest.TestCase):
    def test_missing_exact_mexc_series_blocks_both_cli_reports(self):
        def fetch(symbol, interval, *_):
            if symbol == "DASH_USDT":
                raise mexc_history.MexcHistoryCoverageError(symbol, interval, 0)
            return pd.DataFrame()

        for watch, main in (
            ("crypto_trend_core_v1", cross_asset_trend_forward.main),
            ("crypto_trend_core_voltarget_v1", core_voltarget_forward.main),
        ):
            with self.subTest(watch=watch), tempfile.TemporaryDirectory() as work:
                output = Path(work) / "nested" / "report.json"
                with (
                    patch.object(mexc_history, "fetch_mexc_futures_klines", side_effect=fetch) as candles,
                    patch("orderflow_edge_lab.basis_convergence.fetch_mexc_funding_history",
                          return_value={"funding_rate": pd.Series(dtype=float)}),
                    contextlib.redirect_stdout(io.StringIO()) as stdout,
                ):
                    result = main([
                        "--config", f"config/{watch}.json", "--output", str(output),
                        "--as-of", "2026-11-13T09:59:59Z",
                    ])
                self.assertEqual(result, 2)
                self.assertFalse(output.exists())
                diagnostic = json.loads(output.with_suffix(".data-blocked.json").read_text(encoding="utf-8"))
                self.assertEqual(diagnostic, json.loads(stdout.getvalue()))
                self.assertEqual(diagnostic["status"], "BLOCKED_SOURCE_COVERAGE")
                self.assertEqual(diagnostic["symbol"], "DASH_USDT")
                self.assertEqual(diagnostic["interval"], "8h")
                self.assertEqual(diagnostic["candle_count"], 0)
                self.assertFalse(diagnostic["forward_scored"])
                self.assertNotIn("daily_returns", diagnostic)
                self.assertEqual(candles.call_args.args[:2], ("DASH_USDT", "8h"))

    def test_official_delisting_blocks_both_books_before_research_fetch(self):
        for watch, main in (
            ("crypto_trend_core_v1", cross_asset_trend_forward.main),
            ("crypto_trend_core_voltarget_v1", core_voltarget_forward.main),
        ):
            with self.subTest(watch=watch), tempfile.TemporaryDirectory() as work:
                output = Path(work) / "report.json"
                with (
                    patch.object(mexc_history, "fetch_mexc_futures_klines") as candles,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    result = main([
                        "--config", f"config/{watch}.json", "--output", str(output),
                        "--as-of", "2026-11-13T10:00:00Z",
                    ])
                candles.assert_not_called()
                self.assertEqual(result, 2)
                self.assertFalse(output.exists())
                diagnostic = json.loads(output.with_suffix(".data-blocked.json").read_text(encoding="utf-8"))
                self.assertEqual(diagnostic["status"], "BLOCKED_SOURCE_DELISTED")
                self.assertEqual(diagnostic["delisted_at_utc"], "2026-11-13T10:00:00+00:00")
                self.assertTrue(diagnostic["source_notice_url"].startswith("https://www.mexc.com/announcements/article/"))
                self.assertFalse(diagnostic["forward_scored"])

    def test_empty_exchange_payload_reports_typed_coverage_error(self):
        payload = {"data": {key: [] for key in ("time", "open", "high", "low", "close", "vol")}}
        with patch.object(mexc_history, "_request_json", return_value=payload):
            with self.assertRaises(mexc_history.MexcHistoryCoverageError) as caught:
                mexc_history.fetch_mexc_futures_klines(
                    "DASH_USDT", "8h", "2026-05-01", "2026-12-06", request_pause_seconds=0,
                )
        self.assertEqual(caught.exception.candle_count, 0)


if __name__ == "__main__":
    unittest.main()
