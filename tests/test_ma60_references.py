import contextlib
from datetime import date, datetime, timedelta
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from rich.console import Console

import pt
import record_store


def closes_through(last="2026-11-11", count=60, value=2.0):
    day = date.fromisoformat(last)
    rows = []
    while len(rows) < count:
        if day.weekday() < 5:
            rows.append((day.isoformat(), value))
        day -= timedelta(days=1)
    return sorted(rows)


class MA60ReferenceTests(unittest.TestCase):
    def setUp(self):
        pt._MA60_HISTORY_CACHE.clear()
        self.addCleanup(pt._MA60_HISTORY_CACHE.clear)
        self.pos = pt.Position("SH", "515180", 1500, 1.37, "中证红利")
        self.now = datetime(2026, 11, 12, 11, tzinfo=ZoneInfo("Asia/Shanghai"))

    def test_uses_latest_60_distinct_completed_days_not_intraday_or_future(self):
        history = closes_through(count=65)
        history[-1] = (history[-1][0], 3.0)
        history += [history[-1], ("2026-11-12", 999), ("2026-11-13", 999)]
        result = pt.ma60_reference_values(list(reversed(history)), "2026-11-11")
        expected = (59 * 2 + 3) / 60
        self.assertAlmostEqual(result["ma60"], expected)
        self.assertAlmostEqual(result["ma60_lower"], expected * 0.97)
        self.assertAlmostEqual(result["ma60_upper"], expected * 1.05)
        self.assertEqual(result["ma60_date"], "2026-11-11")

    def test_59_observations_do_not_produce_a_fake_60_day_average(self):
        result = pt.ma60_reference_values(closes_through(count=59), "2026-11-11")
        for field in pt.MA60_REFERENCE_FIELDS:
            self.assertIsNone(result[field])
        self.assertIn("59日", result["ma60_error"])

    def test_invalid_prices_are_not_accepted_as_valid_observations(self):
        for invalid in (float("nan"), float("inf"), 0, -1):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                pt.ma60_reference_values(closes_through(value=invalid), "2026-11-11")

    def test_qfq_history_overrides_old_raw_ma_and_live_price_without_changing_holdings(self):
        other = {"symbol": "SZ159338", "ma5": 1.1, "ma10": 1.2, "ma30": 1.3}
        row = {"symbol": self.pos.symbol, "price": 9, "shares": 1500,
               "ma5": 9, "ma10": 9, "ma30": 9}
        snapshot = {"rows": [row, dict(other)]}
        with patch.object(pt, "fetch_kline", return_value=(closes_through(value=1), None)) as fetch:
            pt.attach_ma60_references(snapshot, [self.pos, pt.Position("SZ", "159338", 1)], now=self.now)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(row["ma60"], 1)
        self.assertEqual((row["price"], row["shares"]), (9, 1500))
        self.assertNotIn("ma5", row)
        self.assertEqual(snapshot["rows"][1], other)

    def test_intraday_cache_is_reused_but_after_close_uses_new_completed_day(self):
        snapshot = {"rows": [{"symbol": self.pos.symbol}]}
        history = closes_through() + [("2026-11-12", 8)]
        with patch.object(pt, "fetch_kline", return_value=(history, None)) as fetch:
            pt.attach_ma60_references(snapshot, [self.pos], now=self.now)
            pt.attach_ma60_references(snapshot, [self.pos], now=self.now)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(snapshot["rows"][0]["ma60"], 2)
            pt.attach_ma60_references(snapshot, [self.pos], now=self.now.replace(hour=16))
            self.assertEqual(fetch.call_count, 2)
            self.assertAlmostEqual(snapshot["rows"][0]["ma60"], (59 * 2 + 8) / 60)
            self.assertEqual(snapshot["rows"][0]["ma60_date"], "2026-11-12")

    def test_new_calendar_day_refreshes_qfq_even_if_completed_cutoff_is_unchanged(self):
        snapshot = {"rows": [{"symbol": self.pos.symbol}]}
        with patch.object(pt, "fetch_kline", side_effect=[
            (closes_through(value=2), None), (closes_through(value=1.9), None)
        ]) as fetch:
            pt.attach_ma60_references(snapshot, [self.pos], now=self.now.replace(day=11, hour=16))
            pt.attach_ma60_references(snapshot, [self.pos], now=self.now)
        self.assertEqual(fetch.call_count, 2)
        self.assertAlmostEqual(snapshot["rows"][0]["ma60"], 1.9)

    def test_provider_failure_clears_values_and_preserves_zero_share_watch_item(self):
        position = pt.Position("SH", "512890", 0)
        row = {"symbol": position.symbol, "shares": 0, "ma60": 5, "ma60_lower": 4}
        with patch.object(pt, "fetch_kline", return_value=([], "offline")):
            pt.attach_ma60_references({"rows": [row]}, [position], now=self.now)
        self.assertIsNone(row["ma60"])
        self.assertIsNone(row["ma60_lower"])
        self.assertEqual(row["shares"], 0)
        self.assertIn("offline", row["ma60_error"])

    def test_eastmoney_klines_plural_and_qfq_request(self):
        response = Mock()
        response.json.return_value = {"data": {"klines": ["2026-11-11,1.5,1.6,1.7,1.4"]}}
        with patch.object(pt.requests, "get", return_value=response) as request:
            self.assertEqual(pt.fetch_kline_eastmoney(self.pos), [("2026-11-11", 1.6)])
        self.assertEqual(request.call_args.kwargs["params"]["fqt"], 1)

    def test_empty_eastmoney_response_falls_back_to_tencent(self):
        response = Mock()
        response.json.return_value = {"data": None}
        with patch.object(pt.requests, "get", return_value=response), \
                patch.object(pt, "fetch_kline_tencent", return_value=closes_through()) as fallback:
            rows, error = pt.fetch_kline(self.pos, "auto")
        self.assertEqual(len(rows), 60)
        self.assertIsNone(error)
        fallback.assert_called_once()

    def test_terminal_labels_each_group_correctly_without_losing_or_duplicating_rows(self):
        cfg = pt.PortfolioConfig(500, [self.pos, pt.Position("SZ", "159338", 100)], [])
        snapshot = pt.compute_snapshot(cfg, {
            "SH515180": {"price": 2, "preclose": 2},
            "SZ159338": {"price": 1, "preclose": 1},
        })
        snapshot["rows"][0].update(pt.ma60_reference_values(closes_through(), "2026-11-11"))
        snapshot["rows"][1].update({"ma5": 1, "ma10": 1, "ma30": 1})
        output = io.StringIO()
        Console(file=output, width=230, color_system=None).print(pt.render_table(snapshot))
        text = output.getvalue()
        self.assertEqual(text.count("SH515180"), 1)
        self.assertEqual(text.count("SZ159338"), 1)
        self.assertIn("MA60-3%", text)
        self.assertIn("MA60+5%", text)
        self.assertIn("MA30", text)
        self.assertIn("1.940", text)
        self.assertIn("2.100", text)
        self.assertIn("2026-11-11", text)

    def test_close_adds_missing_references_once_and_does_not_mutate_account(self):
        with tempfile.TemporaryDirectory() as root:
            config = Path(root) / "portfolio.json"
            path = Path(root) / "data/daily.jsonl"
            config.write_text(json.dumps({"cash": 500, "positions": [{
                "exchange": "SH", "code": "515180", "shares": 1500, "cost": 1.37}]}))
            original = config.read_bytes()
            old = {"trade_date": "2026-11-12", "ts": "2026-11-12T15:05:00+08:00",
                   "cash": 500, "rows": [{"symbol": "SH515180", "price": 2,
                                            "ma5": 9, "ma10": 9, "ma30": 9}]}
            record_store.append_record(path, old)
            args = pt.build_parser().parse_args([
                "close", "--config", str(config), "--out", str(path),
                "--quiet", "--no-apply-off-add"])
            with patch.object(pt, "_now_cn", return_value=self.now.replace(hour=16)), \
                    patch.object(pt.market_calendar, "latest_completed_day", return_value="2026-11-12"), \
                    patch.object(pt, "fetch_quotes", return_value=({
                        "SH515180": {"price": 2, "preclose": 2, "quote_time": "2026-11-12T15:00:00+08:00"}}, None)), \
                    patch.object(pt, "fetch_kline", return_value=(closes_through("2026-11-12"), None)), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(pt.cmd_close(args), 0)
                self.assertEqual(pt.cmd_close(args), 0)
            self.assertEqual(config.read_bytes(), original)
            entries, issues = record_store.read_entries(path)
            self.assertFalse(issues)
            self.assertEqual(len(entries), 2)
            row = record_store.load_records(path)[-1]["rows"][0]
            self.assertEqual(row["ma60"], 2)
            self.assertEqual(row["ma60_date"], "2026-11-12")
            self.assertNotIn("ma30", row)
            self.assertEqual(entries[0][1], old)


if __name__ == "__main__":
    unittest.main()
