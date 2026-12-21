"""Offline regression tests for market CSV reads. No live Telegram client."""
import asyncio
import csv
import importlib.util
import os
import sys
import threading
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

with patch.dict(os.environ, MONGO_URI="mongodb://localhost"):
    import monitor_mxf as monitor


def load_relay():
    telethon = Mock()
    telethon.TelegramClient.return_value.on.return_value = lambda f: f
    spec = importlib.util.spec_from_file_location(
        "offline_relay", Path(__file__).with_name("telegram_signal_relay.py"))
    module = importlib.util.module_from_spec(spec)
    with TemporaryDirectory() as tmp, patch.dict(sys.modules, telethon=telethon), patch.dict(
        os.environ, API_ID="1", API_HASH="test", DISCORD_SIX_STRATEGY_WEBHOOK_URL="test",
        TELEGRAM_RELAY_SESSION_PATH=str(Path(tmp) / "session"),
    ):
        spec.loader.exec_module(module)
    return module


relay = load_relay()


class MarketReads(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.prices = root / "prices.csv"
        self.chips = root / "chips.csv"
        self.enterContext(patch.object(monitor, "CSV_PATH", self.chips))
        self.enterContext(patch.multiple(relay, WEBHOOK_DATA_1MIN_PATH=self.prices,
                                        MXF_VALUE_CSV_PATH=self.chips))
        self.at = datetime(2026, 12, 21, 10, tzinfo=relay.TZ)

    def test_append_backfill_duplicates_and_replacement(self):
        query = relay._latest_mxf_close
        self.assertIsNone(query(self.at))
        header = "Record Time,Close\n"
        data = header + "2026-12-21 10:00:00,12\n"
        self.prices.write_text(data, encoding="utf8")
        self.assertEqual(query(self.at), 12)
        with self.prices.open("a", encoding="utf8") as f:
            f.write("2026-12-21 10:00:00,99\n2026-12-21 09:00:00,8\ninvalid,2\n")
        self.assertEqual(query(self.at), 12)
        self.assertEqual(query(self.at.replace(hour=9)), 8)
        with self.prices.open("a", encoding="utf8") as f:
            f.write("2026-12-21 11:00:00,bad\n2026-12-21 11:00:00,14\n")
        self.assertEqual(query(self.at), 12)
        self.assertEqual(query(self.at.replace(hour=11)), 14)
        self.prices.write_bytes(self.prices.read_bytes().replace(b",14", b",19"))
        self.assertEqual(query(self.at.replace(hour=11)), 19)
        self.prices.write_text(header, encoding="utf8")
        self.assertIsNone(query(self.at))

    def test_chips_partial_row_and_format(self):
        query = relay._latest_mxf_chips
        self.assertEqual(query(self.at), ("-", "-", "-"))
        self.chips.write_text("time,tx_bvav,mtx_bvav,mtx_tbta\n2026-12-21 9:00:00,2,x,1",
                              encoding="utf8")
        self.assertEqual(query(self.at), ("2", "-", "1"))
        with self.chips.open("a", encoding="utf8") as f:
            f.write('0\n2026-12-21 10:00:00,"1,500",1.235,\n')
        self.assertEqual(query(self.at.replace(hour=9)), ("2", "-", "10"))
        self.assertEqual(query(self.at), ("1500", "1.24", "-"))

    def test_average_matches_full_reader(self):
        self.assertIsNone(monitor._calculate_mtx_bvav_avg(5))
        monitor._ensure_mxf_csv_header()
        for values in (range(21), range(21, 800), ["bad", "", "1,234"], [""] * 1500):
            with self.chips.open("a", newline="", encoding="utf8") as f:
                csv.writer(f).writerows(["time", "", v, "", "", "", ""] for v in values)
            history = monitor._read_mtx_bvav_history()
            expected = sum(history[-22:] + [5]) / 23 if len(history) >= 22 else None
            self.assertEqual(monitor._calculate_mtx_bvav_avg(5), expected)
            before = self.chips.read_bytes()
            monitor._ensure_mxf_csv_header()
            self.assertEqual(self.chips.read_bytes(), before)

    def test_old_header_still_migrates(self):
        self.chips.write_text("time,mtx_bvav,tx_bvav\na,22,33\n", encoding="utf8")
        monitor._ensure_mxf_csv_header()
        with self.chips.open(newline="", encoding="utf8") as f:
            header, row = csv.reader(f)
        self.assertEqual(header, monitor.MXF_CSV_HEADER)
        self.assertEqual(row[:3], ["a", "33", "22"])

    def test_webhook_suffix_matches_csv_reader(self):
        with patch.object(monitor, "WEBHOOK_DATA_1MIN_PATH", self.prices):
            for extra in ("", '"two\nlines",42\n', "last,100"):
                self.prices.write_text("Record Time,Close\n" + "中文,1\n" * 1200 + extra,
                                       encoding="utf8")
                with self.prices.open(newline="", encoding="utf8") as f:
                    rows = list(csv.DictReader(f))
                for limit in (2, 1200, 0):
                    self.assertEqual(monitor._read_latest_webhook_rows(limit), rows[-limit:])

    def test_ef_snapshot_before_background_lookup(self):
        main = threading.get_ident()
        event = SimpleNamespace(raw_text="《策略》CFC07m《倉位》0 -> 1", chat_id=1, id=2,
                                date=None, sender_id=3, get_sender=AsyncMock(return_value=None))
        def lookup(_):
            self.assertNotEqual(threading.get_ident(), main)
            return 123
        with patch.multiple(relay, classify_signal=Mock(return_value="ef"), append_event=Mock(),
                            record_ef_signal=Mock(return_value=True), _latest_mxf_close=lookup,
                            relay_to_discord=AsyncMock(),
                            _latest_ef_event_positions=Mock(side_effect=[{"CFC07m": 1}])):
            asyncio.run(relay.telegram_message_handler(event))
            self.assertIn("下單價位：123，下單後策略倉位：多1口",
                          relay.relay_to_discord.await_args.args[1])
