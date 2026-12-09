"""API_KEY3 conditional H2/H3 targets on one verified Shioaji net position."""
from dataclasses import asdict
from datetime import datetime, timezone
import json

from api_key3_history import Curve, PreviousBarPending
from api_key3_replay import active_h2, active_h3, h2_signal, reported_time
from h3_signal_retry import signal_step
from net_positions import Positions, commit_api_key3_signal, save_positions
from portfolio_runtime import PortfolioEngine
from runtime import Engine, LedgerError, RolloverPause, signal


class ConditionalPortfolio(PortfolioEngine):
    account_label = 'API_KEY3'
    strategy_label = 'H2／H3 回前高條件跟單'
    reconcile_signal_inventory = True

    def __init__(self, *args, history, started_at, live_quote=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.history, self.started_at = history, started_at
        self.live_quote = live_quote
        with self.store.db:
            self.store.db.execute('CREATE TABLE IF NOT EXISTS api_key3_curves '
                                  '(id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)')
            if not self.store.db.execute('SELECT 1 FROM api_key3_curves WHERE id=1').fetchone():
                if self.strategy_positions().net or self.store.pending():
                    raise LedgerError('API_KEY3 缺少可回溯的單口歷史帳本')
                self.store.db.execute('INSERT INTO api_key3_curves VALUES (1,?)',
                                      (json.dumps({s: asdict(c) for s, c in history.seed[0].items()}),))
        self.curves()
        self.strategy_positions()

    def strategy_positions(self):
        positions = super().strategy_positions()
        if any(abs(q) > 1 for q in (positions.h2, positions.h3)):
            raise LedgerError('API_KEY3 策略口數超過單邊各 1 口')
        return positions

    def notify_net(self, payload, note):
        plan = payload['api_key3_signal']
        h2, h3 = (Curve(**plan['after'][leg]) for leg in ('h2', 'h3'))
        reasons = {}
        if h2.longest_streak >= 4:
            reasons['h2'] = f'先前連輸 {h2.longest_streak} 筆，尚未回到前高'
        elif active_h2(h2, h3):
            reasons['h2'] = 'H3 回撤曾達 750 點，尚未回到前高'
        if h3.large_loss:
            reasons['h3'] = '先前單筆虧損達 1,000 點，尚未回到前高'
        elif active_h3(h3):
            reasons['h3'] = f'先前連輸 {h3.longest_streak} 筆，尚未回到前高'

        source = payload['strategy']
        before, after = payload['positions_before'], payload['positions_after']
        lines = [f'【API_KEY3｜{source.upper()} 訊號】', '']
        for leg, curve in (('h2', h2), ('h3', h3)):
            reason = reasons.get(leg)
            previous, target = before[leg], after[leg]
            if target:
                direction = '多' if target > 0 else '空'
                if previous == target:
                    action = '維持'
                elif previous:
                    action = f'收到翻{direction}訊號後轉為'
                else:
                    action = '跟單'
                details = f'{reason}，{action}{direction} {abs(target)} 口'
            elif leg == source and plan['direction'] == 0:
                details = '收到平倉訊號，目標 0 口'
            elif previous:
                details = '已回到前高，跟單條件解除，目標歸零'
            elif reason:
                details = f'{reason}，等待下一次進場訊號，目標 0 口'
            else:
                details = '跟單條件未啟動，目標 0 口'
            drawdown = f'{curve.drawdown.normalize():,f}'
            lines.append(f'- **{leg.upper()}**：{details}。距前高 {drawdown} 點')

        target = payload['target']
        delta = target - payload['previous']
        net = f'淨{"多" if target > 0 else "空"} {abs(target)} 口' if target else '淨部位 0 口'
        order = f'本次{"買進" if delta > 0 else "賣出"} {abs(delta)} 口' if delta else '本次未下單'
        lines.extend(('', f'**總計**：{net}，{order}。'))
        self.notify('\n'.join(lines))

    def curves(self):
        try:
            row = self.store.db.execute('SELECT payload FROM api_key3_curves WHERE id=1').fetchone()
            data = json.loads(row[0])
            curves = {name: Curve(**data[name]) for name in ('h2', 'h3')}
            if any(c.drawdown < 0 or c.direction not in (-1, 0, 1)
                   or bool(c.entry is not None) != bool(c.direction) or not c.closed for c in curves.values()):
                raise ValueError()
            return curves
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise LedgerError('API_KEY3 虛擬單口帳本無效') from exc

    def refresh_virtual_history(self, curves):
        """Persist the startup replay without changing confirmed orders or holdings."""
        with self.store.db:
            self.store.db.execute('BEGIN IMMEDIATE')
            if self.store.pending() or self.broker.guard.get('pending') or self.curves() == curves:
                return
            payload = json.dumps({leg: asdict(curve) for leg, curve in curves.items()})
            self.store.db.execute('UPDATE api_key3_curves SET payload=? WHERE id=1', (payload,))

    def project_history(self, stored, before, key):
        # Keep a consistent pre-order snapshot for the existing recovery protocol.
        with self.store.db:
            self.store.db.execute('BEGIN IMMEDIATE')
            if (self.store.pending() or self.broker.guard.get('pending')
                    or self.strategy_positions() != stored):
                raise LedgerError('API_KEY3 同步歷史目標時委託或帳本已變動')
            if stored != before or self.state().expected != before.net:
                save_positions(self.store, before)
                self.save(self.state_type(expected=before.net, round_key=key))
                detail = json.dumps(dict(trigger=key, previous=asdict(stored), target=asdict(before)))
                self.store.db.execute('INSERT INTO audit(at,event,detail) VALUES (?,?,?)',
                                      (datetime.now(timezone.utc).isoformat(),
                                       'api_key3_history_target_projected', detail))

    def on_signal(self, event, *, now=None):
        if not isinstance(event, dict):
            return False
        clock = now or datetime.now(timezone.utc)
        source = 'h2' if event.get('route') == 'h2' else 'h3'
        parser = h2_signal if source == 'h2' else signal
        try:
            reported = reported_time(event)
        except (KeyError, TypeError, ValueError):
            return False
        if reported > clock.timestamp():
            return False
        parsed = parser(event, now=datetime.fromtimestamp(reported, timezone.utc))
        if parsed is None:
            return False
        key, direction, at = parsed
        prior = self.curves()
        if self.store.db.execute('SELECT 1 FROM signals WHERE id=?', (key,)).fetchone():
            return False

        fresh_signal = at >= self.started_at and parser(event, now=clock) is not None
        stored = self.strategy_positions()

        def quote_within_signal_window():
            quote = self.live_quote(key, direction, at)
            if parser(event, now=datetime.fromtimestamp(quote[3], timezone.utc)) is None:
                raise RolloverPause('行情回傳時訊號已過期，重新以歷史訊號處理')
            return quote

        def latest_bar_quote():
            captured = now or datetime.now(timezone.utc)
            if parser(event, now=captured) is None:
                raise RolloverPause('行情回傳時訊號已過期，重新以歷史訊號處理')
            quoted, price = self.history.market.latest_closed(captured.timestamp())
            return self.symbol, price, quoted, captured.timestamp(), 'tradingview_1m'

        live_quote = quote_within_signal_window if fresh_signal and self.live_quote is not None else None
        try:
            replayed = self.history.replay(through=event, live_quote=live_quote, bar_quote=latest_bar_quote)
        except PreviousBarPending as exc:
            if fresh_signal:
                raise RolloverPause(str(exc)) from exc
            raise
        if replayed is None:
            return False
        curves, before, after = replayed
        plan = {
            'before': {name: asdict(curve) for name, curve in prior.items()},
            'after': {name: asdict(curve) for name, curve in curves.items()},
            'direction': direction, 'at': at,
        }

        if not fresh_signal:
            # Catch-up can retire an obsolete target without touching broker holdings.
            # The next live signal reconciles the resulting net target.
            with self.store.db:
                if (self.store.pending() or self.broker.guard.get('pending')
                        or self.strategy_positions() != stored or self.state().expected != stored.net):
                    raise LedgerError('API_KEY3 回溯期間策略帳本或委託已變動')
                commit_api_key3_signal(self.store, {'trigger': key, 'api_key3_signal': plan})
                retained = Positions(h2=stored.h2 if after.h2 == stored.h2 else 0,
                                     h3=stored.h3 if after.h3 == stored.h3 else 0)
                if retained != stored:
                    save_positions(self.store, retained)
                    self.save(self.state_type(expected=retained.net, round_key=key))
            return True

        def preflight():
            if parser(event, now=now) is None:
                raise RolloverPause('交易訊號已過 30 秒，重新以歷史訊號處理')

        preflight()
        self.broker.check_rollover()
        actual = signal_step(self.broker, 'initial_inventory', self.broker.startup_position)
        if type(actual) is not int:
            raise LedgerError('API_KEY3 實際庫存無效')
        if actual != after.net:
            signal_step(self.broker, 'cancel_working_orders',
                        lambda: self.broker.cancel_working_orders(key, preflight))
            actual = signal_step(self.broker, 'net_inventory',
                                 lambda: Engine.validate_position(self, require_match=False))
        preflight()
        self.project_history(stored, before, key)
        try:
            self.adjust_net(source, before, after, key, preflight,
                            actual_before=actual, api_key3_signal=plan)
        except RolloverPause:
            raise
        except Exception:
            # The shared retry path may have already proved zero fills or that
            # nothing was submitted. Retain the virtual observation once.
            if (after.net != actual and not self.store.pending() and not self.broker.guard.get('pending')
                    and self.strategy_positions() == before):
                with self.store.db:
                    commit_api_key3_signal(self.store, {'trigger': key, 'api_key3_signal': plan})
            raise
        return True
