"""Offline tests for Taipei broker check breaks."""
from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

BACKEND = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(BACKEND / name) for name in (
    'h3-follow-add-strategy', 'h3-profit-protection-strategy', 'h3-common', '.')]
import h3_check_schedule as schedule
import monitor_and_trade
import protection_monitor
import api_key3_monitor


class CheckScheduleTests(unittest.TestCase):
    def test_all_monitors_resume_before_checking_broker(self):
        for monitor, args in [(monitor_and_trade, ((),)), (protection_monitor, ()),
                              (api_key3_monitor, ((), .25))]:
            engine = Mock()
            broker = engine.broker
            first_check = broker.check if monitor is api_key3_monitor else broker.rollover.synchronize
            first_check.side_effect = StopIteration
            paused = datetime(2026, 12, 18, 14, 44, 59)
            resumed = datetime(2026, 12, 18, 14, 45)
            with self.subTest(monitor=monitor.__name__), patch.object(protection_monitor, 'SOURCE'), \
                    patch.object(schedule, 'now_local', side_effect=[paused, resumed]), \
                    patch.object(schedule, 'sleep') as sleep:
                sleep.side_effect = lambda seconds: self.assertEqual(broker.mock_calls, [])
                with self.assertRaises(StopIteration):
                    monitor.watch(engine, *args)
                sleep.assert_called_once_with(1)
                first_check.assert_called_once()

    def test_boundaries(self):
        for clock, delay in [('05:14:59', 0), ('05:15:00', 60), ('08:29:59.750', .25),
                             ('08:30:00', 0), ('13:59:59', 0), ('14:00:00', 60),
                             ('14:44:59', 1), ('14:45:00', 0), ('00:00:00', 0)]:
            now = datetime.fromisoformat('2026-12-18T' + clock)
            resumed = now.replace(hour=8, minute=30) if now.hour < 12 else now.replace(hour=14, minute=45)
            with self.subTest(clock=clock), patch.object(schedule, 'sleep') as sleep, \
                    patch.object(schedule, 'now_local', side_effect=[now, resumed]):
                schedule.wait_for_checks()
                if delay:
                    sleep.assert_called_once_with(delay)
                else:
                    sleep.assert_not_called()
