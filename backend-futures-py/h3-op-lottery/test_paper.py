"""Offline only. No account, network, signal writes or real Discord."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch, Mock

import paper as p
from strategy import signal, select, candidates

T = datetime(2026,12,18,9,0,0,tzinfo=p.TZ)
DAY = T.date()
TS = T.timestamp()


class PaperTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for dep, value in [('STATE',self.dir),('SIGNALS',self.dir)]:
            m=patch.object(p,dep,value)
            m.start()
            self.addCleanup(m.stop)
        self.path=self.dir/'h3_signal_events.jsonl'

    def journal(self, actions):
        with self.path.open('w') as f:
            for clock,side in actions:
                dt=f'{DAY}T{clock}+08:00'
                print(json.dumps(dict(source='h3_dual_source',route='h',received_at=dt,
                                      observed_at=dt,direction=side)),file=f)

    def test_reverse_twice_stays_cancelled(self):
        seq=[('08:44:00',1),('08:46:35',-1),('08:47:00',-1)]
        self.journal(seq)
        self.assertEqual(signal(self.path,T)[0],-1)
        self.journal(seq+[('08:58:00',1),('08:59:00',-1)])
        self.assertEqual(signal(self.path,T),(0,T.replace(hour=8,minute=59,second=0).timestamp()))

    def test_not_a_flip(self):
        self.journal([('08:44:30',1),('08:47:02',1),('08:48:00',-1)])
        self.assertIsNone(signal(self.path,T)[0])

    def test_expiry(self):
        def c(code,right,date):
            return NS(code=code,option_right=right,delivery_date=date)
        opts=dict(TXX=[c('P','OptionRight.Put','2026/12/18'),c('C','Call',str(DAY))],
                TXO=[c('N','Put','2026/12/23')])
        for offset in (0, 1, 2):
            expiry, pool = candidates(opts,DAY-timedelta(days=offset),-1)
            self.assertEqual((expiry,list(pool)), (DAY,['P']))
        self.assertEqual(list(candidates(opts,DAY+timedelta(days=1),-1)[1]),['N'])
        opts['TXX'] = [c('C','Call',str(DAY))]
        self.assertEqual(candidates(opts,DAY,-1), (DAY, {}))

    def test_missing_weeklies_do_not_hide_nearest(self):
        class Options(dict):
            def __getattr__(self, name):
                raise ValueError(f'unlisted group {name}')

        day = DAY.replace(day=28)
        opts = Options(TXO=[NS(code='M', delivery_date='2027/01/20', option_right='Call')],
                       TX1=[], TX5=[NS(code='W', delivery_date='2026/12/30', option_right='Call')])
        expiry, pool = candidates(opts, day, 1)
        self.assertEqual((expiry, list(pool)), (day.replace(day=30), ['W']))
        self.assertEqual(candidates(Options(), day, 1), (None, {}))

    def test_real_lookup_error_is_logged_and_stops_day(self):
        class Options:
            def get(self, group):
                if group == 'TX2':
                    raise ValueError('backend failure private-test-key')

        with patch.object(p,'read_signal',return_value=1), patch.object(p,'Feed') as feed, \
                patch.dict('os.environ', SECRET_KEY3='private-test-key'), patch('builtins.print'):
            feed.return_value.connect.side_effect = lambda day, side: candidates(Options(), day, side)
            p.step(T-timedelta(seconds=5))
            p.step(T-timedelta(seconds=4))
            feed.return_value.connect.assert_called_once()
        entry = json.loads((self.dir/'errors.jsonl').read_text('utf8'))
        for part in ('Traceback', 'Options group=TX2', 'ValueError: backend failure', 'listed_contracts'):
            self.assertIn(part, entry['traceback'])
        self.assertNotIn('private-test-key', entry['traceback'])
        state = json.loads((self.dir/f'{DAY}.json').read_text('utf8'))
        self.assertEqual((state['status'], state['error']), ('interrupted', 'ValueError'))

    def test_nearest_eligible_otm(self):
        for side in (1, -1):
            strikes = {i:40000 + side*i*100 for i in range(-1,5)}
            quotes = {i:(TS,19,20,1) for i in strikes}
            quotes[1] = (TS,19,21,1)
            quotes[2] = (TS,17,20,1)
            quotes[3] = (TS,16,18,1)
            self.assertEqual(select(strikes,quotes,side,40000,TS),3)

    def test_choose_bidask(self):
        quotes={'stale':(TS-4,18,20,3),'over':(TS,19,21,5),'none':(TS,18,20,0),
                'ok':(TS,18,19.5,2),'itm':(TS,18,20,4),'cheap':(TS,6,8,8)}
        strikes=dict.fromkeys(quotes,39000)
        strikes['itm']=40100
        self.assertEqual(select(strikes,quotes,-1,40000,TS),'ok')
        self.assertIsNone(select(strikes,quotes,-1,40000,TS+6))

    def test_entry_spread_inclusive_for_both_sides(self):
        for side in (1, -1):
            strike = {'X':40000 + side*100}
            for bid,ask in [(18,20),(17,19),(18,19)]:
                book = (TS,D(bid),D(ask),1)
                self.assertEqual(select(strike,{'X':book},side,40000,TS),'X')
                pos = p.simulate_buy('X',book,side)
                self.assertEqual(pos['entry_spread'],str(ask-bid))
                closed = p.simulate_sell(pos, D('1'), code='X', side=side)
                self.assertEqual((closed['status'], closed['long_qty']), ('closed', 0))
                with self.assertRaises(p.PositionError):
                    p.simulate_sell(pos, D('1'), code='X', side=side)

    def test_sell_requires_one_matching_long_call_or_put(self):
        for side in (1, -1):
            pos = p.simulate_buy('X', (TS, D(18), D(19), 1), side)
            for bad in [None, {}, dict(pos, code='Y'), dict(pos, side=-side),
                        dict(pos, status='closed'), dict(pos, status='interrupted'),
                        dict(pos, sell='1'), dict(pos, qty=0), dict(pos, qty=2),
                        *(dict(pos, long_qty=n) for n in (0, -1, 2, True, '1', None))]:
                with self.subTest(side=side, position=bad), self.assertRaises(p.PositionError):
                    p.simulate_sell(bad, D(10), code='X', side=side)
            self.assertEqual(pos['long_qty'], 1)

    def test_ledger_rechecked_after_exit_trigger(self):
        path = self.dir/f'{DAY}.json'
        for fault in ('missing', 'corrupt', 'closed', 'wrong_contract', 'wrong_entry', 'zero'):
            with self.subTest(fault=fault):
                pos = p.simulate_buy('P', (TS, D(18), D(19), 1), -1)
                pos.update(entered=T.isoformat(), strike='39000')
                p.record(DAY, pos)
                p.verify_position(DAY, pos, 'P', -1)
                if fault == 'missing':
                    path.unlink()
                elif fault == 'corrupt':
                    path.write_text('{', encoding='utf8')
                else:
                    changes = {'closed': dict(status='closed'), 'wrong_contract': dict(code='C'),
                               'wrong_entry': dict(entered='other'), 'zero': dict(long_qty=0)}
                    p.record(DAY, dict(pos, **changes[fault]))
                with self.assertRaises(p.PositionError):
                    p.verify_position(DAY, pos, 'P', -1)

    def test_closed_ledger_cannot_be_reopened_by_exit_trigger(self):
        path = self.dir/f'{DAY}.json'
        def reverse(code):
            p.save(path, {'status':'closed', 'long_qty':0})
            return 1
        feed = Mock()
        feed.connect.return_value = {'P':D(39000)}
        feed.snapshot_local.return_value = ((TS,D(40000)), {'P':(TS,D(18),D(19),1)})
        feed.expiry = DAY
        feed.prune.side_effect = reverse
        with patch.object(p, 'Feed', return_value=feed), patch.object(p, 'now', side_effect=[T]*6+[T.replace(hour=12)]*8), \
             patch.object(p, 'read_signal', return_value=-1), \
             patch.object(p, 'simulate_sell') as sell, patch.object(p, 'notify') as notice:
            p.step(T-timedelta(seconds=5))
            sell.assert_not_called()
            self.assertIn('平倉保護', notice.call_args.args[1])
        self.assertEqual(json.loads(path.read_text()), {'status':'closed', 'long_qty':0})
        feed.close.assert_called_once()

    def test_wide_spread_skips_or_falls_back(self):
        for bid in ('4.5','17.9'):
            wide = (TS,D(bid),D(20),1)
            quotes = {'TX442600L6':wide}
            strikes = {'TX442600L6':42600,'other':42700}
            self.assertIsNone(select(strikes,quotes,1,39261,TS))
            with self.assertRaises(ValueError):
                p.simulate_buy('TX442600L6',wide,1)
            quotes['other'] = (TS,D(17),D(19),1)
            self.assertEqual(select(strikes,quotes,1,39261,TS),'other')

    def test_guard(self):
        f=p.Feed()
        f.api=Mock()
        f.version=1
        for i in range(49):
            f.add(NS(code=str(i)),1)
        f.prune()
        with self.assertRaises(RuntimeError):
            f.add(NS(code='extra'),1)
        self.assertEqual(f.api.subscribe.call_count,49)

    def fake_connect(self, connections, count, side=1):
        sdk=Mock()
        api=sdk.Shioaji.return_value
        api.usage.return_value.connections=connections
        opts=[NS(code=name+str(i),strike_price=40000+sign*(100+i*50),delivery_date=str(DAY),
                 option_right='OptionRight.'+name) for i in range(count)
              for sign,name in [(1,'Call'),(-1,'Put')]]
        # Shioaji 1.7.7 exposes methods under contracts and categories under Contracts.
        api.contracts=NS(options={}.get, futures={}.get)
        api.Contracts=NS(Options=NS(get=dict(TXX=opts).get),
                         Futures=NS(TMF=NS(TMFR1=NS(code='future'))))
        f=p.Feed()
        f.spot=(TS,D(40000))
        with patch.dict('sys.modules',shioaji=sdk), patch.dict('os.environ',
                 API_KEY3='fake',SECRET_KEY3='test'),patch.object(p.time,'time',return_value=TS),\
                 patch.object(p.time,'sleep'):
            try:
                strikes=f.connect(DAY,side)
                self.assertLessEqual(len(strikes),48)
            finally:
                f.close()
                api.login.assert_called_once_with('fake','test',subscribe_trade=False)
                api.usage.assert_called_once()
                api.logout.assert_called_once()
                api.place_order.assert_not_called()
                api.snapshots.assert_not_called()
                if connections>=5 or not count:
                    api.subscribe.assert_not_called()
        return strikes,api

    def test_full_connections(self):
        with self.assertRaisesRegex(RuntimeError,'shared connections full'):
            self.fake_connect(5,70)

    def test_no_expiry(self):
        self.assertEqual(self.fake_connect(2,0)[0],{})

    def test_cap_including_future(self):
        for side,name in [(1,'Call'),(-1,'Put')]:
            strikes,api=self.fake_connect(3,90,side)
            self.assertEqual(len(strikes),48)
            self.assertEqual(set(strikes),{name+str(i) for i in range(48)})
            self.assertEqual(api.subscribe.call_count,49)
            self.assertEqual(api.unsubscribe.call_count,49)
            codes=[c.args[0].code for c in api.subscribe.call_args_list]
            self.assertEqual(codes[0],'future')
            self.assertTrue(all(k.startswith(name) for k in codes[1:]))

    def test_small_pool(self):
        strikes,api=self.fake_connect(3,3,-1)
        self.assertEqual(len(strikes),3)
        self.assertEqual(api.subscribe.call_count,4)

    def test_flat_no_login(self):
        self.assertEqual(p.Feed().connect(DAY,0),{})

    def test_holiday_never_reads_signal_or_logs_in(self):
        sdk = Mock()
        with patch.dict('sys.modules',shioaji=sdk), patch.object(p,'read_signal',return_value=1) as read:
            for y,m,d in [(2026,12,19), (2026,12,25), (2027,9,15), (2028,1,5)]:
                for clock in [(8,48,0),(8,59,59)]:
                    stamp = datetime(y,m,d,*clock,tzinfo=p.TZ)
                    p.step(stamp)
                    self.assertEqual(p.Feed().connect(stamp.date(),1),{})
            read.assert_not_called()
            sdk.Shioaji.assert_not_called()
            self.assertFalse(list(self.dir.iterdir()))

    def test_idle_once_after_entry(self):
        with patch.object(p, 'read_signal', return_value=None), patch.object(p, 'Feed') as feed:
            p.step(T-timedelta(seconds=1))
            self.assertFalse(list(self.dir.iterdir()))
            p.step(T)
            p.step(T+timedelta(minutes=1))
            feed.assert_not_called()
        notice, = self.dir.glob('notify-*.json')
        self.assertIn('開盤策略未觸發', json.loads(notice.read_text('utf8'))['content'])

    def test_non_expiry_notice_window(self):
        monday = T.replace(day=21)
        with patch.object(p, 'read_signal', return_value=None) as read, patch.object(p, 'Feed') as feed:
            p.step(T.replace(day=19))
            p.step(monday.replace(minute=5, second=0))
            self.assertFalse(list(self.dir.iterdir()))
            p.step(monday)
            p.step(monday+timedelta(seconds=1))
            read.assert_called_once()
            feed.assert_not_called()
        notice, = self.dir.glob('notify-*.json')
        self.assertIn('開盤策略未觸發', notice.read_text('utf8'))

    def test_idle_preserves_existing_status(self):
        with patch.object(p, 'notify') as notice, patch.object(p, 'read_signal') as read:
            for status in ('cancelled', 'watch', 'open', 'closed', 'skip'):
                p.record(DAY, dict(status=status))
                p.step(T)
            notice.assert_not_called()
            read.assert_not_called()

    def test_idle_unhealthy_signal(self):
        with patch.object(p, 'read_signal', side_effect=ValueError), patch.object(p, 'notify') as notice:
            p.step(T)
            self.assertIn('無法確認', notice.call_args.args[1])

    def test_expiries_include_shifted_days(self):
        with patch.object(p,'read_signal',return_value=-1), patch.object(p,'Feed') as feed:
            feed.return_value.connect.return_value = {}
            for y,m,d in [(2026,12,23),(2026,12,28),(2027,1,4),(2027,9,16)]:
                stamp = datetime(y,m,d,8,48,tzinfo=p.TZ)
                p.step(stamp)
                p.step(stamp)
                feed.return_value.connect.assert_called_with(stamp.date(),-1)
            self.assertEqual(feed.return_value.connect.call_count,4)

    def test_interruption_blocks_only_that_day_after_restart(self):
        stamp = datetime(2026,12,29,8,48,tzinfo=p.TZ)
        path = self.dir/'2026-12-29.json'
        prior = dict(status='interrupted', previous='reserved', error='AttributeError')
        path.write_text(json.dumps(prior), encoding='utf8')
        with patch.object(p,'read_signal',return_value=1) as read, patch.object(p,'Feed') as feed:
            feed.return_value.connect.return_value = {}
            p.step(stamp)
            read.assert_not_called()
            feed.assert_not_called()
            tomorrow = stamp + timedelta(days=1)
            p.step(tomorrow)
            p.step(tomorrow + timedelta(seconds=1))
            feed.return_value.connect.assert_called_once_with(tomorrow.date(),1)
        self.assertEqual(json.loads(path.read_text('utf8')), prior)

    def test_paper_book(self):
        f=p.Feed()
        f.book(None,NS(code='P',simtrade=False,datetime=T,bid_price=[18],
                       ask_price=[19],bid_volume=[1],ask_volume=[2]))
        self.assertEqual(f.snapshot_local()[1]['P'],(TS,18,19,2))

    def test_no_second_attempt(self):
        with patch.object(p,'read_signal',return_value=1),patch.object(p,'Feed') as feed:
            feed.return_value.connect.side_effect=TimeoutError()
            p.step(T-timedelta(seconds=5))
            p.step(T-timedelta(seconds=4))
            self.assertEqual(feed.return_value.connect.call_count,1)

    def test_cancel_before_login(self):
        with patch.object(p,'read_signal',return_value=0),patch.object(p,'Feed') as feed:
            p.step(T-timedelta(seconds=5))
            feed.assert_not_called()

    def test_v2_fixed_noon_on_all_trading_days(self):
        for n, name in enumerate(('D0','D1','D2+')):
            start = T-timedelta(days=n)
            end = start.replace(hour=12)
            clock = [start]
            feed = Mock(expiry=DAY)
            feed.connect.return_value = {'P':D(39000)}
            feed.snapshot_local.side_effect = [
                ((start.timestamp(),D(40000)),{'P':(start.timestamp(),D(18),D(19),1)}),
                (None,{'P':(end.timestamp(),D(10),D(11),1)})]
            def advance(_):
                clock[0] = end
            with patch.object(p, 'Feed', return_value=feed), patch.object(p,'now',side_effect=lambda:clock[0]), patch.object(
                    p,'read_signal',side_effect=[-1,-1,1]) as read, patch.object(
                    p.time,'time',return_value=end.timestamp()), patch.object(p.time,'sleep',advance):
                p.step(start-timedelta(seconds=5))
                self.assertEqual(read.call_count,2)
            row=json.loads((self.dir/f'{start.date()}.json').read_text('utf8'))
            self.assertEqual((row['bucket'],row['status'],row['pnl']), (name,'closed','-450'))
            self.assertEqual(row['exited'],end.isoformat())
            self.assertEqual(row['entered'],start.isoformat())
            self.assertEqual(row['reason'],'中午定時')
        self.assertEqual(json.loads((self.dir/'performance-v2.json').read_text()), p.refresh_stats())
        for stat in p.refresh_stats().values():
            self.assertEqual(stat['closed'],1)

    def test_unpriced_at_cutoff_no_invented_fill(self):
        feed = Mock(expiry=DAY)
        feed.connect.return_value = {'C':D(40100)}
        feed.snapshot_local.side_effect = [
            ((TS,D(40000)),{'C':(TS,D(18),D(20),1)}),
            (None,{'C':(TS,D(18),D(20),1)})]
        clock = [T]
        def advance(_):
            clock[0] = T.replace(hour=12) if clock[0] == T else T.replace(hour=13,minute=30)
        with patch.object(p, 'now', side_effect=lambda:clock[0]), patch.object(
                p, 'read_signal', return_value=1), patch.object(p.time,'sleep',advance), patch.object(
                p.time,'time',side_effect=lambda:clock[0].timestamp()):
            p.run_day(DAY,1,feed)
        row = json.loads((self.dir/f'{DAY}.json').read_text('utf8'))
        self.assertEqual((row['status'],row['long_qty']), ('unpriced',1))
        self.assertNotIn('pnl',row)
        self.assertEqual(p.refresh_stats()['D0']['unresolved'],1)

    def test_stats_ignore_legacy_and_count_unpriced_separately(self):
        row = dict(version=2, entered='test', bucket='D1', status='closed', long_qty=0)
        rows = [dict(row,pnl=x) for x in ('100','-25','0')]
        rows.extend([dict(row,status='unpriced'),dict(status='closed',pnl='1000')])
        stat = p.summarize(rows)['D1']
        self.assertEqual((stat['closed'],stat['unresolved'],stat['flat']), (3,1,1))
        self.assertEqual((stat['pf'],stat['expectancy'],stat['win_pct']), ('4.00','25.00','33.33'))

    def test_no_live_path(self):
        src=Path(p.__file__).read_text('utf8')
        for term in ['place_order','activate_ca','snapshots(','kbars(','ticks(','update_order','cancel_order']:
            self.assertNotIn(term,src)
        self.assertEqual(src.count('.login('),1)


if __name__=='__main__':
    unittest.main()
