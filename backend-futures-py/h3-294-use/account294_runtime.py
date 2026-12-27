"""Each distinct H3 direction signal closes the old position, then opens H3_294_UNIT."""
from dataclasses import dataclass, replace

import account294_bootstrap
from runtime import Engine, LedgerError, RolloverPause, signal
from h3_signal_retry import signal_retry_used, signal_step
from strategy import State


@dataclass(frozen=True)
class Account294State(State):
    def validate(self):
        if type(self.expected) is not int or self.added is not False:
            raise ValueError('294 帳本口數或加碼旗標無效')
        # Reuse price and source validation without the base policy's two-lot cap.
        direction = (1 if self.expected > 0 else -1) if self.expected else 0
        State.validate(replace(self, expected=direction))
        return self


class Account294Engine(Engine):
    state_type = Account294State

    def on_signal(self, event, *, now=None):
        parsed = signal(event, now)
        if parsed is None:
            return False
        if not self.consume_signal(parsed):
            return False
        key, direction, received = parsed

        def fresh():
            if signal(event) is None:
                raise RolloverPause('H3 訊號已超過30秒，本筆尚未送出')

        try:
            fresh()
            signal_step(self.broker, 'cancel_working_orders',
                        lambda: self.broker.cancel_working_orders(key, fresh))
            fresh()
            signal_step(self.broker, 'signal_inventory', lambda: self.adopt_signal_inventory(key))
            if self.state().expected:
                self.order(0, 'flatten', key, Account294State(round_key=key), fresh)
            if direction:
                self.order(direction * self.broker.unit, 'entry', key,
                           Account294State(round_key=key), fresh)
        except RolloverPause:
            if (not signal_retry_used(self.broker)
                    and not self.store.pending() and not self.broker.guard.get('pending')):
                with self.store.db:
                    self.store.db.execute('DELETE FROM signals WHERE id=?', (key,))
            raise
        return True
