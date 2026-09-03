from datetime import datetime
from unittest import TestCase
from unittest.mock import patch

import pt


class _Response:
    def __init__(self, text: str) -> None:
        self.content = text.encode("gb18030")

    def raise_for_status(self) -> None:
        return None


class OffQuoteTests(TestCase):
    def test_sina_intraday_estimate_is_parsed(self) -> None:
        response = (
            'var hq_str_fu_002834="华夏新锦绣混合C,10:42:00,2.6203,'
            '2.6207,2.6207,0.0802,-0.0153,2026-07-21,2.6799,2.2589";\n'
        )
        position = pt.OffPosition(code="002834", shares=100, cost=2.8)

        with (
            patch.object(pt.requests, "get", return_value=_Response(response)),
            patch.object(
                pt,
                "_now_cn",
                return_value=datetime.fromisoformat("2026-07-21T10:42:00+08:00"),
            ),
        ):
            quotes, errors = pt.fetch_off_quotes_sina([position])

        self.assertEqual(errors, [])
        quote = quotes["OF002834"]
        self.assertEqual(quote["price"], 2.6203)
        self.assertEqual(quote["preclose"], 2.6207)
        self.assertEqual(quote["pct"], -0.0153)
        self.assertEqual(quote["price_source"], "estimate_sina")

    def test_empty_sina_quote_can_fall_back_to_confirmed_nav(self) -> None:
        estimate = pt.OffPosition(code="002834", shares=100)
        qdii = pt.OffPosition(code="017641", shares=100)
        sina_quote = {
            estimate.symbol: {
                "price": 2.62,
                "price_source": "estimate_sina",
            }
        }
        nav_quote = {
            qdii.symbol: {
                "price": 1.66,
                "price_source": "nav_f10",
            }
        }

        with (
            patch.object(
                pt, "fetch_off_quotes_sina", return_value=(sina_quote, ["no qdii"])
            ),
            patch.object(
                pt, "fetch_off_quotes_eastmoney", return_value=(nav_quote, [])
            ) as fallback,
        ):
            quotes, error = pt.fetch_off_quotes([estimate, qdii], "auto")

        self.assertIsNone(error)
        self.assertEqual(set(quotes), {estimate.symbol, qdii.symbol})
        fallback.assert_called_once_with([qdii])

    def test_off_value_label_describes_quote_sources(self) -> None:
        estimate = {"price": 1.0, "price_source": "estimate_sina"}
        nav = {"price": 1.0, "price_source": "nav_f10"}

        self.assertEqual(pt._off_value_label([estimate]), "Off(est)")
        self.assertEqual(pt._off_value_label([nav]), "Off(nav)")
        self.assertEqual(pt._off_value_label([estimate, nav]), "Off(mix)")

    def test_fund_nav_history_computes_moving_averages(self) -> None:
        points = ",".join(
            '{"x": %d, "y": %.3f, "unitMoney": ""}'
            % (1735689600000 + i * 86400000, 1.0 + i * 0.01)
            for i in range(40)
        )
        response = _Response(f"var Data_netWorthTrend = [{points}];")
        position = pt.OffPosition(code="002834", shares=100)

        pt._OFF_NAV_HISTORY_CACHE.clear()
        with patch.object(pt.requests, "get", return_value=response):
            mas, errors = pt._compute_off_mas(
                [position],
                {
                    position.symbol: {
                        "price": 1.50,
                        "price_source": "estimate",
                    }
                },
            )

        self.assertEqual(errors, [])
        self.assertAlmostEqual(mas[position.symbol]["ma5"], 1.40, places=6)
        self.assertAlmostEqual(mas[position.symbol]["ma10"], 1.365, places=6)
        self.assertAlmostEqual(
            mas[position.symbol]["ma30"], 1.2583333333, places=6
        )
