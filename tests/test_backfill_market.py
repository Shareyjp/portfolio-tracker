import contextlib
from datetime import date, datetime, timedelta
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import backfill_market as backfill
import pt


def history_through(last, count=45):
    day = date.fromisoformat(last)
    days = []
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= timedelta(days=1)
    return [(day, 1 + i / 1000) for i, day in enumerate(reversed(days))]


class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "daily.dat"
        self.config = self.root / "portfolio.json"
        self.config.write_text(json.dumps({
            "cash": 1234,
            "positions": [{"exchange": "SH", "code": "510760", "shares": 5000, "cost": 1.228}],
            "off_positions": [{"code": "017641", "shares": 0, "weekly_add": 100, "weekly_day": "Thu"}],
        }))
        self.position = pt.OffPosition(code="017641", shares=0)
        self.old = {
            "v": 1, "trade_date": "2026-09-30", "ts": "2026-10-06T11:17:07+08:00",
            "market_data_only": True, "cash": None, "total_value": None,
            "rows": [{"symbol": "SH510760", "price": 1.234}],
            "off_rows": [{"symbol": "OF004253", "price": 3.1924, "nav_date": "2026-09-30"}],
            "missing_nav_symbols": ["OF017641"],
        }
        self.path.write_bytes((pt.encode_daily_record(self.old) + "\n").encode())

    def run_main(self, *args):
        output = io.StringIO()
        now = datetime(2026, 10, 8, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        with patch("sys.argv", ["backfill_market.py", "--config", str(self.config),
                                "--file", str(self.path), *args]), \
                patch.object(pt, "_now_cn", return_value=now), contextlib.redirect_stdout(output):
            result = backfill.main()
        return result, output.getvalue()

    def test_tencent_unadjusted_history_requires_empty_adjustment_field(self):
        position = pt.Position(exchange="SH", code="512890", shares=0)

        def respond(url, **kwargs):
            self.assertIn("ifzq.gtimg.cn", url)
            response = Mock()
            fields = kwargs["params"]["param"].split(",")
            if fields != ["sh512890", "day", "", "", "240", ""]:
                payload = {"code": 1, "msg": "bad params", "data": {}}
            else:
                payload = {"code": 0, "data": {"sh512890": {
                    "day": [["2026-11-12", "1.225", "1.229"],
                            ["2026-11-13", "1.228", "1.245"]],
                    "qfqday": [["2026-11-13", "1.218", "1.235"]],
                }}}
            response.text = json.dumps(payload)
            return response

        with patch.object(backfill.requests, "get", side_effect=respond) as request:
            rows, source = backfill.fetch_history(position)
        self.assertEqual(request.call_count, 1)
        self.assertEqual(source, "tencent-history")
        self.assertEqual(rows, [("2026-11-12", 1.229), ("2026-11-13", 1.245)])

    def test_repairs_latest_day_without_new_days_and_is_idempotent(self):
        original, config = self.path.read_bytes(), self.config.read_bytes()
        nav = history_through("2026-09-30")
        with patch.object(backfill, "fetch_nav_history", return_value=(nav, [])), \
                patch.object(backfill, "fetch_history") as market:
            result, output = self.run_main("--end", "2026-09-30")
            market.assert_not_called()
            self.assertEqual(result, 0, output)
            rows = pt.load_daily_records(self.path)
            self.assertEqual(len(rows), 1)
            repaired = rows[0]
            self.assertEqual(repaired["missing_nav_symbols"], [])
            self.assertEqual(repaired["off_rows"][:-1], self.old["off_rows"])
            self.assertEqual(repaired["rows"], self.old["rows"])
            self.assertEqual(repaired["ts"], self.old["ts"])
            self.assertIsNone(repaired["cash"])
            added = repaired["off_rows"][-1]
            self.assertEqual(added["nav_date"], "2026-09-30")
            self.assertEqual(added["price"], nav[-1][1])
            self.assertAlmostEqual(added["ma30"], sum(v for _, v in nav[-30:]) / 30)
            self.assertIsNone(added["shares"])
            backups = list((self.root / "backups").rglob("daily.dat"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), original)
            first = self.path.read_bytes()
            self.assertEqual(self.run_main("--end", "2026-09-30")[0], 0)
            self.assertEqual(self.path.read_bytes(), first)
            self.assertEqual(len(list((self.root / "backups").rglob("daily.dat"))), 1)
        self.assertEqual(self.config.read_bytes(), config)

    def test_unpublished_nav_stays_missing_and_intraday_is_excluded(self):
        original = self.path.read_bytes()
        calendar = [("2026-09-30", 3842), ("2026-10-08", 3857)]
        with patch.object(backfill, "fetch_nav_history", return_value=(history_through("2026-09-29"), [])), \
                patch.object(backfill, "fetch_history", return_value=(calendar, "test")) as market:
            result, output = self.run_main()
        self.assertEqual(result, 0, output)
        self.assertEqual(market.call_count, 1)
        self.assertIn("[NAV WAIT] OF017641 缺失日期=2026-09-30", output)
        self.assertIn("已取得净值最新=2026-09-29", output)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list((self.root / "backups").rglob("daily.dat")), [])

    def test_dry_run_does_not_write_repairs(self):
        original = self.path.read_bytes()
        with patch.object(backfill, "fetch_nav_history", return_value=(history_through("2026-09-30"), [])):
            result, output = self.run_main("--end", "2026-09-30", "--dry-run")
        self.assertEqual(result, 0, output)
        self.assertIn("待回补确认净值 1 项", output)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list((self.root / "backups").rglob("daily.dat")), [])

    def test_append_preserves_old_bytes_and_never_applies_dca(self):
        previous = {**self.old, "trade_date": "2026-09-29", "missing_nav_symbols": []}
        original = (pt.encode_daily_record(previous) + "\n").encode()
        self.path.write_bytes(original)
        config = self.config.read_bytes()
        history = history_through("2026-09-30")
        with patch.object(backfill, "fetch_nav_history", return_value=(history, [])), \
                patch.object(backfill, "fetch_history", return_value=(history, "test")):
            result, output = self.run_main("--end", "2026-09-30")
        self.assertEqual(result, 0, output)
        self.assertTrue(self.path.read_bytes().startswith(original))
        rows = pt.load_daily_records(self.path)
        self.assertEqual([r["trade_date"] for r in rows], ["2026-09-29", "2026-09-30"])
        self.assertTrue(rows[-1]["market_data_only"])
        self.assertIsNone(rows[-1]["cash"])
        self.assertIsNone(rows[-1]["rows"][0]["shares"])
        self.assertEqual(self.config.read_bytes(), config)

    def test_repairs_preserve_unrelated_lines_and_backup_original(self):
        untouched = {"trade_date": "2026-09-29", "cash": 777, "off_rows": []}
        prefix = (pt.encode_daily_record(untouched) + "\r\n\r\n").encode()
        original = prefix + pt.encode_daily_record(self.old).encode()
        self.path.write_bytes(original)
        updates = backfill.repair_missing_nav(
            [self.old], {self.position.symbol: self.position},
            {self.position.symbol: history_through("2026-09-30")}, "now",
        )
        backup = backfill.write_records(self.path, original, [], updates)
        self.assertEqual(backup.read_bytes(), original)
        self.assertTrue(self.path.read_bytes().startswith(prefix))
        self.assertTrue(self.path.read_bytes().startswith(original))
        self.assertTrue(self.path.read_bytes().endswith(b"\n"))
        self.assertEqual(self.old["missing_nav_symbols"], [self.position.symbol])

    def test_concurrent_edit_is_preserved(self):
        original = self.path.read_bytes()
        self.path.write_bytes(original + b"\n")
        with self.assertRaisesRegex(RuntimeError, "发生变化"):
            backfill.write_records(self.path, original, [{"trade_date": "2026-10-08"}])
        self.assertEqual(self.path.read_bytes(), original + b"\n")
        self.assertEqual(list((self.root / "backups").rglob("daily.dat")), [])

    def test_real_account_records_are_not_repaired(self):
        record = {**self.old, "market_data_only": False, "cash": 1234}
        self.assertEqual(backfill.repair_missing_nav(
            [record], {self.position.symbol: self.position},
            {self.position.symbol: history_through("2026-09-30")}, "now"), {})

    def test_f10_recovers_missing_date_and_excludes_future_from_ma(self):
        primary = history_through("2026-09-29")
        response = Mock()
        response.json.return_value = {"ErrCode": 0, "TotalCount": 1, "Data": {
            "LSJZList": [{"FSRQ": "2026-09-30", "DWJZ": "1.1234"}]}}
        with patch.object(pt, "_fetch_off_nav_history", return_value=(primary, None)), \
                patch.object(backfill.requests, "get", return_value=response) as request:
            rows, warnings = backfill.fetch_nav_history(self.position, {"2026-09-30"})
        self.assertEqual(warnings, [])
        self.assertEqual(rows[-1], ("2026-09-30", 1.1234))
        self.assertEqual(request.call_args.kwargs["params"]["endDate"], "2026-09-30")
        row = backfill.market_row(self.position, rows + [("2026-10-08", 99)], "2026-09-30", "nav_history")
        self.assertEqual(row["price"], 1.1234)
        self.assertAlmostEqual(row["ma30"], sum(v for _, v in rows[-30:]) / 30)

    def test_f10_paginates_when_primary_fails(self):
        history = history_through("2026-09-30", 40)
        newest = list(reversed(history))
        responses = []
        for chunk in [newest[:20], newest[20:]]:
            response = Mock()
            response.json.return_value = {"ErrCode": 0, "TotalCount": 40, "Data": {
                "LSJZList": [{"FSRQ": day, "DWJZ": str(nav)} for day, nav in chunk]}}
            responses.append(response)
        with patch.object(pt, "_fetch_off_nav_history", return_value=([], "primary failed")), \
                patch.object(backfill.requests, "get", side_effect=responses) as request:
            rows, warnings = backfill.fetch_nav_history(self.position, {"2026-09-30"})
        self.assertEqual(rows, history)
        self.assertEqual(warnings, ["primary failed"])
        self.assertEqual([c.kwargs["params"]["pageIndex"] for c in request.call_args_list], [1, 2])

    def test_f10_error_keeps_usable_primary_history(self):
        primary = history_through("2026-09-29")
        response = Mock()
        response.json.return_value = {"ErrCode": 1, "ErrMsg": "unavailable"}
        with patch.object(pt, "_fetch_off_nav_history", return_value=(primary, None)), \
                patch.object(backfill.requests, "get", return_value=response):
            rows, warnings = backfill.fetch_nav_history(self.position, {"2026-09-30"})
        self.assertEqual(rows, primary)
        self.assertIn("unavailable", warnings[0])
        self.assertNotIn("2026-09-30", dict(rows))


if __name__ == "__main__":
    unittest.main()
