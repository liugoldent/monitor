"""Offline tests for the API_KEY3 history, timing and netting rules."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent), str(BASE.parent / 'h3-common')]

from api_key3_history import Curve, MarketPrices, PreviousBarPending
from api_key3_monitor import Key3Broker, LiveTrades, connect, startup_notice
from api_key3_l500 import L500Feed, L500Notice, entry_block, read_target
from l_simulation import HEADER
from api_key3_peer_fills import confirmed_fill
from api_key3_replay import RoutedHistory, SnapshotUnavailable, replay_trades
from api_key3_strategy import ConditionalPortfolio
from api_key3_reports import TradeReports, replay
from order_units import api_key3_units
from api_key3_yahoo import yahoo_quote
from h2_trade_history import TradeCorrection
from h_core import Store, TradingError
from net_positions import Positions, save_positions
from reconcile import reconcile_filled_order
from runtime import LedgerError, RolloverPause
import shioaji_tmf_target as shared


START = datetime(2026, 11, 26, 1, 0, tzinfo=timezone.utc)


class Broker:
    def __init__(self):
        self.actual, self.guard, self.orders = 0, {}, []
        self.confirmed_price = '20000'
        self.cancel_checks = 0

    def check_rollover(self):
        pass

    def cancel_working_orders(self, key, preflight):
        preflight()
        self.cancel_checks += 1

    def startup_position(self):
        return self.position()

    def position(self):
        return self.actual

    def send_and_confirm(self, delta, phase, target):
        self.preflight()
        self.orders.append((delta, target))
        self.actual = target
        return target


class ConditionalTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.db.close)
        self.broker = Broker()
        self.messages = []
        self.prices = {}
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.paths = {leg: Path(directory.name) / (leg + '.jsonl') for leg in ('h2', 'h3')}
        for path in self.paths.values():
            path.touch()
        self.seq = {'h2': 0, 'h3': 0}

    def engine(self, h2=None, h3=None, *, seed=None):
        initial = Curve(direction=1, entry='20000', at=START.timestamp()-120, closed=10)
        if seed is None:
            seed = {'h2': h2 or initial, 'h3': h3 or initial}, Positions()
        history = RoutedHistory(seed, self.paths['h2'], self.paths['h3'], self)
        return ConditionalPortfolio(self.store, self.broker, 'TMFL6', self.messages.append,
                                    history=history, started_at=START.timestamp())

    def at(self, at):
        return self.prices[at]

    def record(self, leg, event):
        with self.paths[leg].open('a', encoding='utf-8', newline='\n') as handle:
            handle.write(json.dumps(event) + '\n')

    def emit(self, engine, source, direction, seconds, price, *, age=0):
        self.seq[source] += 1
        seq = self.seq[source]
        at = START + timedelta(seconds=seconds)
        self.prices[at.timestamp()] = Decimal(price)
        counters = f'(B={int(direction == 1)} S={int(direction == -1)})'
        event = dict(event='received', received_at=at.isoformat(), direction=direction,
                     signal_key=f'{source}-dual:{seq}', source_kind='concord_sqlite')
        if source == 'h2':
            event.update(route='h2', source='h2_dual_source', text=f'浩克2V3 訊號通知 {counters}')
        else:
            event.update(route='h', source='h3_dual_source',
                         source_reference={'rowid': seq, 'signal_id': 1}, text=f'浩克3V3 訊號通知 {counters}')
        self.record(source, event)
        return engine.on_signal(event, now=at + timedelta(seconds=age))

    def set_l500_unit(self, value):
        env = patch.dict(os.environ, API_KEY3_L500_UNIT=str(value))
        env.start()
        self.addCleanup(env.stop)
        api_key3_units.cache_clear()
        self.addCleanup(api_key3_units.cache_clear)

    def test_l500_nets_against_h2_then_reverses(self):
        self.set_l500_unit(1)
        engine = self.engine()
        engine.l500_notice = lambda: L500Notice(5, 1698, False)
        self.emit(engine, 'h3', -1, 1, 19200)
        self.emit(engine, 'h2', -1, 2, 19900)
        self.emit(engine, 'h2', 1, 3, 20000)
        self.assertEqual(engine.strategy_positions(), Positions(h2=1))
        self.assertIn('**L500**：目前連輸 5 筆，跟單條件未啟動，目標 0 口。距前高 1,698 點', self.messages[-1])
        self.broker.orders.clear()
        for i, target in enumerate((-1, 1)):
            engine.follow_l500(f'l500:{i}', target, START.timestamp()+4+i, lambda: None,
                               L500Notice(7+i, 2150+i*100, True))
            self.assertEqual(engine.strategy_positions(), Positions(h2=1, l500=target))
        for source, message in zip(('H3', 'H2', 'H2', 'L500', 'L500'), self.messages):
            self.assertTrue(message.startswith(f'【API_KEY3｜{source} '))
            self.assertEqual([row.split('**')[1] for row in message.splitlines() if row.startswith('- ')],
                             ['H2', 'H3', 'L500'])
            self.assertEqual(message.count('距前高'), 3)
            self.assertIn('**本次委託**', message)
            self.assertIn('**各策略持倉**', message)
        self.assertIn('跟單空 1 口。距前高 2,150 點', self.messages[-2])
        self.assertIn('收到翻多訊號後轉為多 1 口。距前高 2,250 點', self.messages[-1])
        self.assertEqual(self.broker.orders, [(-1, 0), (2, 2)])

    def test_reports_reversal_export_failure_and_restart(self):
        self.set_l500_unit(1)
        engine = self.engine()
        folder = self.paths['h2'].parent / 'reports'
        engine.reports = TradeReports(self.store.db, folder)
        def follow(i, size, px):
            self.broker.confirmed_price = px
            engine.follow_l500(f'l500:{i}', size, START.timestamp()+i, lambda: None,
                               L500Notice(7, 2100, True))
        follow(1, -1, '20001')
        with patch('api_key3_reports.export', side_effect=PermissionError):
            follow(2, 1, '19990.5')
        self.assertIn('L500 平倉毛損益：+105 元', self.messages[-1])
        self.assertIn('報表更新失敗', self.messages[-1])
        self.assertIsNone(self.store.pending())
        follow(3, 0, '19988')
        self.assertIn('L500 平倉毛損益：-25 元', self.messages[-1])
        path = folder / 'l500_trade.csv'
        saved = path.read_bytes()
        TradeReports(self.store.db, folder).refresh()
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(len(saved.splitlines()), 5)
        self.assertEqual(self.broker.orders, [(-1, -1), (2, 1), (-1, 0)])
        self.assertEqual(len((folder / 'h2_trade.csv').read_bytes().splitlines()), 1)

    def test_multi_leg_attribution_rollover_recovery_and_missing_fills(self):
        def net(key, before, after, px, recovered=False):
            payload = dict(trigger=key, positions_before=before, positions_after=after,
                           previous=sum(before.values()), target=sum(after.values()),
                           api_key3_signal={'at': 1})
            if recovered:
                self.store.audit('pyramid_order_reconciled', dict(pending=payload, broker_fill_price=px))
            else:
                self.store.audit('api_key_net_confirmed', dict(payload, broker_fill_price=px))
        pair = dict(h2=-1, h3=-1)
        net('one', {}, pair, '20100')
        for phase, old, new, px in [('roll_close', -2, 0, '20000'), ('roll_open', 0, -2, '20500')]:
            self.store.audit('pyramid_auto_rollover_leg_confirmed', dict(broker_fill_price=px,
                payload=dict(trigger=phase, phase=phase, previous=old, target=new)))
        net('two', pair, {}, '20550', recovered=True)
        net('three', {}, dict(h2=1), None)
        net('four', dict(h2=1), {}, '21000')
        rows = replay(self.store.db)
        for name in ('h2', 'h3'):
            self.assertEqual(rows[name][1]['gross_pnl_twd'], 1000)
            self.assertEqual(rows[name][3]['gross_pnl_twd'], -500)
        self.assertIsNone(rows['h2'][-1]['gross_pnl_twd'])
        self.assertEqual(rows['h2'][-1]['entry_source'], 'missing')

    def test_no_order_quote_is_not_a_broker_fill(self):
        with self.store.db:
            self.store.db.execute('CREATE TABLE api_key3_signal_quotes(signal_id,contract,price)')
            self.store.db.execute("INSERT INTO api_key3_signal_quotes VALUES ('internal','TMFL6','20000')")
        self.store.audit('api_key_net_confirmed', dict(trigger='internal', previous=0, target=0,
            positions_before={}, positions_after=dict(h2=1,h3=-1), api_key3_signal={'at': 1}))
        rows = replay(self.store.db)
        for name in ('h2', 'h3'):
            self.assertEqual(rows[name][0]['price_source'], 'signal_quote')
            self.assertIsNone(rows[name][0]['broker_avg_price'])

    def test_startup_reconciles_signed_books_not_config_or_history(self):
        units = SimpleNamespace(h2=2, h3=1, l500=1)
        held = Positions(h2=2, h3=-1, l500=-1)
        def notice(actual):
            return startup_notice(units, held, Positions(h2=2), actual)
        self.assertIn('H2 加碼 2口，帳本 +2口', notice(0))
        self.assertIn('H3 加碼 1口，帳本 -1口', notice(0))
        self.assertIn('L500 跟單 1口，帳本 -1口', notice(0))
        self.assertIn('三策略帳本淨合計 +0口｜券商 +0口｜✅ 一致', notice(0))
        self.assertIn('券商減帳本 -2口', notice(-2))
        self.assertIn('換月原委託待核對', notice(None))
        self.assertNotIn('一致', notice(None))

    def test_l500_preserves_h_targets_and_history(self):
        self.set_l500_unit(1)
        engine = self.engine(seed=({'h2': Curve(direction=1, entry='20000', closed=10,
                                                longest_streak=4, equity=-500),
                                   'h3': Curve(direction=1, entry='20000', closed=10)},
                                  Positions(h2=1)))
        self.emit(engine, 'h3', -1, 1, 19000)
        before = engine.curves()
        self.assertEqual(engine.strategy_positions(), Positions(h2=1, h3=-1))
        def follow(index, target):
            return engine.follow_l500(f'l500:{index}', target, START.timestamp()+index, lambda: None, '')
        self.assertTrue(follow(2, -1))
        self.assertEqual(engine.curves(), before)
        self.assertFalse(follow(2, 1))
        engine.l500_notice = lambda: L500Notice(7, 2150, True)
        self.emit(engine, 'h3', 1, 3, 18000)
        self.assertIn('**L500**：目前連輸 7 筆，尚未回到前高，維持空 1 口。距前高 2,150 點', self.messages[-1])
        self.assertEqual(engine.strategy_positions(), Positions(h2=1, l500=-1))
        self.assertTrue(follow(4, 1))
        self.assertTrue(follow(5, 0))
        self.assertEqual(self.broker.orders, [(-1, -1), (1, 0), (2, 2), (-1, 1)])
        self.assertEqual(engine.strategy_positions(), Positions(h2=1))

    def chips(self, values, minute='09:01:00'):
        path = self.paths['h2'].with_name('mxf_value.csv')
        path.write_text('time,tx_bvav,mtx_bvav,mtx_tbta,mtx_bvav_avg\n'
                        '2026-11-26 09:00:00,1,2,3,99\n'
                        f'2026-11-26 {minute},{values},100\n')
        return path

    def test_l500_requires_change_in_any_raw_field(self):
        now = START.timestamp()+63
        for values in ('2,2,3', '1,3,3', '1,2,4'):
            self.assertIsNone(entry_block(self.chips(values), now))
        for values in ('1,2,3.0', '1,,4', 'NaN,2,4', '1,2'):
            self.assertTrue(entry_block(self.chips(values), now))
        self.assertTrue(entry_block(self.chips('2,2,3'), now+90))
        self.assertTrue(entry_block(self.chips('2,2,3', '09:00:00'), now))
        self.assertTrue(entry_block(self.chips('2,2,3', '09:02:00'), now+60))

    def l500_fixture(self, units=1):
        self.set_l500_unit(units)
        self.chips('1,-521,4')
        engine = self.engine()
        path = self.paths['h2'].with_name('l500.csv')
        rows = [HEADER, '2026-11-26 08:53:00,enter,bull,20000,,1']
        for i in range(1, 7):
            ts = (START + timedelta(hours=8, minutes=i-7)).strftime('%Y-%m-%d %H:%M:%S')
            old, new, price = ('bull', 'bear', 19700) if i%2 else ('bear', 'bull', 20000)
            rows.extend([f'{ts},exiting,{old},{price},-3000,1', f'{ts},enter,{new},{price},,1'])
        path.write_text('\n'.join(rows))
        at = START.timestamp()+60
        engine.live_quote = MagicMock(return_value=('TMFL6', Decimal(19700), at, at+1, 'sinopac_snapshot'))
        return engine, L500Feed(path), at

    def test_l500_stalled_chips_block_entry_but_permit_exit(self):
        engine, feed, at = self.l500_fixture()
        self.chips('1,2,3')
        stats = SimpleNamespace(losses=7, drawdown=21000, following=True)
        with patch('api_key3_l500.time.time', return_value=at+3):
            feed.submit(engine, feed.version(), at, -1, stats, True)
            self.chips('2,2,3')
            feed.submit(engine, feed.version(), at, -1, stats, True)
            self.assertEqual(self.broker.orders, [])
            self.assertIn('三項均未變動', self.messages[-1])
            engine.follow_l500('l500:1', 1, at, lambda: None, '')
            self.chips('1,2,3')
            feed.submit(engine, feed.version(), at+1, -1, stats, True)
        self.assertEqual(self.broker.orders, [(1, 1), (-1, 0)])
        self.assertIn('只平倉不反手', self.messages[-1])

    def test_l500_receipt_time_and_threshold(self):
        engine, feed, at = self.l500_fixture(3)
        self.assertEqual(read_target(feed.path)[1], 0)
        with patch('api_key3_l500.time.time', return_value=at+2):
            feed.poll(engine)
            feed.poll(engine)
            L500Feed(feed.path).poll(engine)
        engine.live_quote.assert_called_once_with(f'l500:raw:{int(at)}', -1, at)
        self.assertEqual(self.broker.orders, [(-3, -3)])
        self.assertEqual(feed.notice(), L500Notice(7, 2100, True))
        self.set_l500_unit(0)
        with self.assertRaises(LedgerError):
            engine.strategy_positions()
        self.assertEqual(self.broker.cancel_checks, 0)

    def test_l500_disabled_no_quote_or_order(self):
        engine, feed, at = self.l500_fixture(0)
        with patch('api_key3_l500.time.time', return_value=at+2):
            feed.poll(engine)
        engine.live_quote.assert_not_called()
        self.assertFalse(self.broker.orders)
        self.assertIsNone(self.store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='api_key3_l500_curve'").fetchone())

    def test_l500_stale_and_before_start_only_update_history(self):
        engine, feed, at = self.l500_fixture()
        self.prices[at] = 19700
        with patch('api_key3_l500.time.time', return_value=at+31):
            feed.poll(engine)
        self.assertIn('舊訊號不補單', self.messages[-1])
        self.chips('2,521,3', '09:02:00')
        self.prices[at+60] = 20000
        engine.started_at = at+61
        with patch('api_key3_l500.time.time', return_value=at+62):
            feed.poll(engine)
        engine.live_quote.assert_not_called()
        self.assertFalse(self.broker.orders)
        self.assertEqual(feed.notice(), L500Notice(8, 2400, True))

    def test_l500_quote_expired_during_lookup(self):
        engine, feed, at = self.l500_fixture()
        clock = MagicMock(return_value=at+2)
        def late(*args):
            clock.return_value = at+31
            return 'TMFL6', 19700, at+30, at+31, 'sinopac_tick'
        engine.live_quote.side_effect = late
        with patch('api_key3_l500.time.time', clock):
            feed.poll(engine)
        self.assertFalse(self.broker.orders)
        self.assertIn('舊訊號不補單', self.messages[-1])

    def test_l500_skips_unrelated_peer_and_uses_yahoo(self):
        engine, feed, at = self.l500_fixture()
        broker = SimpleNamespace(check=MagicMock(), contract_code='TMFL6', live_trades=None,
                                 snapshot_quote=MagicMock(side_effect=SnapshotUnavailable('timeout')))
        engine.live_quote = lambda *args: Key3Broker.signal_quote(broker, *args)
        quote = ('TMFL6', Decimal(19700), at, at+1, 'yahoo')
        with patch('api_key3_l500.time.time', return_value=at+2), patch(
                'api_key3_peer_fills.confirmed_fill') as peer, patch(
                'api_key3_monitor.yahoo_quote', return_value=quote) as yahoo:
            feed.poll(engine)
        broker.snapshot_quote.assert_called_once()
        peer.assert_not_called()
        yahoo.assert_called_once_with('TMFL6', 10)
        self.assertEqual(self.broker.orders, [(-1, -1)])

    def test_l500_rechecks_time_before_order(self):
        engine, feed, at = self.l500_fixture()
        with patch('api_key3_l500.time.time', return_value=at+2) as clock:
            def inventory():
                clock.return_value = at+31
                return 0
            self.broker.startup_position = inventory
            with self.assertRaises(RolloverPause):
                feed.poll(engine)
            feed.poll(engine)
        self.assertFalse(self.broker.orders)

    def test_l500_only_latest_closed_bar_as_last_resort(self):
        engine, feed, at = self.l500_fixture()
        engine.live_quote.side_effect = SnapshotUnavailable('no price')
        self.latest_closed = MagicMock(side_effect=[(at-120, 19700), (at-60, 19700)])
        with patch('api_key3_l500.time.time', return_value=at+2):
            feed.poll(engine)
            self.assertFalse(self.broker.orders)
            feed.poll(engine)
        self.assertEqual(self.broker.orders, [(-1, -1)])

    def test_l500_strict_cross_and_recovery_without_paper_updates(self):
        engine, feed, at = self.l500_fixture()
        self.chips('1,-500,4')
        with patch('api_key3_l500.time.time', return_value=at+2) as clock:
            feed.poll(engine)
            engine.live_quote.assert_not_called()
            self.chips('1,-521,4')
            feed.poll(engine)
            clock.return_value = at+62
            self.chips('2,510,4', '09:02:00')
            engine.live_quote.return_value = ('TMFL6', 17600, at+60, at+61, 'sinopac_tick')
            feed.poll(engine)
        self.assertEqual(self.broker.orders, [(-1, -1), (1, 0)])
        self.assertEqual(feed.notice(), L500Notice(0, 0, False))

    def test_l500_does_not_correct_external_inventory(self):
        self.set_l500_unit(1)
        engine = self.engine()
        self.broker.actual = 1
        self.assertFalse(engine.follow_l500('l500:1', -1, START.timestamp(), lambda: None, ''))
        self.assertEqual(self.broker.orders, [])
        self.assertEqual(self.broker.cancel_checks, 0)

    def test_rollover_only_changes_tv_close_for_old_position(self):
        engine = self.engine()
        self.path = self.paths['h3'].with_name('market.csv')
        self.path.with_name('換月.json').write_text(json.dumps({
            '換月點數': 100, '生效時間': START.isoformat()}), encoding='utf-8')
        self.emit(engine, 'h3', -1, 1, 19300)
        curve = engine.curves()['h3']
        self.assertEqual(curve.drawdown, 800)
        self.assertEqual(curve.entry, '19300')
        self.emit(engine, 'h3', 1, 2, 19400)
        self.assertEqual(engine.curves()['h3'].drawdown, 900)

    def test_archived_rollover_survives_reset_and_ignores_broker_prices(self):
        engine = self.engine()
        self.path = self.paths['h3'].with_name('market.csv')
        at = START + timedelta(seconds=1)
        self.path.with_name('換月紀錄.json').write_text(json.dumps({
            'h3-dual:1': {'出場時間': at.isoformat(), '點數': '-100'}}), encoding='utf-8')
        self.emit(engine, 'h3', -1, 1, 19300)
        self.assertEqual(engine.curves()['h3'].drawdown, 600)
        engine.history.attach_quote_ledger(self.store.db, writable=True)
        with self.store.db:
            self.store.db.execute('INSERT INTO api_key3_signal_quotes VALUES (?,?,?,?,?,?,?)',
                ('h3-dual:1', at.timestamp(), 'TMFL6', '19300', at.timestamp(), at.timestamp(), 'sinopac_tick'))
        curves, _ = engine.history.replay()
        self.assertEqual(curves['h3'].drawdown, 700)

    def test_single_loss_triggers_one_contract_and_exact_recovery_exits(self):
        engine = self.engine()
        self.assertEqual(self.broker.orders, [])
        self.emit(engine, 'h3', -1, 1, 19000)
        self.assertEqual(engine.strategy_positions(), Positions(h3=-1))
        self.emit(engine, 'h3', 1, 2, 18000)
        self.assertEqual(engine.strategy_positions(), Positions())
        self.assertEqual(self.broker.orders, [(-1, -1), (1, 0)])
        self.assertEqual(engine.curves()['h3'].drawdown, 0)
        self.assertIn('目標歸零。距前高 0 點', self.messages[-1])
        self.assertIn('已回到前高，跟單條件解除，目標歸零', self.messages[-1])
        self.assertIn('券商庫存：空 1 口 → 0 口\n實際下單：買進 1 口', self.messages[-1])

    def test_corrected_reversal_entry_drives_next_closed_trade_and_max_drawdown(self):
        engine = self.engine()
        first = START + timedelta(seconds=1)
        with patch('api_key3_replay.read_entry_prices', return_value={'h3': {first: Decimal('18800')}}):
            self.emit(engine, 'h3', -1, 1, 19000)
            curve = engine.curves()['h3']
            self.assertEqual((curve.equity, curve.entry, curve.max_drawdown), ('-1000', '18800', '1000'))
            self.emit(engine, 'h3', 1, 2, 19100)
            curve = engine.curves()['h3']
            self.assertEqual((curve.equity, curve.entry, curve.max_drawdown), ('-1300', '19100', '1300'))

    def test_startup_refresh_repairs_virtual_history_without_replaying_orders(self):
        engine = self.engine()
        self.emit(engine, 'h3', -1, 1, 19000)
        at = START + timedelta(seconds=1)
        with patch('api_key3_replay.read_trade_corrections', return_value={
            ('h3-dual:1', at, 'bear'): TradeCorrection(
                at + timedelta(seconds=1), Decimal('19100'), Decimal('19100')),
        }):
            corrected, _ = engine.history.replay()
        engine.broker.guard['pending'] = True
        engine.refresh_virtual_history(corrected)
        self.assertEqual(engine.curves()['h3'].entry, '19000')
        engine.broker.guard.clear()
        engine.refresh_virtual_history(corrected)
        self.assertEqual(engine.curves(), corrected)
        self.assertEqual(engine.curves()['h3'].entry, '19100')
        self.assertEqual(engine.broker.orders, [(-1, -1)])
        self.assertEqual(engine.strategy_positions(), Positions(h3=-1))

    def test_signal_updates_curves_saved_before_mdd_was_recorded(self):
        engine = self.engine()
        with self.store.db:
            saved = json.loads(self.store.db.execute('SELECT payload FROM api_key3_curves').fetchone()[0])
            for curve in saved.values():
                del curve['max_drawdown']
            self.store.db.execute('UPDATE api_key3_curves SET payload=?', (json.dumps(saved),))

        self.assertTrue(self.emit(engine, 'h3', -1, 1, 19000))
        self.assertIn('距前高 1,000 點', self.messages[-1])

    def test_short_flip_notification_explains_both_targets_and_difference_order(self):
        h2 = Curve(equity='-1100.0', longest_streak=5, direction=-1, entry='20000',
                   at=START.timestamp()-120, closed=10, max_drawdown='1750')
        h3 = Curve(equity='-1505', large_loss=True, direction=1, entry='20000',
                   at=START.timestamp()-120, closed=10, max_drawdown='1505')
        engine = self.engine(seed=({'h2': h2, 'h3': h3}, Positions(h2=-1, h3=1)))
        self.emit(engine, 'h3', -1, 1, 20746)
        self.assertEqual(self.broker.orders, [(-2, -2)])
        self.assertEqual(self.messages, [
            '【API_KEY3｜H3 反手做空】\n\n**各策略持倉**\n'
            '🔴 H2：空 1 口\n🔴 H3：多 1 口 → 空 1 口\n⚪ L500：0 口\n\n'
            '**本次委託**\n券商庫存：0 口 → 空 2 口\n實際下單：賣出 2 口\n'
            '成交均價：20,000\n成交狀態：✅ 已確認\n\n**跟單狀態**\n'
            '- **H2**：先前連輸 5 筆，尚未回到前高，維持空 1 口。距前高 1,100 點\n'
            '- **H3**：先前單筆虧損達 1,000 點，尚未回到前高，收到翻空訊號後轉為空 1 口。距前高 759 點\n'
            '- **L500**：跟單已停用，目標 0 口。回撤資料暫無'
        ])
        engine.l500_notice = L500Feed(self.paths['h2'].with_name('missing.csv')).notice
        self.emit(engine, 'h3', -1, 2, 20746)
        self.assertIn('**L500**：資料暫缺，目標 0 口。回撤資料暫無', self.messages[-1])
        self.assertEqual(self.broker.orders, [(-2, -2)])
        self.assertIn('券商庫存：空 2 口 → 空 2 口', self.messages[-1])
        self.assertIn('本次未下單', self.messages[-1])
        self.assertNotIn('成交均價', self.messages[-1])

    def test_fresh_signal_targets_short_one_from_actual_long_one(self):
        engine = self.engine()
        self.broker.actual = 1
        self.emit(engine, 'h3', -1, 1, 19000)
        self.assertEqual(self.broker.orders, [(-2, -1)])
        self.assertEqual(engine.strategy_positions(), Positions(h3=-1))
        self.broker.actual = 0
        self.emit(engine, 'h3', -1, 2, 19000)
        self.assertEqual(self.broker.orders, [(-2, -1), (-1, -1)])

    def test_historical_recovery_updates_target_without_sending_until_fresh_signal(self):
        engine = self.engine()
        self.emit(engine, 'h3', -1, 1, 19000)
        self.emit(engine, 'h3', 1, 2, 18000, age=60)
        self.assertEqual(engine.strategy_positions(), Positions())
        self.assertEqual(self.broker.actual, -1)
        self.assertEqual(self.broker.orders, [(-1, -1)])
        self.emit(engine, 'h3', 1, 65, 18000)
        self.assertEqual(self.broker.orders, [(-1, -1), (1, 0)])

    @patch.dict(os.environ, API_KEY3_H2_UNIT='2', API_KEY3_H3_UNIT='3')
    def test_units_scale_orders_only_and_restart_does_not_resize(self):
        api_key3_units.cache_clear()
        self.addCleanup(api_key3_units.cache_clear)
        engine = self.engine()
        self.emit(engine, 'h3', -1, 1, 19625)
        self.emit(engine, 'h3', 1, 2, 20000)
        self.assertEqual(engine.curves()['h3'].drawdown, 750)
        self.emit(engine, 'h2', -1, 2, 20000)
        self.emit(engine, 'h2', 1, 3, 19700)
        self.assertEqual(engine.strategy_positions(), Positions(h3=3, h2=2))
        self.assertFalse(Positions(h3=2, h2=3).valid_key3_size())
        restarted = self.engine()
        self.assertEqual(self.broker.orders, [(3, 3), (2, 5)])
        self.emit(restarted, 'h3', -1, 4, 20750)
        self.assertEqual(self.broker.orders[-1], (-5, 0))

    @patch.dict(os.environ, API_KEY3_H3_UNIT='1')
    def test_changed_unit_blocks_restart_with_open_leg(self):
        api_key3_units.cache_clear()
        self.addCleanup(api_key3_units.cache_clear)
        engine = self.engine()
        self.emit(engine, 'h3', -1, 1, 19625)
        self.emit(engine, 'h3', 1, 2, 20000)
        os.environ['API_KEY3_H3_UNIT'] = '2'
        api_key3_units.cache_clear()
        with self.assertRaisesRegex(LedgerError, '帳本口數'):
            self.engine()
        self.assertEqual(self.broker.orders, [(1, 1)])

    def test_cross_entry_requires_later_timestamp_and_recovery_clears_both_legs(self):
        engine = self.engine()
        self.emit(engine, 'h3', -1, 1, 19625)
        self.emit(engine, 'h3', 1, 2, 20000)
        self.assertEqual(engine.curves()['h3'].drawdown, 750)
        self.emit(engine, 'h2', -1, 2, 20000)
        self.assertEqual(engine.strategy_positions(), Positions(h3=1))
        self.emit(engine, 'h2', 1, 3, 19700)
        self.assertEqual(engine.strategy_positions(), Positions(h3=1, h2=1))
        self.emit(engine, 'h3', -1, 4, 20750)
        self.assertEqual(engine.strategy_positions(), Positions())
        self.assertEqual(self.broker.orders, [(1, 1), (1, 2), (-2, 0)])

    def test_h2_own_condition_survives_h3_recovery(self):
        h2 = Curve(equity='-500', losses=4, longest_streak=4, direction=1, entry='20000',
                   closed=10, at=START.timestamp()-120)
        h3 = Curve(equity='-750', drawdown_750_at=START.timestamp()-120, direction=-1,
                   entry='20000', closed=10, at=START.timestamp()-120)
        engine = self.engine(h2=h2, h3=h3)
        self.emit(engine, 'h2', -1, 1, 20000)
        self.emit(engine, 'h3', 1, 2, 19250)
        self.assertEqual(engine.strategy_positions(), Positions(h2=-1))
        self.emit(engine, 'h2', 1, 3, 19500)
        self.assertEqual(engine.strategy_positions(), Positions())

    def test_h2_waits_for_four_complete_losses(self):
        engine = self.engine()
        for i in range(1, 5):
            direction = -1 if i % 2 else 1
            self.emit(engine, 'h2', direction, i, 19900 if direction < 0 else 20000)
            self.assertEqual(engine.curves()['h2'].losses, i)
            self.assertEqual(engine.strategy_positions(), Positions(h2=1 if i == 4 else 0))
        self.assertEqual(self.broker.orders, [(1, 1)])

    def test_dual_h2_concord_entry_and_telegram_flat_use_original_times(self):
        h2 = Curve(equity='-500', losses=4, longest_streak=4, direction=1, entry='20000',
                   closed=10, at=START.timestamp()-120)
        engine = self.engine(h2=h2)
        first = START + timedelta(seconds=1)
        self.prices[first.timestamp()] = Decimal('19900')
        entry = dict(event='received', route='h2', source='h2_dual_source',
                     source_kind='concord_sqlite', signal_key='h2-dual:1',
                     direction=-1, received_at=first.isoformat())
        self.record('h2', entry)
        self.assertTrue(engine.on_signal(entry, now=first))
        self.assertFalse(engine.on_signal(entry, now=first))
        self.assertEqual(engine.strategy_positions(), Positions(h2=-1))

        second = first + timedelta(seconds=1)
        self.prices[second.timestamp()] = Decimal('19800')
        received = second + timedelta(seconds=12)
        exit_signal = dict(entry, source_kind='telegram', signal_key='h2-dual:2', direction=0,
                           received_at=second.isoformat(), relay_received_at=received.isoformat())
        self.record('h2', exit_signal)
        self.assertTrue(engine.on_signal(exit_signal, now=received))
        self.assertEqual(engine.curves()['h2'].at, second.timestamp())
        self.assertEqual(engine.strategy_positions(), Positions())
        self.assertEqual(self.broker.orders, [(-1, -1), (1, 0)])

    def test_replay_rebuilds_curve_without_opening_and_restart_loads_state(self):
        engine = self.engine()
        self.emit(engine, 'h3', -1, -10, 19000, age=60)
        self.assertTrue(engine.curves()['h3'].large_loss)
        self.assertEqual(self.broker.orders, [])
        restarted = self.engine()
        self.emit(restarted, 'h3', 1, 1, 19100)
        self.assertEqual(restarted.strategy_positions(), Positions(h3=1))
        self.assertEqual(self.broker.orders, [(1, 1)])

    def test_opposite_legs_net_to_zero_and_h3_flat_releases_cross_h2(self):
        h3 = Curve(equity='-750', longest_streak=2, losses=2,
                   drawdown_750_at=START.timestamp()-120, direction=-1,
                   entry='20000', closed=10, at=START.timestamp()-120)
        engine = self.engine(h3=h3)
        self.emit(engine, 'h2', -1, 1, 20000)
        self.emit(engine, 'h3', 1, 2, 20000)
        self.assertEqual(engine.strategy_positions(), Positions(h3=1, h2=-1))
        self.assertEqual(self.broker.actual, 0)
        self.emit(engine, 'h3', 0, 3, 20750)
        self.assertEqual(engine.strategy_positions(), Positions())
        self.assertEqual(self.broker.orders, [(-1, -1), (1, 0)])

    def test_uncertain_submission_keeps_guard_and_defers_history_commit(self):
        def uncertain(*args):
            raise TradingError('原委託待核對')

        engine = self.engine()
        self.broker.send_and_confirm = uncertain
        self.broker.actual = 1
        with self.assertRaises(TradingError):
            self.emit(engine, 'h3', -1, 1, 19000)
        self.assertEqual(self.store.pending()['trigger'], 'h3-dual:1')
        self.assertFalse(engine.curves()['h3'].large_loss)
        self.assertEqual(engine.strategy_positions(), Positions())

        pending = self.store.pending()
        guard = dict(previous_position=1, target_position=-1, quantity=2, side='sell',
                     trade_id='original', contract_code='TMFL6', intent_id=pending['trigger'])
        with self.store.db:
            self.store.db.execute('CREATE TABLE shioaji_order_state (id INTEGER PRIMARY KEY, payload TEXT)')
            self.store.db.execute('INSERT INTO shioaji_order_state VALUES (1,?)',
                                  (json.dumps(dict(pending=guard)),))
        api = MagicMock()
        api.list_trades.return_value = [dict(
            order=dict(id='original', action='sell', quantity=2), contract=dict(code='TMFL6'),
            status=dict(status='Filled', deal_quantity=2))]
        with tempfile.TemporaryDirectory() as directory, patch.object(shared, '_refresh_status'), \
                patch.object(shared, '_contract'), patch.object(shared, '_read_positions', return_value=[]), \
                patch.object(shared, 'validate_tmf_account'), patch.object(shared, '_net_position', return_value=-1):
            reconcile_filled_order(self.store, api, Path(directory) / 'backup.sqlite', directory)
        self.assertIsNone(self.store.pending())
        self.assertTrue(engine.curves()['h3'].large_loss)
        self.assertEqual(engine.strategy_positions(), Positions(h3=-1))
        self.assertEqual(self.store.db.execute('SELECT id FROM signals').fetchone()[0], 'h3-dual:1')
        api.place_order.assert_not_called()

    def test_proved_zero_fill_commits_history_without_reprocessing_same_signal(self):
        def rejected(*args):
            self.store.resolve_rejected(self.store.pending(), {'filled_quantity': 0})
            raise TradingError('已核對零成交')

        engine = self.engine()
        self.broker.send_and_confirm = rejected
        with self.assertRaises(TradingError):
            self.emit(engine, 'h3', -1, 1, 19000)
        self.assertTrue(engine.curves()['h3'].large_loss)
        self.assertIsNone(self.store.pending())
        self.assertEqual(engine.strategy_positions(), Positions())
        original = json.loads(self.paths['h3'].read_text(encoding='utf-8'))
        self.assertFalse(engine.on_signal(original, now=START + timedelta(seconds=1)))

    def test_history_target_with_manual_short_or_long_ignores_old_projection(self):
        def events(direction, prices):
            for offset, price in enumerate(prices):
                at = START.timestamp() - 100 + offset
                if offset:
                    yield at, 0, Decimal(price)
                    direction *= -1
                yield at, direction, Decimal(price)

        seed = replay_trades(events(-1, [20000, 20100, 20000, 20100, 20000]),
                             events(-1, [20000, 19900, 20000]))
        self.assertEqual(seed[1], Positions(h2=-1))
        engine = self.engine(seed=seed)
        self.assertEqual(engine.strategy_positions(), Positions())
        self.broker.actual = -1
        self.emit(engine, 'h3', 1, 1, '20000')
        self.assertEqual(self.broker.orders, [])
        self.assertEqual(self.broker.cancel_checks, 0)
        with self.store.db:
            save_positions(self.store, Positions(h2=1))
        self.broker.actual = 1
        self.emit(engine, 'h3', 1, 2, '20000')
        self.assertEqual(self.broker.orders, [(-2, -1)])
        self.broker.actual = 0  # Manual close while the strategy still targets a short.
        self.emit(engine, 'h3', 1, 3, '20000')
        self.assertEqual(self.broker.orders, [(-2, -1), (-1, -1)])

    def test_missing_other_leg_history_blocks_order(self):
        engine = self.engine()
        self.paths['h2'].unlink()
        self.broker.actual = 1
        with self.assertRaisesRegex(TradingError, 'H2 訊號歷史無法核對'):
            self.emit(engine, 'h3', -1, 1, 19000)
        self.assertEqual(self.broker.orders, [])
        self.assertIsNone(self.store.pending())

    def test_failed_broker_query_does_not_assume_flat(self):
        engine = self.engine()
        self.broker.position = MagicMock(side_effect=TradingError('部位查詢逾時'))
        with self.assertRaisesRegex(TradingError, '部位查詢逾時'):
            self.emit(engine, 'h3', -1, 1, 19000)
        self.assertEqual(self.broker.orders, [])
        self.assertEqual(self.broker.cancel_checks, 0)
        self.assertIsNone(self.store.pending())

    def test_market_archive_rotation_preserves_offset_and_replacement_guard(self):
        import market_archive as archive
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / archive.PRICES
            path.write_bytes(b'Record Time,Symbol,Timeframe,TradingView Time,Close\n'
                             b'2026-11-30 23:59:02,MXF1!,1,2026-11-30 23:58:00,100\n'
                             b'2026-12-01 00:00:01,MXF1!,1,2026-11-30 23:59:00,101\n')
            market = MarketPrices(path)
            market.refresh()
            with path.open('ab') as f:
                f.write(b'2027-01-01 00:00:04,MXF1!,1,2026-12-31 23:59:00,102\n')
            now = datetime(2027, 1, 2, 5, 15, tzinfo=archive.TZ)
            self.assertTrue(archive.archive_file(path, now, clock=lambda: now))
            market.refresh()
            fresh = MarketPrices(path)
            fresh.refresh()
            self.assertEqual(market.bars, fresh.bars)
            self.assertEqual(market.closed_bars, fresh.closed_bars)
            self.assertEqual(len(market.bars), 3)
            self.assertEqual(market.at(datetime(2027, 1, 1, tzinfo=archive.TZ).timestamp()), 102)
            path.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
            with self.assertRaises(LedgerError):
                market.refresh()
            self.assertEqual(self.broker.orders, [])

    def test_signal_price_uses_preceding_bar_even_if_webhook_arrives_late(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'quote.csv'
            path.write_text('Record Time,Symbol,Timeframe,TradingView Time,Close\n'
                            '2026-11-26 09:01:03,MXF1!,1,2026-11-26 09:00:00,20000\n', encoding='utf-8')
            market = MarketPrices(path)
            at = START.timestamp() + 122
            with self.assertRaises(PreviousBarPending):
                market.at(at)
            with path.open('a', encoding='utf-8') as handle:
                handle.write('2026-11-26 09:03:03,MXF1!,1,2026-11-26 09:02:00,20040\n'
                             '2026-11-26 09:03:04,MXF1!,1,2026-11-26 09:01:00,20020\n')
            self.assertEqual(market.at(at), 20020)

    def test_live_snapshot_is_used_without_webhook_and_reused_after_restart(self):
        engine = self.engine()
        engine.history.attach_quote_ledger(self.store.db, writable=True)
        at = START.timestamp() + 1
        engine.live_quote = MagicMock(return_value=('TMFL6', Decimal('18900'), at, at + .1, 'sinopac_snapshot'))
        with patch.object(self, 'at', side_effect=PreviousBarPending):
            self.assertTrue(self.emit(engine, 'h3', -1, 1, 20000))
            self.assertEqual(self.broker.orders, [(-1, -1)])
            self.assertEqual(engine.curves()['h3'].drawdown, 1100)
            restarted = self.engine()
            restarted.history.attach_quote_ledger(self.store.db)
            curves, targets = restarted.history.replay()
            self.assertEqual((curves['h3'].drawdown, targets.h3), (1100, -1))
        engine.live_quote.assert_called_once_with('h3-dual:1', -1, at)

    def test_missing_live_price_and_bar_does_not_send_or_query_again(self):
        engine = self.engine()
        engine.history.attach_quote_ledger(self.store.db, writable=True)
        engine.live_quote = MagicMock(side_effect=SnapshotUnavailable('snapshot timed out'))
        engine.history.market = SimpleNamespace(at=self.at, latest_closed=MagicMock(side_effect=PreviousBarPending))
        with self.assertRaises(RolloverPause):
            self.emit(engine, 'h3', -1, 1, 18900)
        event = json.loads(self.paths['h3'].read_text(encoding='utf-8'))
        with self.assertRaises(RolloverPause):
            engine.on_signal(event, now=START + timedelta(seconds=2))
        engine.live_quote.assert_called_once_with('h3-dual:1', -1, START.timestamp() + 1)
        self.assertEqual(self.broker.orders, [])
        self.assertTrue(engine.on_signal(event, now=START + timedelta(seconds=32)))
        self.assertEqual(engine.curves()['h3'].drawdown, 1100)
        self.assertEqual(self.broker.orders, [])

    def test_live_tradingview_fallback_uses_latest_closed_bar_across_minute_boundary(self):
        engine = self.engine()
        engine.history.attach_quote_ledger(self.store.db, writable=True)
        engine.live_quote = MagicMock(side_effect=SnapshotUnavailable('all live quotes failed'))
        path = self.paths['h3'].with_name('market.csv')
        path.write_text('Record Time,Symbol,Timeframe,TradingView Time,Close\n'
                        '2026-11-26 09:00:58,MXF1!,1,2026-11-26 09:00:00,20000\n'
                        '2026-11-26 09:01:01,MXF1!,1,2026-11-26 09:01:00,20000\n', encoding='utf-8')
        engine.history.market = MarketPrices(path)
        with self.assertRaises(RolloverPause):
            self.emit(engine, 'h3', -1, 59, 20000)
        self.assertEqual(self.broker.orders, [])
        event = json.loads(self.paths['h3'].read_text(encoding='utf-8'))
        with path.open('a', encoding='utf-8') as handle:
            handle.write('2026-11-26 09:01:02,MXF1!,1,2026-11-26 09:00:00,18900\n'
                         '2026-11-26 09:01:02,MXF1!,1,2026-11-26 08:59:00,20000\n')
        self.assertTrue(engine.on_signal(event, now=START + timedelta(seconds=3, minutes=1)))
        engine.live_quote.assert_called_once_with('h3-dual:1', -1, START.timestamp() + 59)
        self.assertEqual(self.broker.orders, [(-1, -1)])
        self.assertEqual(engine.curves()['h3'].drawdown, 1100)
        self.assertEqual(self.store.db.execute(
            'SELECT price,quote_at,source FROM api_key3_signal_quotes').fetchone(),
            ('18900', START.timestamp() + 60, 'tradingview_1m'))

    def test_live_price_can_open_short_and_then_long_from_manual_flat(self):
        engine = self.engine()
        engine.history.attach_quote_ledger(self.store.db, writable=True)
        at = START.timestamp()
        engine.live_quote = MagicMock(side_effect=[
            ('TMFL6', Decimal('18900'), at + 1, at + 1.1, 'sinopac_tick'),
            ('TMFL6', Decimal('19500'), at + 3, at + 3.1, 'yahoo'),
        ])
        self.assertTrue(self.emit(engine, 'h3', -1, 1, 20000))
        self.assertEqual(self.broker.orders, [(-1, -1)])
        self.broker.actual = 0
        self.assertTrue(self.emit(engine, 'h3', 1, 3, 20000))
        self.assertEqual(self.broker.orders, [(-1, -1), (1, 1)])


class AccountIsolationTests(unittest.TestCase):
    def test_peer_fill_is_used_after_stale_tick_and_before_yahoo(self):
        api = MagicMock()
        stream = LiveTrades(api, SimpleNamespace(code='TMFL6'))
        broker = SimpleNamespace(api=api, contract_code='TMFL6', check=MagicMock(),
                                 live_trades=stream, snapshot_quote=MagicMock(
                                     side_effect=SnapshotUnavailable('snapshot timed out')))
        taipei_wall = START.replace(tzinfo=None) + timedelta(hours=8)
        backup = ('TMFL6', Decimal('19000'), START.timestamp(), START.timestamp(), 'yahoo')
        peer_price = (*backup[:4], 'api_key_fill')
        signal = ('h3-dual:1', 1, START.timestamp())
        with patch('api_key3_monitor.time.time', return_value=START.timestamp()) as clock, \
                patch('api_key3_monitor.peer_fill_quote', side_effect=[peer_price, None]) as peer, \
                patch('api_key3_monitor.yahoo_quote', return_value=backup) as yahoo:
            for code, simulated in (('TMFA7', False), ('TMFL6', True), ('TMFL6', False)):
                tick = SimpleNamespace(code=code, simtrade=simulated, close=20000, datetime=taipei_wall)
                stream.on_tick(None, tick)
                if code != 'TMFL6' or simulated:
                    self.assertIsNone(stream.latest)
            self.assertEqual(Key3Broker.signal_quote(broker, *signal),
                             ('TMFL6', 20000, START.timestamp(), START.timestamp(), 'sinopac_tick'))
            broker.snapshot_quote.assert_called_once_with()
            peer.assert_not_called()
            yahoo.assert_not_called()
            clock.return_value += 11
            self.assertEqual(Key3Broker.signal_quote(broker, *signal), peer_price)
            peer.assert_called_once_with(*signal, 'TMFL6', 10)
            yahoo.assert_not_called()
            self.assertEqual(Key3Broker.signal_quote(broker, *signal), backup)
            yahoo.assert_called_once_with('TMFL6', 10)
            self.assertEqual(broker.snapshot_quote.call_count, 3)

    def test_peer_fills_require_matching_fully_confirmed_order_and_fresh_timestamp(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'peer.sqlite'
            db = sqlite3.connect(path)
            try:
                db.executescript('CREATE TABLE shioaji_order_state(id,payload); CREATE TABLE audit(id,at,event,detail);')
                key = 'h3-dual:1'
                at = START.timestamp()
                logged_at = (START + timedelta(seconds=2)).isoformat()
                resolved = dict(intent_id=key, contract_code='TMFL6', status='filled', trade_id='test',
                                previous_position=1, target_position=0, actual_position=0,
                                side='sell', quantity=1, filled_quantity=1)
                order = dict(trigger=key, quantity=1, side='sell', previous=1, target=0)
                with db:
                    db.execute('INSERT INTO shioaji_order_state VALUES (1,?)', (json.dumps({'last_resolved': resolved}),))
                    db.execute('INSERT INTO audit VALUES (1,?,?,?)',
                               (logged_at, 'api_key_net_confirmed', json.dumps(dict(order, broker_fill_price='42001'))))
                    db.execute('INSERT INTO audit VALUES (2,?,?,?)',
                               (logged_at, 'protection_confirmed', json.dumps(dict(payload=order, confirmed_price='42003'))))
                with patch('api_key3_peer_fills.time.time', return_value=at + 3) as clock:
                    for source, price in (('api_key_fill', 42001), ('api_key2_fill', 42003)):
                        self.assertEqual(confirmed_fill(path, source, key, -1, at, 'TMFL6', 10),
                                         ('TMFL6', price, at + 2, at + 3, source))
                        self.assertIsNone(confirmed_fill(path, source, 'h3-dual:2', -1, at, 'TMFL6', 10))
                        self.assertIsNone(confirmed_fill(path, source, key, 1, at, 'TMFL6', 10))
                        self.assertIsNone(confirmed_fill(path, source, key, -1, at, 'TMFA7', 10))
                    with db:
                        db.execute("DELETE FROM audit WHERE event='protection_confirmed'")
                    self.assertEqual(confirmed_fill(path, 'api_key2_fill', key, -1, at, 'TMFL6', 10),
                                     ('TMFL6', 42001, at + 2, at + 3, 'api_key2_fill'))
                    clock.return_value = at + 13
                    self.assertIsNone(confirmed_fill(path, 'api_key_fill', key, -1, at, 'TMFL6', 10))
                    clock.return_value = at + 3
                    resolved['filled_quantity'] = 0
                    with db:
                        db.execute('UPDATE shioaji_order_state SET payload=?', (json.dumps({'last_resolved': resolved}),))
                    self.assertIsNone(confirmed_fill(path, 'api_key_fill', key, -1, at, 'TMFL6', 10))
            finally:
                db.close()

    def test_yahoo_checks_exact_month_quote_timestamp_and_delay(self):
        quote = dict(symbol='WTMZ6', exchange='TFE', exchangeDataDelayedBy=0,
                     price={'raw': '41995'}, regularMarketTime=START.isoformat())
        with patch('api_key3_yahoo.requests.get') as get, \
                patch('api_key3_yahoo.time.time', return_value=START.timestamp() + 1) as clock:
            def page():
                get.return_value.text = '{"QuoteFundamental":{"quote":{"data":' + json.dumps(quote) + '}}}'
            page()
            self.assertEqual(yahoo_quote('TMFL6', 10),
                             ('TMFL6', Decimal('41995'), START.timestamp(), START.timestamp() + 1, 'yahoo'))
            self.assertTrue(get.call_args.args[0].endswith('/WTMZ6'))
            clock.return_value += 10
            with self.assertRaisesRegex(SnapshotUnavailable, '超出有效範圍'):
                yahoo_quote('TMFL6', 10)
            for change in ({'symbol': 'WTM&'}, {'exchangeDataDelayedBy': 15}):
                original = quote.copy()
                quote.update(change)
                page()
                with self.assertRaisesRegex(SnapshotUnavailable, '商品不符或報價有延遲'):
                    yahoo_quote('TMFL6', 10)
                quote = original

    def test_snapshot_accepts_taipei_wall_time_and_rejects_stale_price(self):
        captured = START.timestamp()
        api = MagicMock()
        broker = SimpleNamespace(api=api, contract_code='TMFL6', check=MagicMock())
        snapshot = SimpleNamespace(code='TMFL6', close=20000, ts=0)
        api.snapshots.return_value = [snapshot]
        with patch('api_key3_monitor.time.time', return_value=captured), patch.object(shared, '_contract'):
            for shift in (0, 8 * 3600):
                snapshot.ts = int(captured - 1 + shift) * 1_000_000_000
                self.assertEqual(Key3Broker.snapshot_quote(broker), ('TMFL6', 20000, captured - 1, captured))
            snapshot.ts = int(captured - 11 + 8 * 3600) * 1_000_000_000
            with self.assertRaises(SnapshotUnavailable):
                Key3Broker.snapshot_quote(broker)

    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.db.close)
        self.api = MagicMock()
        self.api.futopt_account = {'broker_id': 'broker', 'account_id': 'third'}
        self.sj = MagicMock()
        self.sj.Shioaji.return_value = self.api
        self.settings = ('fake-api-key3', 'fake-secret3', 'fake-person3', Path('fake.pfx'))

    def test_missing_or_duplicate_account_id_does_not_login(self):
        for settings in ({}, {'API_KEY3_ACCOUNT_ID': 'second', 'H3_PROTECTION_ACCOUNT_ID': 'second'}):
            with self.subTest(settings=settings), patch.dict(os.environ, settings, clear=True), \
                    patch.dict(sys.modules, {'shioaji': self.sj}), self.assertRaises(TradingError):
                connect(self.store, self.settings)
        self.sj.Shioaji.assert_not_called()

    def test_broker_default_must_match_before_enabling_orders(self):
        with patch.dict(os.environ, {'API_KEY3_ACCOUNT_ID': 'other'}, clear=True), \
                patch.dict(sys.modules, {'shioaji': self.sj}), self.assertRaises(TradingError):
            connect(self.store, self.settings)
        self.api.activate_ca.assert_not_called()
        self.api.place_order.assert_not_called()
        self.api.cancel_order.assert_not_called()
        self.api.logout.assert_called_once()

    def test_changed_account_stops_key3_before_order_and_cancel(self):
        with patch.dict(os.environ, {'API_KEY3_ACCOUNT_ID': 'third'}, clear=True), \
                patch.dict(sys.modules, {'shioaji': self.sj}):
            connect(self.store, self.settings)
        watchdog = MagicMock()
        watchdog.status.return_value = False, None
        broker = Key3Broker(self.api, self.sj, self.store, watchdog, records='unused')
        broker.check()
        self.api.futopt_account = {'broker_id': 'broker', 'account_id': 'other'}
        with self.assertRaises(TradingError):
            broker.cancel_working_orders('test', lambda: None)
        self.api.cancel_order.assert_not_called()
        self.api.place_order.assert_not_called()


if __name__ == '__main__':
    unittest.main()
