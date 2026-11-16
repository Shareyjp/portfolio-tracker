from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

import pt


class DashboardTests(unittest.TestCase):
    def test_reference_table_confirmed_nav_label_and_config_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'account.json'
            config.write_text(json.dumps({
                'cash': 500,
                'positions': [
                    {'exchange': 'SH', 'code': '512890', 'shares': 0},
                    {'exchange': 'SZ', 'code': '159338', 'shares': 100},
                ],
                'off_positions': [{'code': '004253', 'shares': 10}],
            }))
            before = config.read_bytes()
            day = date.fromisoformat(pt._effective_trade_date_for_close(pt._now_cn()))
            history = []
            while len(history) < 60:
                if day.weekday() < 5:
                    history.append((day.isoformat(), 2.0))
                day -= timedelta(days=1)
            quotes = {symbol: {'price': 2.0, 'preclose': 1.9}
                      for symbol in ['SH512890', 'SZ159338', 'SH000001']}
            off = {'OF004253': {'price': 3.0, 'preclose': 2.9,
                                'price_source': 'nav_f10', 'nav_date': history[0][0]}}
            pt._MA60_HISTORY_CACHE.clear()
            self.addCleanup(pt._MA60_HISTORY_CACHE.clear)
            with patch.dict('os.environ', {'CONFIG': str(config)}), \
                    patch.object(pt, 'fetch_quotes', return_value=(quotes, None)), \
                    patch.object(pt, 'fetch_off_quotes', return_value=(off, None)), \
                    patch.object(pt, 'fetch_kline', return_value=(history, None)), \
                    patch('streamlit_autorefresh.st_autorefresh', return_value=0):
                app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'streamlit_app.py'))
                app.run(timeout=30)
                self.assertFalse(app.exception, str(app.exception))
                self.assertEqual(len(app.dataframe), 2)
                reference = app.dataframe[1].value
                self.assertEqual(reference.iloc[0]['代码'], 'SH512890')
                self.assertAlmostEqual(reference.iloc[0]['MA60+5%'], 2.1)
                self.assertIn('截止日期', reference.columns)
                self.assertIn('Off(nav)', [metric.label for metric in app.metric])
                self.assertEqual(config.read_bytes(), before)
                other = config.with_name('other.json')
                other.write_text(before.decode().replace('500', '900'))
                app.sidebar.text_input[0].set_value(str(other)).run()
                self.assertFalse(app.exception, str(app.exception))
                self.assertEqual(len(app.session_state['history']), 1)
                self.assertEqual(app.session_state['history'][0]['V'], 1100)
                quotes.pop('SZ159338')
                app.run()
                self.assertFalse(app.exception, str(app.exception))
                self.assertEqual(next(m.value for m in app.metric if m.label == '场内资产'), '未知')
                self.assertTrue(app.warning)
                app.sidebar.text_input[0].set_value(str(config.with_name('missing.json'))).run()
                self.assertFalse(app.exception, str(app.exception))
                self.assertTrue(app.error)
                self.assertFalse(app.dataframe)


if __name__ == '__main__':
    unittest.main()
