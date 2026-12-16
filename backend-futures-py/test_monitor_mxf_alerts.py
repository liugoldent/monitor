"""Offline checks for paired H2/H3 P&L in guerrilla notifications."""
from datetime import datetime
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.dict(os.environ, {'MONGO_URI': 'mongodb://localhost'}):
    import monitor_mxf as monitor


class GuerrillaAlertTests(unittest.TestCase):
    def test_l_notifications_use_only_dedicated_webhook(self):
        url = "https://example.invalid/L"
        with patch.dict(os.environ, {monitor.L_WEBHOOK_ENV: url}), patch.object(
                monitor.requests, "post") as post:
            monitor.notify_l_entry("L500 模擬交易")
            post.assert_called_once_with(url, json={"content": "L500 模擬交易"}, timeout=5)
            post.return_value.raise_for_status.assert_called_once()
            del os.environ[monitor.L_WEBHOOK_ENV]
            with self.assertRaises(RuntimeError):
                monitor.notify_l_entry("no fallback")
            self.assertEqual(post.call_count, 1)

    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.h3 = directory / 'h_trade.csv'
        self.h2 = directory / 'h2_trade.csv'
        self.enterContext(patch.multiple(monitor, H_TRADE_CSV_PATH=self.h3, H2_TRADE_CSV_PATH=self.h2))

    def write_trades(self, path, rows):
        path.write_text('timestamp,action,side,price,pnl,quantity\n' + rows, encoding='utf-8')

    def test_both_crossing_notifications_include_h2_and_h3(self):
        bar = datetime(2026, 12, 3, 20, 53, tzinfo=monitor.TZ)
        stamp = int(bar.timestamp() * 1000)
        symbol = monitor.GOODWAY_GUERRILLA_SYMBOLS[0]
        self.write_trades(self.h3, '2026-12-03 20:50:00,enter,bull,41479,,1\n')
        self.write_trades(self.h2, '2026-12-03 20:50:00,enter,bear,41360,,1\n')
        with patch.object(monitor, 'read_latest_mxf_close', return_value=(bar, 41092.0)):
            goodway = monitor.GoodwayGuerrillaAlerts()
            goodway.observe({symbol: {stamp - 60000: {'high': -1035}}})
            goodway.observe({symbol: {stamp: {'high': -1116}}})
            mxf_value = monitor.MxfValueGuerrillaAlerts()
            mxf_value.observe_snapshot({'mtx_bvav': -2001}, bar)

        for alerts in (goodway, mxf_value):
            self.assertEqual(len(alerts.pending), 1)
            message = alerts.pending[0]
            self.assertIn('H3 單口未實現損益：-387.00 點（多單，進場 41479）', message)
            self.assertIn('H2 單口未實現損益：+268.00 點（空單，進場 41360）', message)

    def test_h2_line_remains_visible_when_flat_or_missing(self):
        with patch.object(monitor, 'read_latest_mxf_close', return_value=None):
            self.assertIn('H2 單口未實現損益：無交易紀錄', monitor.build_goodway_market_context())
            self.write_trades(self.h2, '2026-12-03 20:50:00,exiting,bear,41360,,1\n')
            self.assertIn('H2 單口未實現損益：空手', monitor.build_goodway_market_context())

    def test_rollover_only_marks_positions_open_before_switch(self):
        self.write_trades(self.h3, '2026-12-14 08:47:00,enter,bear,37537,,1\n')
        self.write_trades(self.h2, '2026-12-15 08:45:00,enter,bull,37383,,1\n')
        config = self.h3.with_name('換月.json')
        bar = datetime(2026, 12, 15, 8, 45)
        with patch.object(monitor, 'read_latest_mxf_close', return_value=(bar, 37500.0)):
            for points, pnl in [('100', '+137.00'), ('-100', '-63.00'), ('0', '+37.00')]:
                config.write_text('{"生效時間":"2026-12-15 08:45:00","換月點數":' + points + '}', encoding='utf-8')
                message = monitor.build_goodway_market_context()
                self.assertIn('H3 單口未實現損益：' + pnl, message)
                self.assertIn('H2 單口未實現損益：+117.00', message)
                self.assertEqual('換月價差' in message, points != '0')

    def test_zero_crossing_uses_corrected_entries_from_latest_trade_rows(self):
        bar = datetime(2026, 12, 4, 9, 51, tzinfo=monitor.TZ)
        self.write_trades(self.h2, '2026-12-04 09:14:01,enter,bear,42112,,1\n')
        self.write_trades(self.h3, '2026-12-04 08:46:09,enter,bear,42331,,1\n')
        alerts = monitor.MxfValueGuerrillaAlerts()
        with patch.object(monitor, 'read_latest_mxf_close', return_value=(bar, 42202.0)):
            self.assertIn('進場 42112', monitor.build_goodway_market_context())
            alerts.observe_snapshot({'mtx_bvav': -217}, bar)
            self.write_trades(self.h2, '2026-12-04 09:14:01,exiting,bull,42112,4730,1\n'
                                       '2026-12-04 09:14:01,enter,bear,42132,,1\n')
            self.write_trades(self.h3, '2026-12-04 08:46:09,exiting,bull,42331,8520,1\n'
                                       '2026-12-04 08:46:09,enter,bear,42343,,1\n')
            alerts.observe_snapshot({'mtx_bvav': 39, 'time': '2026-12-04 09:52:00'}, bar)
        self.assertEqual(len(alerts.pending), 1)
        self.assertIn('H3 單口未實現損益：+141.00 點（空單，進場 42343）', alerts.pending[0])
        self.assertIn('H2 單口未實現損益：-70.00 點（空單，進場 42132）', alerts.pending[0])
