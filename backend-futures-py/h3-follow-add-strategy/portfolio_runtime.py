"""H3 signal sizing and H2 fixed targets share one confirmed TMF net position."""
from dataclasses import asdict, replace
from datetime import datetime, timezone
from functools import partial
import json

from h_core import TradingError
from h_signal import H2_REDUCTION_MAX_MESSAGE_AGE, parse_h2_dual_signal, parse_h2_signal
from h3_signal_retry import signal_retry_used, signal_step
from mdd_runtime import MddEngine
from mdd_sizing import save_sizing
from net_positions import (Positions, commit_api_key3_signal, net_transition, positions_initialized,
                           read_positions, save_positions)
from runtime import LedgerError, RolloverPause, signal
from order_units import api_key_units

class PortfolioEngine(MddEngine):
    strategy_label = 'H3 回撤加口＋H2 固定口數'
    uses_strategy_positions = True
    account_label = 'API_KEY'
    reconcile_signal_inventory = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        with self.store.db:
            self.store.db.execute('BEGIN IMMEDIATE')
            if not positions_initialized(self.store):
                self.store.db.execute('CREATE TABLE api_key_strategy_positions '
                                      '(id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)')
                if self.store.pending() or self.broker.guard.get('pending'):
                    raise LedgerError('舊 H3 委託尚未核對，不建立 H2 帳本')
                save_positions(self.store, Positions(h3=self.state().expected))
                # This ledger describes old broker-confirmed H3-only fills.
                # H3 sizing uses signal history, never this broker-fill ledger.
                save_sizing(self.store, replace(self.sizing(), tracking=False, carry='0'))
        self.strategy_positions()

    def strategy_positions(self):
        return read_positions(self.store)

    def validate_position(self, *, require_match=True):
        positions = self.strategy_positions()
        if positions.net != self.state().expected:
            raise LedgerError('H3／H2 合計與券商帳本不符，不送單')
        return super().validate_position(require_match=require_match)

    def on_external_inventory(self, actual):
        if actual != self.strategy_positions().net:
            raise LedgerError('次月實際庫存與 H3／H2 合計不符，不自動接管')

    units = staticmethod(api_key_units)

    def on_signal(self, event, *, now=None):
        source = 'h2' if isinstance(event, dict) and event.get('route') == 'h2' else 'h3'
        units = self.units()
        if getattr(units, source) == 0:
            return False
        parser = parse_h2_signal if source == 'h2' else signal
        standard_parser = parser
        max_message_age = 30
        if source == 'h2':
            if event.get('source') == 'h2_dual_source':
                parser = parse_h2_dual_signal
            standard_parser = parser
            delayed_parser = partial(parser, max_message_age=H2_REDUCTION_MAX_MESSAGE_AGE)
            candidate = delayed_parser(event, now=now)
            if candidate is None:
                return False
            _, direction, _ = candidate
            positions = self.strategy_positions()
            target = (positions.h3 if units.h3 else 0) + direction * units.h2
            if abs(target) < abs(positions.net) and target * positions.net >= 0:
                parser = delayed_parser
                max_message_age = H2_REDUCTION_MAX_MESSAGE_AGE
        parsed = parser(event, now=now)
        if parsed is None:
            return False
        key, direction, _ = parsed

        def fresh():
            if parser(event) is None:
                raise RolloverPause(f'{source.upper()} 訊號已超過有效期（訊息上限 {max_message_age} 秒），不追單')

        if not self.consume_signal(parsed):
            return False
        try:
            fresh()
            self.broker.check_rollover()
            signal_step(self.broker, 'cancel_working_orders', lambda: self.prepare_signal(key, fresh))
            def read_inventory():
                return self.validate_position(require_match=not self.reconcile_signal_inventory)

            actual = signal_step(self.broker, 'net_inventory', read_inventory)
            before = self.strategy_positions()
            note = ''
            if source == 'h3' and direction:
                plan = self.signal_entry_plan(event, direction)
                if plan is None:
                    return True
                quantity, note = plan
            else:
                quantity = units.h2 if source == 'h2' else 0
            after = replace(before, **{source: direction * quantity})
            # Retire a disabled leg only on a fresh enabled signal, never at startup.
            other = 'h3' if source == 'h2' else 'h2'
            disabled = other if not getattr(units, other) else None
            if disabled:
                after = replace(after, **{disabled: 0})
            if source == 'h3' and direction and not self.reconcile_signal_inventory:
                actual = signal_step(self.broker, 'net_inventory_after_history', read_inventory)
            if (max_message_age == H2_REDUCTION_MAX_MESSAGE_AGE
                    and not (abs(after.net) < abs(actual) and after.net * actual >= 0)):
                parser = standard_parser
                max_message_age = 30
                if parser(event, now=now) is None:
                    return False
            fresh()
            self.adjust_net(source, before, after, key, fresh, note, actual_before=actual,
                            disabled_leg=disabled)
        except RolloverPause:
            if (not signal_retry_used(self.broker)
                    and not self.store.pending() and not self.broker.guard.get('pending')):
                with self.store.db:
                    self.store.db.execute("DELETE FROM signals WHERE id=? AND status='consumed'", (key,))
            raise
        return True

    def adjust_net(self, source, before, after, key, fresh, note='', *, actual_before=None,
                   api_key3_signal=None, disabled_leg=None):
        target = after.net
        previous = before.net if actual_before is None else actual_before
        payload = dict(trigger=key, phase='net', strategy=source, previous=previous, target=target,
                       positions_before=asdict(before), positions_after=asdict(after))
        if self.reconcile_signal_inventory and previous != before.net:
            payload['strategy_previous'] = before.net
        if disabled_leg:
            payload['disabled_leg'] = disabled_leg
        if api_key3_signal is not None:
            payload['api_key3_signal'] = api_key3_signal

        if target != previous:
            payload.update(side='buy' if target > previous else 'sell', quantity=abs(target - previous))
            net_transition(self.store, payload)
            self.store.begin(payload)
            self.store.audit('api_key_net_prepared', payload)
            self.broker.preflight = fresh
            try:
                actual = self.broker.send_and_confirm(target - previous, 'net', target)
            except RolloverPause:
                if not self.broker.guard.get('pending'):
                    self.store.resolve_rejected(payload, dict(unsent=True, reason='rollover_or_expired'))
                raise
            finally:
                self.broker.preflight = None
            if actual != target:
                raise TradingError('合計委託成交後庫存不符，保留 guard')

        with self.store.db:
            if (self.strategy_positions() != before or self.state().expected != before.net
                    or self.store.pending() != (payload if target != previous else None)
                    or self.broker.guard.get('pending')):
                raise LedgerError('合計委託或帳本變動，保留保護')
            commit_api_key3_signal(self.store, payload)
            save_positions(self.store, after)
            if target != before.net or target != previous:
                self.save(self.state_type(expected=target, round_key=key))
            if target != previous:
                self.store.db.execute('DELETE FROM guard WHERE id=1')
            audit = dict(payload, broker_fill_price=self.broker.confirmed_price if target != previous else None)
            if api_key3_signal is not None:
                audit['contract'] = self.symbol
                entry = getattr(self.broker, 'confirmed_entry', None)
                if target != previous and isinstance(entry, dict) and entry.get('trigger') == key:
                    audit.update(trade_id=entry['trade_id'], last_fill_at=entry['last_fill_time'])
            self.store.db.execute('INSERT INTO audit(at,event,detail) VALUES (?,?,?)',
                (datetime.now(timezone.utc).isoformat(), 'api_key_net_confirmed', json.dumps(audit)))
        self.notify_net(payload, note)

    def notify_net(self, payload, note):
        source = payload['strategy']
        previous, target = payload['previous'], payload['target']
        positions = payload['positions_after']
        action = '淨部位不變，未送單' if target == previous else '差額成交及庫存已確認'
        self.notify(f'【{self.account_label}｜{source.upper()}】H3 {positions["h3"]:+d}口｜H2 {positions["h2"]:+d}口｜'
                    f'淨部位 {previous:+d} → {target:+d}口｜{action}' + (f'｜{note}' if note else ''))


class FixedPortfolioEngine(PortfolioEngine):
    strategy_label = 'H3／H2 各固定口數'
    reconcile_signal_inventory = True

    def entry_plan(self):
        return self.broker.unit, ''

    def signal_entry_plan(self, event, direction):
        return self.entry_plan()
