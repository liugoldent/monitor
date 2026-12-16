import csv
import json
import sqlite3
import unittest
from contextlib import closing
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from h2_trade_history import TradeCorrection, _stamp, _trade, write_trades
from strategy_trade_sync import StrategyTradeSync


class TradeSyncTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.ledger = self.root / "quotes.sqlite"
        self.fallback_ledger = self.root / "api_key.sqlite"
        self.mirror = Mock()
        self.remove_replaced = Mock()
        for leg in ("h2", "h3"):
            (self.root / f"{leg}_signal_events.jsonl").touch()
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute("CREATE TABLE api_key3_signal_quotes (signal_id PRIMARY KEY, signal_at, price)")
        for ledger in (self.ledger, self.fallback_ledger):
            with closing(sqlite3.connect(ledger)) as db, db:
                db.execute("CREATE TABLE audit (id INTEGER PRIMARY KEY, event, at, detail)")

    def sync(self):
        return StrategyTradeSync(self.root, self.root, self.ledger, self.mirror,
                                 fallback_ledger=self.fallback_ledger, remove_replaced=self.remove_replaced)

    def signal(self, leg, number, direction, minute, price=None):
        at = _stamp(f"2026-12-03 19:{minute}:00")
        key = f"{leg}-dual:{number}"
        with (self.root / f"{leg}_signal_events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": "received", "signal_key": key,
                                     "received_at": at.isoformat(), "direction": direction}) + "\n")
        if price is not None:
            self.quote(key, at, price)
        return key, at

    def quote(self, key, at, price):
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute("INSERT OR REPLACE INTO api_key3_signal_quotes VALUES (?, ?, ?)",
                       (key, at.timestamp(), str(price)))

    def trades(self, filename):
        with (self.root / filename).open(newline="", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))

    def test_missing_quote_does_not_block_later_flip_and_both_pnl_values_are_repaired(self):
        key, at = self.signal("h2", 1, 1, 30)
        self.signal("h2", 2, -1, 31, 41360)
        self.signal("h3", 1, 1, 30, 41479)
        worker = self.sync()
        worker.run_once()
        self.assertEqual(self.trades("h2_trade.csv")[-1]["price"], "41360")
        self.assertEqual(self.trades("h2_trade.csv")[1]["pnl"], "")
        self.assertEqual(self.trades("h_trade.csv")[-1]["price"], "41479")
        self.quote(key, at, 41395)
        worker.run_once()
        self.assertEqual(self.trades("h2_trade.csv")[1]["pnl"], "-350")
        self.quote(key, at, 41400)
        self.sync().run_once()
        self.assertEqual(self.trades("h2_trade.csv")[1]["pnl"], "-400")
        self.assertEqual(len(self.trades("h2_trade.csv")), 3)

    def test_existing_reversal_keeps_its_timestamp_and_mongo_sync_retries(self):
        self.signal("h3", 3, 1, 30, 41479)
        received_at = _stamp("2026-12-03 19:30:08")
        path = self.root / "h_trade.csv"
        write_trades(path, [
            _trade(_stamp("2026-12-03 19:29:00"), "enter", "bear", Decimal(41511)),
            _trade(received_at, "exiting", "bear", Decimal(41478), "330"),
            _trade(received_at, "enter", "bull", Decimal(41478)),
        ])
        self.mirror.side_effect = [OSError("offline"), None]
        worker = self.sync()
        worker.run_once()
        self.assertEqual(self.trades(path.name)[1]["pnl"], "320")
        self.assertEqual(self.trades(path.name)[2]["timestamp"], "2026-12-03 19:30:08")
        worker.run_once()
        worker.run_once()
        self.assertEqual(self.mirror.call_count, 2)
        self.assertEqual(self.mirror.call_args.args[1][-1]["price"], "41479")

    def test_flat_signal_and_repeated_sync_do_not_duplicate_rows(self):
        self.signal("h2", 1, -1, 30, 41360)
        self.signal("h2", 2, 0, 31, 41092)
        worker = self.sync()
        worker.run_once()
        worker.run_once()
        rows = self.trades("h2_trade.csv")
        self.assertEqual([(row["action"], row["pnl"]) for row in rows],
                         [("enter", ""), ("exiting", "2680")])
        self.assertEqual(self.mirror.call_count, 1)

    def test_entry_price_correction_preserves_reversal_exit_and_updates_next_pnl(self):
        self.signal("h2", 1, 1, 30, 41639)
        self.signal("h2", 2, -1, 31, 42112)
        worker = self.sync()
        worker.run_once()
        state = json.loads(worker.state_path.read_text(encoding="utf-8"))
        state["h2"]["entry_prices"] = {"2026-12-03 19:31:00": 42132}
        worker.state_path.write_text(json.dumps(state), encoding="utf-8")
        worker.run_once()
        self.assertEqual(self.trades("h2_trade.csv")[1]["price"], "42112")
        self.assertEqual(self.trades("h2_trade.csv")[-1]["price"], "42132")
        entry = json.loads((self.root / "h2_entry.json").read_text(encoding="utf-8"))
        self.assertEqual(entry, {"side": "short", "price": 42132})
        self.signal("h2", 3, 1, 32, 42112)
        self.sync().run_once()
        self.assertEqual(self.trades("h2_trade.csv")[-2]["pnl"], "200")

    def test_trade_time_correction_replaces_existing_rows_and_survives_restart(self):
        self.signal("h2", 1, 1, 30, 38956)
        key, at = self.signal("h2", 2, -1, 31, 38838)
        self.sync().run_once()
        corrected = at - timedelta(seconds=2)
        corrections = {(key, at, "bear"): TradeCorrection(corrected, Decimal(38844), Decimal(38838))}
        journal = self.root / "h2_signal_events.jsonl"
        original = journal.read_bytes()
        with patch("strategy_trade_sync.read_trade_corrections", return_value=corrections):
            worker = self.sync()
            self.remove_replaced.side_effect = [OSError("offline"), None, None]
            worker.run_once()
            worker.run_once()
            worker.run_once()
            self.assertEqual(self.remove_replaced.call_count, 2)
            self.sync().run_once()
        rows = self.trades("h2_trade.csv")
        self.assertEqual(len(rows), 3)
        self.assertEqual([(row["timestamp"], row["price"], row["pnl"]) for row in rows[-2:]],
                         [("2026-12-03 19:30:58", "38838", "-1180"), ("2026-12-03 19:30:58", "38844", "")])
        self.assertEqual(journal.read_bytes(), original)
        self.assertEqual(self.remove_replaced.call_count, 3)
        self.remove_replaced.assert_called_with("h2_trade.csv", [
            {"timestamp": "2026-12-03 19:31:00", "action": "enter", "side": "bear"},
            {"timestamp": "2026-12-03 19:31:00", "action": "exiting", "side": "bull"},
        ])

    def test_rollover_reversal_keeps_raw_entry_and_freezes_only_tv_exit(self):
        config = self.root / "換月.json"
        config.write_text('{"生效時間":"2026-12-03 19:31:00","換月點數":100}', encoding="utf-8")
        for leg in ("h2", "h3"):
            self.signal(leg, 1, 1, 30, 40000)
            self.signal(leg, 2, -1, 31, 39900)
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute("ALTER TABLE api_key3_signal_quotes ADD COLUMN source DEFAULT 'sinopac_snapshot'")
            db.execute("UPDATE api_key3_signal_quotes SET source='tradingview_1m' WHERE signal_id='h3-dual:2'")
        self.sync().run_once()
        config.write_text('{"換月點數":0}', encoding="utf-8")
        self.sync().run_once()
        self.assertEqual([r["price"] for r in self.trades("h_trade.csv")], ["40000", "39800", "39900"])
        self.assertEqual(self.trades("h_trade.csv")[1]["pnl"], "-2000")
        self.assertEqual(self.trades("h2_trade.csv")[1]["pnl"], "-1000")

    def test_bar_fallback_does_not_adjust_cached_exit_twice(self):
        self.signal("h2", 1, -1, 30, 40000)
        self.signal("h2", 2, 1, 31)
        (self.root / "換月.json").write_text('{"生效時間":"2026-12-03 19:31:00","換月點數":-100}', encoding="utf-8")
        (self.root / "webhook_data_1min.csv").write_text(
            "Record Time,TradingView Time,Symbol,Timeframe,Close\n"
            "2026-12-03 19:30:05,2026-12-03 19:30:00,MXF1!,1,39900\n", encoding="utf-8")
        for _ in range(2):
            self.sync().run_once()
            self.assertEqual([r["price"] for r in self.trades("h2_trade.csv")], ["40000", "40000", "39900"])

    def test_uses_only_market_prices_available_at_signal_time(self):
        self.signal("h2", 1, -1, 30)
        (self.root / "webhook_data_1min.csv").write_text(
            "Record Time,TradingView Time,Symbol,Timeframe,Close\n"
            "2026-12-03 19:29:05,2026-12-03 19:29:00,MXF1!,1,41360\n"
            "2026-12-03 19:30:01,2026-12-03 19:30:00,MXF1!,1,41092\n",
            encoding="utf-8",
        )
        self.sync().run_once()
        self.assertEqual(self.trades("h2_trade.csv")[-1]["price"], "41360")

    def test_confirmed_fill_priority_and_signal_matching(self):
        key, at = self.signal("h2", 7, -1, 30)
        order = {
            "trigger": key, "strategy": "h2", "phase": "net", "side": "sell",
            "previous": 1, "target": -1, "quantity": 2,
            "positions_before": {"h2": 1}, "positions_after": {"h2": -1},
        }

        def confirm(ledger, price, seconds, **overrides):
            detail = json.dumps({**order, "broker_fill_price": str(price), **overrides})
            with closing(sqlite3.connect(ledger)) as db, db:
                db.execute("INSERT INTO audit(event,at,detail) VALUES ('api_key_net_confirmed',?,?)",
                           ((at + timedelta(seconds=seconds)).isoformat(), detail))

        confirm(self.ledger, 41351, 45)
        confirm(self.fallback_ledger, 41352, 2)
        confirm(self.fallback_ledger, 41200, 3, side="buy")
        worker = self.sync()
        worker.run_once()
        self.assertEqual(self.trades("h2_trade.csv")[-1]["price"], "41352")
        confirm(self.ledger, 41351, 4)
        worker.run_once()
        self.assertEqual(self.trades("h2_trade.csv")[-1]["price"], "41351")
        self.quote(key, at, 41360)
        worker.run_once()
        self.assertEqual(self.trades("h2_trade.csv")[-1]["price"], "41360")
