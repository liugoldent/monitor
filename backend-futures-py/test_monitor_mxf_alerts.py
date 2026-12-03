"""Offline checks for paired H2/H3 P&L in guerrilla notifications."""
from datetime import datetime
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.dict(os.environ, {'MONGO_URI': 'mongodb://localhost'}):
    import monitor_mxf as monitor


class GuerrillaAlertTests(unittest.TestCase):
    def test_both_crossing_notifications_include_h2_and_h3(self):
        bar = datetime(2026, 12, 3, 20, 53, tzinfo=monitor.TZ)
        stamp = int(bar.timestamp() * 1000)
        symbol = monitor.GOODWAY_GUERRILLA_SYMBOLS[0]
        directory = self.enterContext(TemporaryDirectory())
        ledger = Path(directory) / 'api_key3.sqlite'
        with closing(sqlite3.connect(ledger)) as db, db:
            db.execute('CREATE TABLE api_key3_curves (id INTEGER PRIMARY KEY, payload TEXT)')
            db.execute('INSERT INTO api_key3_curves VALUES (1, ?)', (json.dumps({
                'h3': {'direction': 1, 'entry': '41479'},
                'h2': {'direction': -1, 'entry': '41360'},
            }),))
        with (patch.object(monitor, 'read_latest_mxf_close', return_value=(bar, 41092.0)),
              patch.object(monitor, 'API_KEY3_LEDGER_PATH', ledger)):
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
        for curve, expected in (({'direction': 0, 'entry': None}, '空手'), (None, '無交易紀錄')):
            with (self.subTest(expected=expected),
                  patch.object(monitor, 'read_latest_mxf_close', return_value=None),
                  patch.object(monitor, 'read_api_key3_curves', return_value={'h2': curve})):
                self.assertIn(f'H2 單口未實現損益：{expected}', monitor.build_goodway_market_context())
