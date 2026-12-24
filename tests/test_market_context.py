import datetime as dt
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from download_market_context import (  # noqa: E402
    align_oi_archives,
    calculate_exchange_netflow,
    chunk_date_range,
    is_regular_five_minute_day,
    metric_date_from_key,
    normalize_metric_rows,
    utc_day_end_ms,
)


class MarketContextHelperTests(unittest.TestCase):
    def test_date_chunks_are_inclusive_contiguous_and_bounded(self):
        chunks = chunk_date_range(
            dt.date(2024, 1, 30), dt.date(2024, 2, 3), chunk_days=2
        )
        self.assertEqual(
            chunks,
            [
                (dt.date(2024, 1, 30), dt.date(2024, 1, 31)),
                (dt.date(2024, 2, 1), dt.date(2024, 2, 2)),
                (dt.date(2024, 2, 3), dt.date(2024, 2, 3)),
            ],
        )

    def test_date_chunks_reject_nonpositive_size(self):
        with self.assertRaises(ValueError):
            chunk_date_range(dt.date(2024, 1, 1), dt.date(2024, 1, 1), 0)

    def test_metric_archive_date_is_parsed_from_daily_key(self):
        self.assertEqual(
            metric_date_from_key(
                "data/futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-2024-02-29.zip"
            ),
            dt.date(2024, 2, 29),
        )
        self.assertIsNone(metric_date_from_key("BTCUSDT-metrics-2024-02.zip"))

    def test_utc_day_end_includes_last_millisecond(self):
        self.assertEqual(
            utc_day_end_ms(dt.date(2024, 1, 1)),
            1704153599999,
        )

    def test_open_interest_archives_align_to_latest_common_day(self):
        start = dt.date(2024, 1, 1)
        common = dt.date(2024, 1, 2)
        end = dt.date(2024, 1, 3)
        aligned_end, aligned = align_oi_archives(
            {
                "BTCUSDT": [(start, "btc-1"), (common, "btc-2"), (end, "btc-3")],
                "DOGEUSDT": [(start, "doge-1"), (common, "doge-2")],
            },
            start,
        )
        self.assertEqual(aligned_end, common)
        self.assertEqual(len(aligned["BTCUSDT"]), 2)
        self.assertEqual(len(aligned["DOGEUSDT"]), 2)

    def test_open_interest_archives_reject_interior_gaps(self):
        start = dt.date(2024, 1, 1)
        with self.assertRaises(RuntimeError):
            align_oi_archives(
                {
                    "BTCUSDT": [(start, "btc-1"), (dt.date(2024, 1, 3), "btc-3")],
                    "ETHUSDT": [(start, "eth-1"), (dt.date(2024, 1, 3), "eth-3")],
                },
                start,
            )

    def test_open_interest_rows_are_sorted_before_validation(self):
        rows = [
            {"create_time": "2024-04-01 00:05:00", "symbol": "DOGEUSDT"},
            {"create_time": "2024-04-01 00:00:00", "symbol": "DOGEUSDT"},
        ]
        normalized = normalize_metric_rows(rows, "DOGEUSDT", dt.date(2024, 4, 1), "sample.zip")
        self.assertEqual(
            [row["create_time"] for row in normalized],
            ["2024-04-01 00:00:00", "2024-04-01 00:05:00"],
        )

    def test_open_interest_rows_reject_duplicate_timestamps(self):
        rows = [
            {"create_time": "2024-04-01 00:00:00", "symbol": "DOGEUSDT"},
            {"create_time": "2024-04-01 00:00:00", "symbol": "DOGEUSDT"},
        ]
        with self.assertRaises(RuntimeError):
            normalize_metric_rows(rows, "DOGEUSDT", dt.date(2024, 4, 1), "sample.zip")

    def test_unsorted_full_day_normalizes_to_regular_five_minute_series(self):
        start = dt.datetime(2024, 4, 1)
        rows = [
            {
                "create_time": (start + dt.timedelta(minutes=5 * index)).strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
                "symbol": "DOGEUSDT",
            }
            for index in reversed(range(288))
        ]
        normalized = normalize_metric_rows(rows, "DOGEUSDT", start.date(), "sample.zip")
        self.assertTrue(is_regular_five_minute_day(normalized))
        self.assertFalse(is_regular_five_minute_day(normalized[:-1]))

    def test_exchange_netflow_is_inflow_minus_outflow(self):
        self.assertEqual(calculate_exchange_netflow("12.50", "7.25"), "5.25")
        self.assertEqual(calculate_exchange_netflow("2", "5"), "-3")

    def test_exchange_netflow_preserves_missing_or_invalid_values_as_blank(self):
        self.assertEqual(calculate_exchange_netflow(None, "5"), "")
        self.assertEqual(calculate_exchange_netflow("bad", "5"), "")


if __name__ == "__main__":
    unittest.main()
