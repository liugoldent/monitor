"""Offline, with temporary files only. No live relay, broker or webhook."""
import asyncio
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from h3_signal_router import Router
from signal_monitor.health_alerts import LOCAL, TG, TAIPEI, SourceWatch, monitor, read_health


START = datetime(2026, 12, 18, 14, 40, 3, tzinfo=TAIPEI)


def at(seconds):
    return START + timedelta(seconds=seconds)


def health(seconds, *sources):
    return dict(checked_at=at(seconds).isoformat(), errors={k: "error" for k in sources})


class Alerts(unittest.TestCase):
    def test_short_outage_and_threshold(self):
        w = SourceWatch("h2", START)
        for sec, sources in [(0, [LOCAL]), (1.14, []), (2, [LOCAL]), (4.99, [LOCAL])]:
            self.assertEqual(w.update(health(sec, *sources), True, at(sec)), [])
        self.assertIn("⚠️【H2", w.update(health(5, LOCAL), True, at(5))[0])
        self.assertFalse(w.update(health(6, LOCAL), True, at(6)))
        self.assertIn("已恢復", w.update(health(7), True, at(7))[0])
        self.assertFalse(w.update(health(8), True, at(8)))

    def test_dual_and_partial_recovery(self):
        w = SourceWatch("h3", START)
        self.assertIn("🚨", w.update(health(0, LOCAL, TG), True, START)[0])
        self.assertFalse(w.update(health(4, LOCAL, TG), True, at(4)))
        self.assertIn("康和 SQLite 仍異常", w.update(health(5, LOCAL), True, at(5))[0])
        self.assertIn("🚨", w.update(health(6, LOCAL), False, at(6))[0])
        self.assertEqual(len(w.update(health(7), True, at(7))), 1)

    def test_disconnect_escalates_even_when_telegram_file_is_readable(self):
        w = SourceWatch("h3", START)
        self.assertFalse(w.update(health(0), False, START))
        self.assertIn("連線中斷", w.update(health(3), False, at(3))[0])
        self.assertIn("雙來源", w.update(health(4, LOCAL), False, at(4))[0])

    def test_missing_or_stale_health(self):
        w = SourceWatch("h3", START)
        self.assertFalse(w.update(health(0, LOCAL), True, START))
        self.assertFalse(w.update(health(0, LOCAL), True, at(5)))
        self.assertFalse(w.update(None, True, at(9)))
        self.assertIn("逾時", w.update(health(0), True, at(10))[0])
        self.assertFalse(w.update(None, True, at(11)))
        self.assertIn("恢復更新", w.update(health(12), True, at(12))[0])

    def test_router_audit_keeps_error_code_and_initial_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            router = Router(root/"vendor.db", root/"tg.jsonl", root)
            try:
                err = sqlite3.OperationalError("attempt to write a readonly database")
                err.sqlite_errorname = "SQLITE_READONLY_ROLLBACK"
                err.sqlite_errorcode = 776
                router.poll_local = Mock(side_effect=[err, err, None])
                router.poll_telegram = Mock()
                router.step(START)
                router.step(at(4))
                data = read_health(root/"h3_signal_health.json")
                self.assertEqual(data["error_since"][LOCAL], START.isoformat())
                w = SourceWatch("h3", START)
                self.assertIn("SQLITE_READONLY_ROLLBACK (776)", w.update(data, True, at(4))[0])
                router.step(at(5))
                self.assertEqual(router.poll_telegram.call_count, 3)
                logs = [json.loads(line) for line in router.audit_path.read_text().splitlines()]
                self.assertEqual(len(logs), 2)
                self.assertEqual(logs[0]["sqlite_errorcode"], 776)
                self.assertEqual(logs[1]["duration_seconds"], 5)
                self.assertFalse(read_health(root/"h3_signal_health.json")["sqlite_errors"])
            finally:
                router.db.close()


class Delivery(unittest.IsolatedAsyncioTestCase):
    async def test_delivery_error_does_not_block_other_router(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("h2", "h3"):
                (root/f"{name}_signal_health.json").write_text(json.dumps(dict(
                    checked_at=datetime.now(TAIPEI).isoformat(), errors={LOCAL:"failed", TG:"failed"})))
            send = Mock(side_effect=[RuntimeError("sensitive"), (True, "delivered")])
            task = asyncio.create_task(monitor(root, lambda: True, send))
            try:
                for _ in range(100):
                    if (root/"h3_signal_alerts.jsonl").exists() and (root/"h3_signal_alerts.jsonl").stat().st_size:
                        break
                    await asyncio.sleep(.02)
                for name, ok in [("h2", False), ("h3", True)]:
                    record = json.loads((root/f"{name}_signal_alerts.jsonl").read_text(encoding="utf-8"))
                    self.assertEqual(record["delivered"], ok)
                    self.assertNotIn("sensitive", record["detail"])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
