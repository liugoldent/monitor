"""Offline regressions for the API_KEY shared net position and H2 Telegram route."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent), str(BASE.parent / 'h3-common')]

import test_configured_unit as fixture
sys.path.insert(0, str(BASE.parent / 'h3-profit-protection-strategy'))
import protection_monitor
from protection_monitor import AccountTwoEngine, signal_sources
from order_units import api_key2_units
from h_core import Store, TradingError
from h3_signal_retry import handle_signal
from h_signal import parse_h2_signal
from monitor_and_trade import watch, signal_sources as primary_sources
from order_units import api_key_units
from net_positions import Positions, read_positions
from portfolio_runtime import FixedPortfolioEngine, PortfolioEngine
from reconcile import reconcile_filled_order
from signal_journal import SignalJournal
from strategy import State
import shioaji_tmf_target as shared


def telegram(direction, message=1, *, sent=None, sender='taiwan_mxf_bot'):
    now = datetime.now(timezone.utc)
    return dict(event='received', route='h2', chat_id=-20, message_id=message,
                sender_username=sender, received_at=now.isoformat(),
                telegram_message_at=(sent or now).isoformat(),
                text=f'自動交易\n浩克2V3 交易訊號通知 (B={int(direction == 1)} S={int(direction == -1)})\nFrom:')


class PortfolioTests(unittest.TestCase):
    event = fixture.ConfiguredUnitTests.event
    tearDown = fixture.ConfiguredUnitTests.tearDown

    def setUp(self):
        fixture.ConfiguredUnitTests.setUp(self)
        self.broker.unit = 1
        self.broker.confirmed_price = '20000'
        self.cancelled = []
        def cancel(key, preflight):
            preflight()
            self.cancelled.append(key)
        self.broker.cancel_working_orders = cancel

    def portfolio(self):
        self.engine = PortfolioEngine(self.store, self.broker, 'TMFK6')
        return self.engine

    @patch.dict('os.environ', API_KEY_H2_UNIT='2', API_KEY_H3_UNIT='3')
    def test_fixed_units_net_and_reverse_independently(self):
        api_key_units.cache_clear()
        self.addCleanup(api_key_units.cache_clear)
        self.broker.unit = api_key_units().h3
        engine = FixedPortfolioEngine(self.store, self.broker, 'TMFK6')
        engine.on_signal(self.event('1', 1))
        engine.on_signal(telegram(-1))
        engine.on_signal(telegram(1, 2))
        engine.on_signal(self.event('2', 0))
        self.assertEqual(self.broker.orders, [('net', 3, 3), ('net', -2, 1),
                                              ('net', 4, 5), ('net', -3, 2)])

    def test_both_accounts_match_for_each_enabled_combination(self):
        cases = [
            (1, 0, ['h'], [1, -2, 1]),
            (0, 1, ['h2'], [-1, 2]),
            (0, 0, [], []),
            (1, 1, ['h', 'h2'], [1, -1, -2, 2, 1]),
        ]
        for h3, h2, routes, deltas in cases:
            results = []
            for account, engine_type, sources in [
                ('API_KEY', FixedPortfolioEngine, primary_sources),
                ('API_KEY2', AccountTwoEngine, signal_sources),
            ]:
                env = {f'{account}_H3_UNIT': str(h3), f'{account}_H2_UNIT': str(h2)}
                with self.subTest(account=account, h3=h3, h2=h2), patch.dict('os.environ', env):
                    engine_type.units.cache_clear()
                    self.addCleanup(engine_type.units.cache_clear)
                    store = Store(self.path.with_name(f'{account}_{h3}_{h2}.sqlite'))
                    broker = fixture.FakeBroker()
                    broker.unit = engine_type.units().h3
                    broker.confirmed_price = '20000'
                    cancelled = []
                    broker.cancel_working_orders = lambda key, check: cancelled.append(key)
                    engine = engine_type(store, broker, 'TMFK6')
                    self.assertEqual([route for _, route in sources()], routes)
                    for event in (self.event('1', 1), telegram(-1), self.event('2', -1),
                                  telegram(1, 2), self.event('3', 0)):
                        engine.on_signal(event)
                    self.assertEqual([order[1] for order in broker.orders], deltas)
                    self.assertEqual(len(cancelled), len(deltas))
                    results.append((broker.orders, cancelled, engine.strategy_positions()))
                    store.db.close()
            self.assertEqual(results[0], results[1])

    def account_two(self, h3, h2):
        env = patch.dict('os.environ', API_KEY2_H3_UNIT=str(h3), API_KEY2_H2_UNIT=str(h2))
        env.start()
        self.addCleanup(env.stop)
        api_key2_units.cache_clear()
        self.addCleanup(api_key2_units.cache_clear)
        self.broker.unit = api_key2_units().h3
        return AccountTwoEngine(self.store, self.broker, 'TMFK6')

    def test_account_two_session_uses_ledger_contract_after_manual_reversal(self):
        engine = self.account_two(1, 0)
        engine.on_signal(self.event('1', 1))
        self.broker.actual = -1
        self.broker.orders.clear()
        self.broker.contract_code = None
        with patch.object(protection_monitor, 'account') as account, \
                patch.object(protection_monitor, 'check_legacy'), \
                patch.object(protection_monitor, 'AutomaticRollover', return_value=None), \
                patch.object(protection_monitor, 'AccountTwoBroker', return_value=self.broker), \
                patch.object(protection_monitor, 'watch') as watch:
            account.initialize.return_value = MagicMock(), MagicMock()
            account.shared.tmf_contract_code.return_value = 'TMFL6'
            protection_monitor.run_session(self.store, MagicMock(), 2, ())
        restarted = watch.call_args.args[0]
        self.assertEqual(restarted.broker.contract_code, 'TMFK6')
        self.assertEqual(self.broker.orders, [])
        restarted.on_signal(self.event('2', 1))
        self.assertEqual(self.broker.orders, [('net', 2, 1)])

    def test_account_two_live_path_from_short_with_both_legs_enabled(self):
        engine = self.account_two(1, 1)
        engine.on_signal(self.event('50', -1))
        api = MagicMock()
        api.list_trades.return_value = []
        with patch.object(protection_monitor, 'account') as account, \
                patch.object(protection_monitor, 'check_legacy'), \
                patch.object(protection_monitor, 'RECORDS', self.path.parent), \
                patch.object(protection_monitor, 'AutomaticRollover', return_value=None), \
                patch.object(protection_monitor, 'watch') as watch:
            account.initialize.return_value = api, MagicMock()
            account.shared.tmf_contract_code.return_value = 'TMFL6'
            protection_monitor.run_session(self.store, MagicMock(), 2, ())
        restarted = watch.call_args.args[0]
        actual = -1

        def fill(target, **kwargs):
            nonlocal actual
            self.assertEqual(kwargs['contract_code'], 'TMFK6')
            self.assertEqual(kwargs['expected_previous'], actual)
            kwargs['before_order']()
            qty = abs(target - actual)
            result = MagicMock(confirmed=True, previous_position=actual, actual_position=target,
                               side='buy' if target > actual else 'sell', quantity=qty)
            result.trade = {'status': {'deal_quantity': qty}}
            actual = target
            return result

        with patch.object(shared, '_refresh_status'), \
                patch.object(restarted.broker, 'position', side_effect=lambda: actual), \
                patch.object(shared, 'execute_target_position', side_effect=fill) as submit, \
                patch('broker.entry_record', return_value={'fill_status': 'unknown'}):
            self.assertFalse(handle_signal(restarted, self.event('50', -1)))
            self.assertTrue(handle_signal(restarted, self.event('51', -1)))
            submit.assert_not_called()
            for event, target in [(telegram(-1), -2), (self.event('52', 1), 0),
                                  (telegram(1, 2), 2), (self.event('53', 0), 1)]:
                self.assertTrue(handle_signal(restarted, event))
                self.assertEqual(actual, target)
                self.assertEqual(restarted.strategy_positions().net, target)
                self.assertIsNone(self.store.pending())
            self.assertEqual(submit.call_count, 4)
            self.assertEqual(api.list_trades.call_count, 5)

    def test_account_two_independent_net_and_reverse(self):
        engine = self.account_two(2, 3)
        self.assertEqual([route for _, route in signal_sources()], ['h', 'h2'])
        engine.on_signal(self.event('1', 1))
        engine.on_signal(telegram(-1))
        engine.on_signal(telegram(1, 2))
        engine.on_signal(self.event('2', 0))
        self.assertEqual(self.broker.orders, [('net', 2, 2), ('net', -3, -1),
                                              ('net', 6, 5), ('net', -2, 3)])

    def test_account_two_migrates_h3_and_nets_local_h2_once(self):
        with self.store.db:
            self.engine.save(State(expected=-1))
        self.broker.actual = -1
        engine = self.account_two(1, 1)
        self.assertEqual(engine.strategy_positions(), Positions(-1, 0))
        self.assertEqual(self.broker.orders, [])
        event = dict(event='received', route='h2', source='h2_dual_source',
                     signal_key='h2-dual:1', source_kind='concord_sqlite', direction=1,
                     received_at=datetime.now(timezone.utc).isoformat())
        self.assertTrue(engine.on_signal(event))
        self.assertFalse(engine.on_signal(event))
        self.assertEqual(self.broker.orders, [('net', 1, 0)])
        self.assertEqual(self.cancelled, ['h2-dual:1'])

    def test_account_two_h2_zero_skips_even_cancellation(self):
        engine = self.account_two(1, 0)
        self.assertEqual([route for _, route in signal_sources()], ['h'])
        engine.on_signal(self.event('1', 1))
        self.assertFalse(engine.on_signal(telegram(-1)))
        self.assertEqual(self.cancelled, ['h3-dual:1'])
        self.assertEqual(self.broker.orders, [('net', 1, 1)])

    def test_account_two_h3_zero_retires_old_h3_on_next_h2(self):
        engine = self.account_two(1, 1)
        engine.on_signal(self.event('1', 1))
        engine = self.account_two(0, 2)
        self.assertFalse(engine.on_signal(self.event('2', -1)))
        self.assertEqual(self.broker.orders, [('net', 1, 1)])
        engine.on_signal(telegram(-1))
        self.assertEqual(engine.strategy_positions(), Positions(0, -2))
        self.assertEqual(self.broker.orders[-1], ('net', -3, -2))

    def test_account_two_disabled_and_invalid(self):
        engine = self.account_two(0, 0)
        self.assertEqual(signal_sources(), [])
        self.assertFalse(engine.on_signal(telegram(1)))
        self.assertFalse(engine.on_signal(self.event('1', -1)))
        self.assertEqual(self.cancelled, [])
        self.assertEqual(self.broker.orders, [])
        for bad in ('', '-1', '0.5'):
            with self.assertRaisesRegex(ValueError, 'API_KEY2_H2_UNIT'):
                self.account_two(1, bad)

    def test_netting_h3_plus_two_h2_short_then_reverse(self):
        engine = self.portfolio()
        with patch.object(engine, 'signal_entry_plan', return_value=(2, 'H3加碼')):
            engine.on_signal(self.event('1', 1))
        engine.on_signal(telegram(-1))
        engine.on_signal(telegram(1, 2))
        engine.on_signal(self.event('2', 0))
        self.assertEqual(self.broker.orders, [('net', 2, 2), ('net', -1, 1),
                                              ('net', 2, 3), ('net', -2, 1)])
        self.assertEqual(engine.strategy_positions(), Positions(0, 1))
        self.assertEqual(self.cancelled, ['h3-dual:1', 'h2-tg:-20:1', 'h2-tg:-20:2', 'h3-dual:2'])

    def test_no_delta_still_cancels_and_duplicate_cannot_cancel(self):
        engine = self.portfolio()
        first = telegram(1)
        engine.on_signal(first)
        self.assertFalse(engine.on_signal(first))
        self.assertTrue(engine.on_signal(telegram(1, 2)))
        self.assertEqual(self.broker.orders, [('net', 1, 1)])
        self.assertEqual(self.cancelled, ['h2-tg:-20:1', 'h2-tg:-20:2'])

    def test_h2_first_net_zero_survives_restart_and_h3_flip(self):
        engine = self.portfolio()
        engine.on_signal(telegram(-1))
        with patch.object(engine, 'signal_entry_plan', return_value=(1, '')):
            engine.on_signal(self.event('1', 1))
        self.assertEqual(engine.state().expected, 0)
        self.store.db.close()
        self.store = Store(self.path)
        engine = self.portfolio()
        self.assertEqual(engine.strategy_positions(), Positions(1, -1))
        with patch.object(engine, 'signal_entry_plan', return_value=(3, 'H3加碼')):
            engine.on_signal(self.event('2', -1))
        self.assertEqual(engine.strategy_positions(), Positions(-3, -1))
        self.assertEqual(self.broker.orders[-1], ('net', -4, -4))

    def test_migration_preserves_h3_and_blocks_unexplained_inventory(self):
        with self.store.db:
            self.engine.save(State(expected=2, first_price='20000'))
        self.broker.actual = 1
        engine = self.portfolio()
        self.assertEqual(engine.strategy_positions(), Positions(2, 0))
        with self.assertRaises(TradingError):
            engine.on_signal(telegram(-1))
        self.assertEqual(self.broker.orders, [])
        self.assertEqual(engine.strategy_positions(), Positions(2, 0))

    def test_cancellation_failure_does_not_change_either_leg(self):
        engine = self.portfolio()
        self.broker.cancel_working_orders = MagicMock(side_effect=TradingError('撤單失敗'))
        with self.assertRaises(TradingError):
            engine.on_signal(telegram(-1))
        self.assertEqual(self.broker.orders, [])
        self.assertEqual(engine.strategy_positions(), Positions())

    def test_read_only_recovery_commits_legs_once_after_full_fill(self):
        engine = self.portfolio()
        with patch.object(engine, 'signal_entry_plan', return_value=(2, '')):
            engine.on_signal(self.event('1', 1))
        with patch.object(self.broker, 'send_and_confirm', side_effect=TradingError('斷線')):
            with self.assertRaises(TradingError):
                engine.on_signal(telegram(-1))
        payload = self.store.pending()
        evidence = dict(previous_position=2, target_position=1, quantity=1, side='sell',
                        trade_id='original', contract_code='TMFK6', intent_id=payload['trigger'])
        with self.store.db:
            self.store.db.execute('CREATE TABLE shioaji_order_state (id INTEGER PRIMARY KEY, payload TEXT)')
            self.store.db.execute('INSERT INTO shioaji_order_state VALUES (1,?)',
                                  (json.dumps(dict(pending=evidence)),))
        status = dict(status='Cancelled', deal_quantity=0)
        trade = dict(order=dict(id='original', action='sell', quantity=1),
                     contract=dict(code='TMFK6'), status=status)
        api = MagicMock()
        api.list_trades.return_value = [trade]
        backup = Path(self.temp.name) / 'backup.sqlite'
        with patch.object(shared, '_refresh_status'), patch.object(shared, '_contract'), \
                patch.object(shared, '_read_positions', return_value=[]), \
                patch.object(shared, 'validate_tmf_account'), \
                patch.object(shared, '_net_position', return_value=1):
            with self.assertRaises(TradingError):
                reconcile_filled_order(self.store, api, backup, self.temp.name)
            self.assertEqual(read_positions(self.store), Positions(2, 0))
            self.assertEqual(self.store.pending(), payload)
            status.update(status='Filled', deal_quantity=1)
            reconcile_filled_order(self.store, api, backup, self.temp.name)
        self.assertIsNone(self.store.pending())
        self.assertEqual(engine.strategy_positions(), Positions(2, -1))
        self.assertEqual(engine.state().expected, 1)
        self.assertFalse(engine.on_signal(telegram(-1)))
        api.place_order.assert_not_called()

    def test_h3_history_tiers_still_size_only_h3_while_h2_holds(self):
        engine = self.portfolio()
        engine.on_signal(telegram(-1))
        engine.single_loss_since = None
        engine.drawdown_since = None
        engine.history_path = Path(self.temp.name) / 'history.csv'
        engine.history_path.write_text('timestamp,action,side,price\n'
                                        '2026-11-20T09:00:00,enter,bull,20000\n', encoding='utf-8')
        steps = [(0, 1), (-1000, 2), (-3000, 3), (-2000, 4), (6000, 1)]
        for index, (points, quantity) in enumerate(steps, 1):
            stamp = f'2026-11-20T09:0{index}:00'
            with engine.history_path.open('a', encoding='utf-8') as history:
                history.write(f'{stamp},exiting,bull,{20000+points}\n{stamp},enter,bull,20000\n')
            self.assertTrue(engine.on_signal(self.event(str(index), 1)))
            self.assertEqual(engine.strategy_positions(), Positions(quantity, -1))
            self.assertEqual(engine.state().expected, quantity - 1)
        self.assertEqual(self.broker.orders, [('net', -1, -1), ('net', 1, 0), ('net', 1, 1),
                                              ('net', 1, 2), ('net', 1, 3), ('net', -3, 0)])

    def test_unknown_sizing_keeps_both_confirmed_legs(self):
        engine = self.portfolio()
        engine.on_signal(telegram(-1))
        with patch.object(engine, 'signal_entry_plan', return_value=(2, '')):
            engine.on_signal(self.event('1', 1))
        with patch.object(engine, 'signal_entry_plan', return_value=None):
            engine.on_signal(self.event('2', -1))
        self.assertEqual(engine.strategy_positions(), Positions(2, -1))
        self.assertEqual(self.broker.orders, [('net', -1, -1), ('net', 2, 1)])

    def test_h2_auth_and_original_message_age(self):
        self.assertEqual(parse_h2_signal(telegram(1))[1], 1)
        self.assertEqual(parse_h2_signal(telegram(-1))[1], -1)
        self.assertIsNone(parse_h2_signal(telegram(0)))
        self.assertIsNone(parse_h2_signal(telegram(1, sender='untrusted')))
        self.assertIsNone(parse_h2_signal(telegram(1, sent=datetime.now(timezone.utc) - timedelta(seconds=31))))
        self.assertIsNone(parse_h2_signal(dict(telegram(1), route='h')))
        self.assertIsNone(parse_h2_signal(dict(telegram(1), event='csv_record')))

    def test_delayed_h2_can_flatten_same_direction_legs_within_grace(self):
        engine = self.portfolio()
        with patch.object(engine, 'signal_entry_plan', return_value=(1, '')):
            engine.on_signal(self.event('1', -1))
        engine.on_signal(telegram(-1))
        too_old = telegram(1, 2, sent=datetime.now(timezone.utc) - timedelta(seconds=46))
        self.assertFalse(engine.on_signal(too_old))
        delayed = telegram(1, 3, sent=datetime.now(timezone.utc) - timedelta(seconds=32))
        self.assertTrue(engine.on_signal(delayed))
        self.assertEqual(self.broker.orders[-1], ('net', 2, 0))
        self.assertEqual(engine.strategy_positions(), Positions(-1, 1))

    def test_delayed_h2_cannot_increase_or_reverse_net_exposure(self):
        engine = self.portfolio()
        delayed = telegram(-1, 2, sent=datetime.now(timezone.utc) - timedelta(seconds=32))
        self.assertFalse(engine.on_signal(delayed))
        engine.on_signal(telegram(1))
        self.assertFalse(engine.on_signal(delayed))
        self.assertEqual(self.broker.orders, [('net', 1, 1)])
        self.assertEqual(self.cancelled, ['h2-tg:-20:1'])

    def test_concord_h2_uses_normalized_id_and_net_order(self):
        engine = FixedPortfolioEngine(self.store, self.broker, 'TMFK6')
        event = dict(event='received', route='h2', source='h2_dual_source',
                     signal_key='h2-dual:1', source_kind='concord_sqlite', direction=1,
                     received_at=datetime.now(timezone.utc).isoformat())
        self.assertTrue(engine.on_signal(event))
        self.assertFalse(engine.on_signal(event))
        self.assertEqual(engine.strategy_positions(), Positions(0, 1))
        self.assertEqual(self.broker.orders, [('net', 1, 1)])
        self.assertEqual(self.cancelled, ['h2-dual:1'])
        with patch('mdd_runtime.wait_for_signal_history', side_effect=AssertionError('history consulted')):
            self.assertTrue(engine.on_signal(self.event('1', 1)))
            self.assertEqual(engine.strategy_positions(), Positions(1, 1))
            self.assertTrue(engine.on_signal(self.event('2', -1)))
        self.assertEqual(engine.strategy_positions(), Positions(-1, 1))
        self.assertEqual(self.broker.orders[-2:], [('net', 1, 2), ('net', -2, 0)])

    def test_fixed_startup_with_mismatch_still_waits_for_new_signal(self):
        engine = FixedPortfolioEngine(self.store, self.broker, 'TMFK6')
        engine.on_signal(self.event('1', -1))
        engine.on_signal(telegram(-1))
        self.broker.actual = 0
        self.broker.orders.clear()
        self.cancelled.clear()
        self.broker.startup_position = self.broker.position
        with patch('monitor_and_trade.wait_for_checks'), patch('monitor_and_trade.watch_loop') as loop:
            watch(engine, ())
            loop.assert_called_once()
        self.assertEqual(engine.strategy_positions(), Positions(-1, -1))
        self.assertEqual(self.broker.orders, [])
        self.assertEqual(self.cancelled, [])

    def test_fixed_new_same_direction_signal_corrects_live_discrepancy(self):
        engine = FixedPortfolioEngine(self.store, self.broker, 'TMFK6')
        engine.on_signal(self.event('1', -1))
        engine.on_signal(telegram(-1))
        for message, (actual, delta) in enumerate([(0, -2), (1, -3), (-1, -1), (-2, 0), (-3, 1)], 2):
            with self.subTest(actual=actual):
                self.broker.actual = actual
                self.broker.orders.clear()
                event = telegram(-1, message)
                self.assertTrue(engine.on_signal(event))
                self.assertFalse(engine.on_signal(event))
                self.assertEqual(self.broker.orders, [('net', delta, -2)] if delta else [])
                self.assertEqual(engine.strategy_positions(), Positions(-1, -1))

    def test_fixed_new_h3_target_commits_when_actual_already_matches(self):
        engine = FixedPortfolioEngine(self.store, self.broker, 'TMFK6')
        engine.on_signal(telegram(-1))
        self.broker.actual = 0
        self.broker.orders.clear()
        self.assertTrue(engine.on_signal(self.event('1', 1)))
        self.assertEqual(self.broker.orders, [])
        self.assertEqual(engine.strategy_positions(), Positions(1, -1))
        self.assertEqual(engine.state().expected, 0)

    def test_fixed_delayed_h2_grace_cannot_add_exposure_to_actual_position(self):
        with self.store.db:
            self.engine.save(State(expected=-2))
        engine = FixedPortfolioEngine(self.store, self.broker, 'TMFK6')
        self.broker.actual = -2
        engine.on_signal(telegram(-1))
        self.broker.actual = 0
        self.broker.orders.clear()
        event = telegram(1, 2, sent=datetime.now(timezone.utc) - timedelta(seconds=32))
        self.assertFalse(engine.on_signal(event))
        self.assertEqual(self.broker.orders, [])
        self.assertEqual(engine.strategy_positions(), Positions(-2, -1))

    def test_fixed_restart_reconciles_original_fill_when_previous_inventory_differed(self):
        engine = FixedPortfolioEngine(self.store, self.broker, 'TMFK6')
        engine.on_signal(self.event('1', -1))
        engine.on_signal(telegram(-1))
        self.broker.actual = 1
        with patch.object(self.broker, 'send_and_confirm', side_effect=TradingError('斷線')):
            with self.assertRaises(TradingError):
                engine.on_signal(telegram(-1, 2))
        payload = self.store.pending()
        self.assertEqual((payload['previous'], payload['strategy_previous']), (1, -2))
        evidence = dict(previous_position=1, target_position=-2, quantity=3, side='sell',
                        trade_id='original', contract_code='TMFK6', intent_id=payload['trigger'])
        with self.store.db:
            self.store.db.execute('CREATE TABLE shioaji_order_state (id INTEGER PRIMARY KEY, payload TEXT)')
            self.store.db.execute('INSERT INTO shioaji_order_state VALUES (1,?)',
                                  (json.dumps(dict(pending=evidence)),))
        api = MagicMock()
        api.list_trades.return_value = [dict(order=dict(id='original', action='sell', quantity=3),
                                            contract=dict(code='TMFK6'),
                                            status=dict(status='Filled', deal_quantity=3))]
        with patch.object(shared, '_refresh_status'), patch.object(shared, '_contract'), \
                patch.object(shared, '_read_positions', return_value=[]), \
                patch.object(shared, 'validate_tmf_account'), \
                patch.object(shared, '_net_position', return_value=-2):
            reconcile_filled_order(self.store, api, Path(self.temp.name) / 'backup.sqlite', self.temp.name)
        self.assertIsNone(self.store.pending())
        self.assertEqual(engine.strategy_positions(), Positions(-1, -1))
        api.place_order.assert_not_called()

    def test_h2_journal_ignores_history_and_waits_for_complete_lines(self):
        path = Path(self.temp.name) / 'journal.jsonl'
        path.write_text(json.dumps(telegram(1)) + '\n', encoding='utf-8')
        journal = SignalJournal(path, 'h2')
        self.assertIsNone(journal.peek())
        event = telegram(-1, 2)
        with path.open('a', encoding='utf-8') as file:
            file.write(json.dumps(dict(event, route='h')) + '\n')
            file.write(json.dumps(event))
        self.assertIsNone(journal.peek())
        with path.open('a', encoding='utf-8') as file:
            file.write('\n')
        parsed, offset = journal.peek()
        self.assertEqual(parsed, event)
        self.assertEqual(journal.peek(), (parsed, offset))
        journal.offset = offset
        self.assertIsNone(journal.peek())
