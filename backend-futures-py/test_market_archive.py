"""Offline boundary and recovery checks with an injected Taipei clock."""
import csv
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import market_archive as archive
from h2_trade_history import _quotes, _stamp
from l_simulation import _since
from test_market_csv_reads import monitor, relay


def at(stamp):
    return datetime.fromisoformat(stamp).replace(tzinfo=archive.TZ)


SAT = at("2027-01-02 05:15")
HEADER = b"Record Time,Symbol,Timeframe,TradingView Time,Open,Close\r\n"
NOV = b"2026-11-30 23:59:01,MXF1!,1,2026-11-30 23:58:00,101,102\r\n"
DEC = b"2026-12-01 00:00:01,MXF1!,1,2026-11-30 23:59:00,103,104\r\n"
JAN = b"2027-01-01 00:00:02,MXF1!,1,2026-12-31 23:59:00,105,106\r\n"


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.price = self.root / archive.PRICES
        self.chips = self.root / archive.CHIPS
        self.price.write_bytes(HEADER + NOV * 2 + DEC + JAN)
        self.chips.write_bytes(b"time,tx_bvav,mtx_bvav,mtx_tbta\n" +
                               b"2026-11-30 23:59:00,1,2,3\n" * 22 +
                               b"2026-12-31 23:59:00,4,5,6\n2027-01-01 00:00:00,7,8,9\n")
        self.enterContext(patch.multiple(relay, WEBHOOK_DATA_1MIN_PATH=self.price,
                                        MXF_VALUE_CSV_PATH=self.chips))
        self.enterContext(patch.object(monitor, "CSV_PATH", self.chips))

    def history(self, path):
        with archive.history_lines(path) as lines:
            return "".join(lines).encode()

    def rotate(self, now=SAT):
        return archive.archive_file(self.price, now, clock=lambda: now)

    def test_saturday_only_rollover_and_late_boot(self):
        state = {}
        for dt in [at("2027-01-01 00:00"), SAT - timedelta(seconds=1)]:
            archive.tick(self.root, state, lambda: dt)
        self.assertFalse((self.root / "archive").exists())
        original = self.price.read_bytes()
        archive.tick(self.root, state, lambda: SAT)
        self.assertEqual(set(state), set(archive.FIELDS))
        self.assertEqual(self.price.read_bytes(), HEADER + DEC + JAN)
        self.assertEqual(self.history(self.price), original)
        for key, body in [("2026-11", NOV * 2), ("2026-12", DEC), ("2027-01", JAN)]:
            folder = self.root / "archive" / key
            self.assertEqual((folder / archive.PRICES).read_bytes(), HEADER + body)
            self.assertTrue((folder / archive.CHIPS).exists())
        with patch.object(archive, "archive_file") as worker:
            archive.tick(self.root, state, lambda: SAT + timedelta(days=1))
            worker.assert_not_called()
        archive.tick(self.root, {}, lambda: SAT + timedelta(days=1))
        self.assertEqual(self.history(self.price), original)

    def test_missed_weeks_append_and_next_month(self):
        self.rotate()
        extra = JAN.replace(b"01-01", b"01-20")
        with archive.writer_lock(self.price), self.price.open("ab") as f:
            f.write(extra)
        self.assertFalse(self.rotate(at("2027-01-23 05:15")))
        jan = self.root / "archive/2027-01" / archive.PRICES
        self.assertEqual(jan.read_bytes(), HEADER + JAN + extra)
        self.assertTrue(self.rotate(at("2027-02-06 05:15")))
        self.assertEqual(self.price.read_bytes(), HEADER + JAN + extra)
        self.assertEqual(self.history(self.price), HEADER + NOV * 2 + DEC + JAN + extra)

    def test_historical_reads_and_sparse_moving_average(self):
        def snapshot():
            old = at("2026-11-30 23:59:30")
            return (relay._latest_mxf_close(old), relay._latest_mxf_chips(old),
                    relay._latest_mxf_close(SAT), relay._latest_mxf_chips(SAT),
                    monitor._calculate_mtx_bvav_avg(10),
                    _quotes(self.price, [_stamp("2026-12-01 00:00:05")]),
                    list(_since(self.price, "TradingView Time", "2026-11-30 23:58:00")),
                    list(_since(self.chips, "time", "2026-11-30 23:59:00")))
        before = snapshot()
        self.assertEqual(before[:4], (102, ("1", "2", "3"), 106, ("7", "8", "9")))
        archive.tick(self.root, {}, lambda: SAT)
        self.assertEqual(snapshot(), before)

    def test_append_during_verification_is_preserved(self):
        original = self.price.read_bytes()
        def concurrent_append():
            with self.price.open("ab") as f:
                f.write(JAN)
            return SAT
        with self.assertRaises(RuntimeError):
            archive.archive_file(self.price, SAT, clock=concurrent_append)
        self.assertEqual(self.price.read_bytes(), original + JAN)
        self.assertEqual(self.history(self.price), original + JAN)
        self.rotate()
        self.assertEqual(self.history(self.price), original + JAN)

    def test_conflict_partial_and_unexpected_month_do_not_trim(self):
        original = self.price.read_bytes()
        for data in (original[:-1], original + NOV, original + JAN.replace(b"2027", b"2028")):
            self.price.write_bytes(data)
            with self.assertRaises((ValueError, csv.Error)):
                self.rotate()
            self.assertEqual(self.price.read_bytes(), data)
        self.price.write_bytes(original)
        target = self.root / "archive/2026-11" / archive.PRICES
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"conflict")
        with self.assertRaises(ValueError):
            self.rotate()
        self.assertEqual(target.read_bytes(), b"conflict")
        self.assertEqual(self.price.read_bytes(), original)

    def test_failure_before_atomic_swap_and_restart(self):
        original = self.price.read_bytes()
        with patch.object(archive, "writer_lock", side_effect=OSError("busy")):
            with self.assertRaises(OSError):
                self.rotate()
        self.assertEqual(self.history(self.price), original)
        self.assertEqual(self.price.read_bytes(), original)
        self.assertFalse(list(self.root.rglob(".market-*")))
        self.rotate()
        self.assertEqual(self.history(self.price), original)
        (self.root / "archive/2026-11" / archive.PRICES).write_bytes(b"bad")
        with self.assertRaises(ValueError):
            self.history(self.price)
        live = self.price.read_bytes()
        with self.assertRaises(ValueError):
            self.rotate(at("2027-02-06 05:15"))
        self.assertEqual(self.price.read_bytes(), live)
