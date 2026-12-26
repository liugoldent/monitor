"""API_KEY3 conditional H2/H3 targets on one verified Shioaji net position."""
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal
import json

from api_key3_history import Curve, PreviousBarPending
from api_key3_reports import position
from api_key3_replay import active_h2, active_h3, h2_signal, reported_time
from h3_signal_retry import signal_step
from net_positions import commit_api_key3_signal, save_positions
from portfolio_runtime import PortfolioEngine
from runtime import Engine, LedgerError, RolloverPause, signal


class ConditionalPortfolio(PortfolioEngine):
    account_label = 'API_KEY3'
    strategy_label = 'H2／H3 回前高條件跟單'
    reconcile_signal_inventory = True
    l500_notice = None
    reports = None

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
        if not positions.valid_key3_size():
            raise LedgerError('API_KEY3 帳本口數與 H2／H3／L500 設定不符，請核對原設定與持倉')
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
        trades = self.reports.refresh(payload['trigger']) if self.reports else []
        old, new = before.get(source, 0), after.get(source, 0)
        action = '維持' if old == new else '平倉' if not new else (
            ('反手' if old else '') + ('做多' if new > 0 else '做空'))
        lines = [f'【API_KEY3｜{source.upper()} {action}】', '', '**各策略持倉**']
        for name in ('h2', 'h3', 'l500'):
            start, end = before.get(name, 0), after.get(name, 0)
            icon = '🟢' if end > 0 else '🔴' if end < 0 else '⚪'
            change = f'{position(start)} → ' if start != end else ''
            lines.append(f'{icon} {name.upper()}：{change}{position(end)}')
        target = payload['target']
        delta = target - payload['previous']
        lines.extend(('', '**本次委託**', f"券商庫存：{position(payload['previous'])} → {position(target)}"))
        if delta:
            lines.append(f'實際下單：{"買進" if delta > 0 else "賣出"} {abs(delta)} 口')
            fill = self.broker.confirmed_price
            lines.append(f'成交均價：{Decimal(str(fill)).normalize():,f}' if fill else '成交均價：明細暫缺')
            lines.append('成交狀態：✅ 已確認')
        else:
            lines.append('庫存已符合目標，本次未下單')
        for row in trades:
            if row['action'] != 'exit':
                continue
            pnl = row['gross_pnl_twd']
            estimate = 'signal_quote' in (row['entry_source'], row['price_source'])
            label = '估算毛損益' if estimate else '平倉毛損益'
            amount = f'{pnl.normalize():+,f} 元' if pnl is not None else '資料不足，待核對'
            lines.append(f"{row['strategy']} {label}：{amount}")
        if self.reports and self.reports.retry_at:
            lines.append('⚠️ 策略報表更新失敗，稍後自動重試')
        lines.extend(('', '**跟單狀態**'))
        notice = note if source == 'l500' else (self.l500_notice() if self.l500_notice else None)
        if notice:
            reasons['l500'] = f'目前連輸 {notice.losses} 筆'
            if notice.warning:
                reasons['l500'] += f'，{notice.warning}'
            elif notice.following:
                reasons['l500'] += '，尚未回到前高'
            elif not before.get('l500'):
                reasons['l500'] += '，跟單條件未啟動'
        for leg, curve in (('h2', h2), ('h3', h3), ('l500', notice)):
            reason = reasons.get(leg)
            previous, target = before.get(leg, 0), after.get(leg, 0)
            if target:
                direction = '多' if target > 0 else '空'
                if previous == target:
                    action = '維持'
                elif previous:
                    action = f'收到翻{direction}訊號後轉為'
                else:
                    action = '跟單'
                details = (f'{reason}，' if reason else '') + f'{action}{direction} {abs(target)} 口'
            elif leg == 'l500':
                if not notice:
                    details = '資料暫缺' if self.l500_notice else '跟單已停用'
                elif previous and not notice.warning:
                    details = f'{reason}，已回到前高，跟單條件解除'
                elif notice.following and not notice.warning:
                    details = f'{reason}，等待下一次進場訊號'
                else:
                    details = reason
                details += '，目標 0 口'
            elif leg == source and plan['direction'] == 0:
                details = '收到平倉訊號，目標 0 口'
            elif previous:
                details = '已回到前高，跟單條件解除，目標歸零'
            elif reason:
                details = f'{reason}，等待下一次進場訊號，目標 0 口'
            else:
                details = '跟單條件未啟動，目標 0 口'
            if leg == 'l500':
                distance = f'距前高 {notice.drawdown:,} 點' if notice else '回撤資料暫無'
            else:
                distance = f'距前高 {curve.drawdown.normalize():,f} 點'
            lines.append(f'- **{leg.upper()}**：{details}。{distance}')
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
        before = replace(before, l500=stored.l500)
        after = replace(after, l500=stored.l500)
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
                retained = replace(stored, h2=stored.h2 if after.h2 == stored.h2 else 0,
                                     h3=stored.h3 if after.h3 == stored.h3 else 0)
                if retained != stored:
                    save_positions(self.store, retained)
                    self.save(self.state_type(expected=retained.net, round_key=key))
            return True

        def preflight():
            if parser(event, now=now) is None:
                raise RolloverPause('交易訊號已過 30 秒，重新以歷史訊號處理')

        return self.execute_target(source, stored, before, after, key, plan, preflight)

    def follow_l500(self, key, target, at, preflight, note):
        stored = self.strategy_positions()
        if stored.l500 == target or self.store.db.execute(
                'SELECT 1 FROM signals WHERE id=?', (key,)).fetchone():
            return False
        curves = {name: asdict(c) for name, c in self.curves().items()}
        plan = dict(before=curves, after=curves, direction=target, at=at)
        return self.execute_target('l500', stored, stored, replace(stored, l500=target),
                                   key, plan, preflight, note)

    def execute_target(self, source, stored, before, after, key, plan, preflight, note=''):
        preflight()
        self.broker.check_rollover()
        actual = signal_step(self.broker, 'initial_inventory', self.broker.startup_position)
        if type(actual) is not int:
            raise LedgerError('API_KEY3 實際庫存無效')
        if source == 'l500' and actual != stored.net:
            self.notify('【API_KEY3】L500 未下單，券商庫存與帳本不符，請核對')
            return False
        if actual != after.net:
            # L500 must never cancel another strategy's working orders.
            if source != 'l500':
                signal_step(self.broker, 'cancel_working_orders',
                            lambda: self.broker.cancel_working_orders(key, preflight))
            actual = signal_step(self.broker, 'net_inventory',
                                 lambda: Engine.validate_position(self, require_match=False))
        preflight()
        if source == 'l500' and (actual != stored.net or self.state().expected != stored.net):
            self.notify('【API_KEY3】L500 未下單，核對期間庫存或帳本不符')
            return False
        self.project_history(stored, before, key)
        try:
            self.adjust_net(source, before, after, key, preflight, note,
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
