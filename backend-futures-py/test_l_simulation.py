"""Offline L trade journal checks. No live webhooks or production CSV writes."""
import csv
import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from l_simulation import EntryStats, HEADER, LEVELS, LSimulation


class PaperTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.chips = self.folder / "mxf_value.csv"
        self.prices = self.folder / "webhook_data_1min.csv"
        self.chips.write_text("time,mtx_bvav\n2026-12-01 09:00:00,0\n")
        self.prices.write_text("Record Time,Symbol,Timeframe,TradingView Time,Open\n")
        self.messages = []
        self.poll(0)

    def poll(self, minute, send=None):
        # Deliberately rebuild on each tick to check restart recovery.
        sim = LSimulation(self.folder, send or self.messages.append)
        sim.poll(datetime(2026, 12, 1, 9, minute))
        return json.loads(sim.state.read_text(encoding="utf-8"))

    def signal(self, minute, value):
        with self.chips.open("a") as f:
            f.write(f"2026-12-01 09:{minute:02}:00,{value}\n")

    def bar(self, minute, price, symbol="MXF1!"):
        with self.prices.open("a") as f:
            f.write(f"2026-12-01 09:{minute+1:02}:00,{symbol},1,2026-12-01 09:{minute:02}:00,{price}\n")

    def rows(self, level):
        with (self.folder / f"l{level}_trade.csv").open(newline="") as f:
            return list(csv.DictReader(f))

    def test_cross_equal_pending_duplicate_and_reversal(self):
        self.signal(1, 500)
        self.signal(2, 501)
        self.bar(2, 39999)
        self.bar(3, 10000, "other")
        self.bar(3, 40000)
        self.assertEqual(len(self.poll(3)["pending"]), 1)
        self.assertFalse(self.messages)
        self.poll(4)
        self.signal(4, 0)
        self.signal(5, 999)
        self.bar(6, 40100)
        self.poll(7)
        self.assertEqual(len(self.messages), 1)
        self.signal(7, -500)
        self.signal(8, -1801)
        self.bar(9, 39900)
        self.poll(10)
        self.poll(10)
        rows = self.rows(500)
        self.assertEqual([r["action"] for r in rows], ["enter", "exiting", "enter"])
        self.assertEqual(rows[1]["pnl"], "-1000")
        self.assertEqual(rows[1]["timestamp"], rows[2]["timestamp"])
        self.assertEqual(self.rows(1800)[0]["side"], "bear")
        self.assertFalse((self.folder / "l2300_trade.csv").exists())
        self.assertEqual(len(self.messages), 3)

    def test_missing_file_many_signals_and_short_pnl(self):
        self.prices.unlink()
        self.signal(1, 2500)
        self.signal(2, -2500)
        self.assertEqual(len(self.poll(3)["pending"]), 6)
        self.prices.write_text("Record Time,Symbol,Timeframe,TradingView Time,Open\n")
        self.bar(4, 41000)
        self.poll(5)
        self.assertEqual(len(self.messages), 3)
        self.signal(5, 2400)
        self.bar(6, 40800)
        self.poll(7)
        for n in LEVELS:
            self.assertEqual(self.rows(n)[1]["pnl"], "2000")
            self.assertEqual(self.rows(n)[2]["side"], "bull")
        self.assertEqual(len(self.messages), 6)

    def test_failure_retries_alert_without_duplicate_trade(self):
        self.signal(1, 600)
        self.bar(2, 40100)
        data = self.poll(3, Mock(side_effect=TimeoutError))
        self.assertEqual(len(data["alerts"]), 1)
        self.poll(4)
        self.poll(5)
        self.assertEqual(len(self.rows(500)), 1)
        self.assertEqual(len(self.messages), 1)
        self.assertIn("L500", self.messages[0])

    def test_stop_after_csv_before_ack(self):
        self.signal(1, 600)
        self.bar(2, 40100)
        original = LSimulation._save

        def stop(sim, data):
            if data["alerts"]:
                raise OSError("interrupted")
            original(sim, data)

        with patch.object(LSimulation, "_save", stop), self.assertRaises(OSError):
            self.poll(3)
        self.poll(4)
        self.assertEqual(len(self.rows(500)), 1)
        self.assertEqual(len(self.messages), 1)

    def test_entry_status_per_level_batch_and_restart(self):
        for minute, value, price in [(1, 2500, 40000), (3, -2500, 39900), (5, 2500, 41300)]:
            self.signal(minute, value)
            self.bar(minute + 1, price)
        self.poll(7)
        self.assertIn("連輸 0 筆｜回撤 0 點", self.messages[0])
        self.assertIn("連輸 1 筆｜回撤 100 點", self.messages[3])
        self.assertIn("等待下單", self.messages[3])
        self.assertIn("連輸 2 筆｜回撤 1,500 點（15,000 元）", self.messages[6])
        self.assertIn("等待下單", self.messages[6])
        for message in self.messages[7:9]:
            self.assertIn("開始跟單", message)
        self.signal(8, -2500)
        self.bar(9, 41350)
        self.poll(10)
        self.assertIn("連輸 0 筆｜回撤 1,450 點", self.messages[-1])
        self.assertIn("持續跟單", self.messages[-1])
        self.signal(11, 2500)
        self.bar(12, 39900)
        self.poll(13)
        self.assertIn("回撤歸零，停止跟單，等待下單", self.messages[-1])

    def test_l500_requires_both_then_follows_until_peak(self):
        stats = EntryStats(500)
        for _ in range(7):
            stats.close(-1000)
        self.assertFalse(stats.following)
        stats.close(7000)
        for _ in range(6):
            stats.close(-3300)
        stats.close(-200)
        self.assertEqual(stats.status, "開始跟單")
        stats.close(0)
        self.assertEqual(stats.losses, 0)
        self.assertTrue(stats.following)
        stats.close(20001)
        self.assertFalse(stats.following)
        stats.close(-20000)
        self.assertEqual(stats.status, "等待下單")

    def test_bootstrap_from_existing_csv_silent_history(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp)
            for level in LEVELS:
                (p / f"l{level}_trade.csv").write_text(
                    HEADER + "\n2026-12-01 09:00:00,enter,bull,42000,,1\n")
            self.signal(1, -2500)
            self.bar(2, 41900)
            for src in (self.chips, self.prices):
                (p / src.name).write_bytes(src.read_bytes())
            LSimulation(p, self.messages.append).poll(datetime(2026, 12, 1, 10))
            self.assertFalse(self.messages)
            for level in LEVELS:
                self.assertIn("exiting,bull,41900,-1000,1", (p / f"l{level}_trade.csv").read_text())
