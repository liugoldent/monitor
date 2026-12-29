"""Offline only. Run the three monitor entry points with isolated journals and fake brokers."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


BACKEND = Path(__file__).resolve().parents[2]


def monitor(label):
    folder = BACKEND / f'h3-{label.lower()}-use'
    spec = importlib.util.spec_from_file_location('monitor_' + label, folder / 'monitor_and_trade.py')
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, 'path', [str(folder), *sys.path]):
        spec.loader.exec_module(module)
    return module


MONITORS = {name: monitor(name) for name in ('Shane', 'Adam', '294')}
from follower_alerts import FollowerAlerts
from shioaji_tmf_target import BrokerOrderError


def event(age=0):
    return dict(event='received', route='h', source='h3_dual_source', signal_key='h3-dual:42',
                source_kind='concord_sqlite', direction=1, source_reference=dict(rowid=42, signal_id=42),
                received_at=(datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat(),
                text='浩克3V3 訊號通知 (B=1 S=0)')


class EndLoop(BaseException):
    pass


class FollowerTests(unittest.TestCase):
    def exercise(self, label, *, position=0, failure=None, stale=False, broken=False, reconnect=False):
        m = MONITORS[label]
        prefix = 'H3_' + label.upper()
        broker = Mock(unit=1, guard={}, first_fill=None)
        broker.position.return_value = position
        broker.send_and_confirm.side_effect = failure or (lambda delta, phase, target: target)
        if reconnect:
            broker.cancel_working_orders.side_effect = [ConnectionError(), None]
        sent = []

        def enqueue(message):
            if '跟單異常' in message:
                sent.append(message)
                if broken:
                    raise RuntimeError('Discord offline')

        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            source = root / 'signals'
            source.touch()
            row = json.dumps(event(60 if stale else 0)) + '\n'
            broker.startup_position.side_effect = lambda: source.write_text(row if stale else row * 2)
            stack.enter_context(patch.dict('os.environ', {prefix + '_ENABLE_ORDERS': 'true',
                'DISCORD_' + prefix + '_WEBHOOK_URL': 'fake-' + label}, clear=True))
            stack.enter_context(patch.dict(sys.modules, shioaji=Mock()))
            stack.enter_context(patch.multiple(m, SOURCE=source, ENV_PATH=source, RUNTIME=root, RECORDS=root,
                LOCK=root/'lock', STATE_PATH=root/'test.db', load_env=Mock(), check_config=Mock(),
                AutomaticRollover=Mock(), ledger_symbol=Mock(return_value='TMFX6'),
                Notifications=Mock(return_value=enqueue), reconnect_broker=Mock(),
                **{('Account294' if label == '294' else label) + 'Broker': Mock(return_value=broker)}))
            stack.enter_context(patch.multiple(m.account, initialize=Mock(), close=Mock(), BROKER_SIMULATION=True))
            stack.enter_context(patch.object(m.shared, 'tmf_contract_code', return_value='TMFX6'))
            stack.enter_context(patch.object(m, 'time', Mock(sleep=Mock(side_effect=EndLoop))))
            stack.enter_context(patch('builtins.print'))
            with self.assertRaises(EndLoop):
                m.main([])
            self.assertEqual(m.Notifications.call_args.args[0](), 'fake-' + label)
            self.assertEqual(m.reconnect_broker.call_count, int(reconnect))
            store = m.Store(m.STATE_PATH)
            try:
                pending = store.pending()
            finally:
                store.db.close()
        for message in sent:
            self.assertIn(f'【{label}｜H3跟單異常｜模擬】', message)
        return broker, sent, pending

    def test_margin_rejection_and_pending_preserved(self):
        for label in MONITORS:
            with self.subTest(label=label):
                error = BrokerOrderError('永豐委託失敗 保證金不足 SECRET')
                broker, sent, pending = self.exercise(label, failure=error)
                broker.send_and_confirm.assert_called_once_with(1, 'entry', 1)
                self.assertEqual(pending['phase'], 'entry')
                self.assertEqual(len(sent), 1)
                self.assertIn('保證金不足', sent[0])
                self.assertIn('進場委託待核對', sent[0])
                self.assertNotIn('SECRET', sent[0])

    def test_flatten_failure_never_enters_even_if_discord_fails(self):
        for label in MONITORS:
            broker, sent, pending = self.exercise(label, position=-1, failure=TimeoutError(), broken=True)
            broker.send_and_confirm.assert_called_once_with(1, 'flatten', 0)
            self.assertEqual(pending['phase'], 'flatten')
            self.assertIn('平倉委託待核對', sent[0])

    def test_expired_not_invalid(self):
        for label in MONITORS:
            broker, sent, pending = self.exercise(label, stale=True)
            broker.send_and_confirm.assert_not_called()
            self.assertIsNone(pending)
            self.assertIn('30 秒', sent[0])
        notify = Mock()
        alerts = FollowerAlerts('294', True, notify)
        alerts.ignored(dict(event(60), text='invalid'), Mock())
        notify.assert_not_called()

    def test_success_and_duplicate_no_alert(self):
        for label in MONITORS:
            broker, sent, pending = self.exercise(label)
            broker.send_and_confirm.assert_called_once_with(1, 'entry', 1)
            self.assertEqual(sent, [])
            self.assertIsNone(pending)

    def test_reconnect_still_runs_once_when_notification_fails(self):
        for label in MONITORS:
            broker, sent, pending = self.exercise(label, reconnect=True, broken=True)
            self.assertEqual(broker.cancel_working_orders.call_count, 2)
            broker.send_and_confirm.assert_called_once_with(1, 'entry', 1)
            self.assertEqual(len(sent), 1)
            self.assertIn('重連', sent[0])
            self.assertIsNone(pending)

    def test_session_errors_throttled_but_distinct_signals_reported(self):
        notify = Mock()
        alerts = FollowerAlerts('Adam', False, notify)
        with patch('follower_alerts.time.monotonic', side_effect=[0, 5, 60, 61, 62]):
            for _ in range(3):
                alerts.failure(ConnectionError('SECRET'), None)
            self.assertEqual(notify.call_count, 2)
            for _ in range(2):
                alerts.current = event()
                alerts.failure(BrokerOrderError('永豐委託失敗 SECRET'), None)
            self.assertEqual(notify.call_count, 4)
        self.assertNotIn('SECRET', str(notify.call_args_list))
        self.assertIn('正式', notify.call_args.args[0])
        self.assertIn('拒單', notify.call_args.args[0])

    def test_discord_transport_and_delivery_audit(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'notifications.jsonl'
            post = Mock(side_effect=[Mock(), ConnectionError('SECRET')])
            queue = MONITORS['294'].Notifications(lambda: 'mock-endpoint', path, post=post)
            alerts = FollowerAlerts('294', False, queue)
            with patch('builtins.print'):
                for _ in range(2):
                    alerts.current = event()
                    alerts.failure(BrokerOrderError('永豐委託失敗 保證金不足 SECRET'), None)
                queue.flush()
            audit = [json.loads(row) for row in path.read_text('utf8').splitlines()]
            self.assertEqual([row['status'] for row in audit], ['sent', 'failed'])
            self.assertEqual(post.call_args.args[0], 'mock-endpoint')
            content = post.call_args.kwargs['json']['content']
            self.assertEqual(content, audit[0]['content'])
            self.assertIn('保證金不足', content)
            self.assertNotIn('SECRET', content)
