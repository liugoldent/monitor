"""Run a local H3 order-flow example with an in-memory broker."""

from dataclasses import dataclass, replace
from time import time


DEMO_CONTRACT = "DEMO-FUT"
WORKING_STATUSES = {"working", "part_filled", "cancel_pending"}
TERMINAL_STATUSES = {"cancelled", "filled", "ioc_expired"}


class TradingPaused(Exception):
    pass


@dataclass(frozen=True)
class Signal:
    event_id: str
    direction: int  # 1 = long, -1 = short, 0 = flat
    received_at: float


@dataclass(frozen=True)
class Order:
    contract: str
    side: str
    quantity: int
    open_close: str
    price_type: str = "MKT"
    time_in_force: str = "IOC"


@dataclass(frozen=True)
class Trade:
    order_id: str
    order: Order
    status: str
    filled_quantity: int = 0


class FakeBroker:
    def __init__(self, position=0, *, trades=(), partial_fill=False, confirm_cancel=True):
        self.position = position
        self.trades = {trade.order_id: trade for trade in trades}
        self.partial_fill = partial_fill
        self.confirm_cancel = confirm_cancel
        self.orders = []

    def list_trades(self):
        return list(self.trades.values())

    def get_trade(self, order_id):
        return self.trades[order_id]

    def cancel_order(self, order_id):
        trade = self.get_trade(order_id)
        if trade.status not in WORKING_STATUSES:
            raise TradingPaused(f"委託 {order_id} 已結束")
        status = "cancelled" if self.confirm_cancel else "cancel_pending"
        self.trades[order_id] = replace(trade, status=status)

    def get_position(self):
        return self.position

    def place_order(self, order):
        self.orders.append(order)
        order_id = f"order-{len(self.orders)}"
        filled = order.quantity - 1 if self.partial_fill else order.quantity
        self.position += filled if order.side == "buy" else -filled
        status = "filled" if filled == order.quantity else "ioc_expired"
        self.trades[order_id] = Trade(order_id, order, status, filled)
        return order_id


class OrderFlow:
    def __init__(self, broker, unit, *, clock=time):
        if type(unit) is not int or unit < 1:
            raise ValueError("開倉口數須為正整數")
        self.broker = broker
        self.unit = unit
        self.clock = clock
        self.seen = set()
        self.pending = None

    def is_fresh(self, signal):
        return 0 <= self.clock() - signal.received_at <= 30

    def require_fresh(self, signal):
        if not self.is_fresh(signal):
            raise TradingPaused("訊號已過期，停止送出下一筆請求")

    def on_signal(self, signal):
        if (not signal.event_id or type(signal.direction) is not int
                or signal.direction not in (-1, 0, 1)):
            raise ValueError("訊號須有 ID，方向須為 1、-1 或 0")
        if signal.event_id in self.seen or not self.is_fresh(signal):
            return False
        if self.pending is not None:
            raise TradingPaused("前筆委託仍待核對")

        self.seen.add(signal.event_id)
        self.cancel_working_orders(signal)
        # 【查部位】從本機假券商取得庫存。多單為正，空單為負。
        position = self.broker.get_position()
        print(f"  查得庫存 {position:+d} 口")
        if position:
            # 【平倉】有庫存就先把目標設為零，確認平倉後才繼續。
            self.move_position(position, 0, "平倉", signal)
        if signal.direction:
            # 【開倉】用訊號方向乘上設定口數，從空手建立指定部位。
            self.move_position(0, signal.direction * self.unit, "開倉", signal)
        return True

    def working_orders(self):
        return [trade for trade in self.broker.list_trades()
                if trade.order.contract == DEMO_CONTRACT and trade.status in WORKING_STATUSES]

    def cancel_working_orders(self, signal):
        working = self.working_orders()
        for trade in working:
            self.require_fresh(signal)
            print(f"  送出撤單請求 {trade.order_id}")
            self.broker.cancel_order(trade.order_id)
        for trade in working:
            status = self.broker.get_trade(trade.order_id).status
            print(f"  查詢撤單結果 {trade.order_id}：{status}")
            if status not in TERMINAL_STATUSES:
                raise TradingPaused("撤單尚未確認結束，停止下單")
        if self.working_orders():
            raise TradingPaused("仍有未完成委託，停止下單")

    def check_before_submit(self, previous, signal):
        self.require_fresh(signal)
        if self.broker.get_position() != previous:
            raise TradingPaused("送單前庫存變動，請核對")

    def move_position(self, previous, target, phase, signal):
        self.check_before_submit(previous, signal)
        delta = target - previous
        order = Order(DEMO_CONTRACT, "buy" if delta > 0 else "sell", abs(delta), "Auto")
        self.pending = order
        side = "買進" if order.side == "buy" else "賣出"
        print(f"  {phase}送單：{order.contract} {side} {order.quantity} 口 "
              f"{order.price_type} {order.time_in_force} {order.open_close}")
        # 開倉與平倉共用這個模擬送單點，下一步會核對成交和庫存。
        order_id = self.broker.place_order(order)
        print(f"  券商回傳委託編號 {order_id}")
        trade = self.broker.get_trade(order_id)
        actual = self.broker.get_position()
        print(f"  查詢成交 {order_id}：{trade.status}，"
              f"成交 {trade.filled_quantity}/{order.quantity} 口，庫存 {actual:+d}")
        if trade.status != "filled" or trade.filled_quantity != order.quantity or actual != target:
            raise TradingPaused("成交口數或成交後庫存仍待核對，暫停後續委託")
        self.pending = None


def main():
    # 【登入】本檔直接建立本機假券商。登入寫法見 shioaji_example.py 的 initialize_session()。
    # 【登出】本檔的假券商隨程式結束。登出寫法見 shioaji_example.py 的 main()。
    old_order = Trade("old-1", Order(DEMO_CONTRACT, "buy", 1, "Auto"), "working")
    flow = OrderFlow(FakeBroker(position=3, trades=(old_order,)), unit=2)
    print("模擬一：反手、同方向新訊號、重複訊號、空手")
    for event_id, direction in (("demo-1", -1), ("demo-2", -1),
                                ("demo-2", -1), ("demo-3", 0)):
        print(f"{event_id}，方向 {direction:+d}")
        if not flow.on_signal(Signal(event_id, direction, time())):
            print("  略過訊號")

    print("\n模擬二：平倉部分成交")
    flow = OrderFlow(FakeBroker(position=3, partial_fill=True), unit=2)
    for event_id in ("demo-4", "demo-5"):
        print(event_id)
        try:
            flow.on_signal(Signal(event_id, -1, time()))
        except TradingPaused as exc:
            print(f"  暫停：{exc}")

    print("\n模擬三：撤單仍待確認")
    flow = OrderFlow(FakeBroker(trades=(old_order,), confirm_cancel=False), unit=2)
    try:
        flow.on_signal(Signal("demo-6", 1, time()))
    except TradingPaused as exc:
        print(f"  暫停：{exc}")

    print("\n模擬四：送單前訊號過期")
    ticks = iter((100, 131))
    flow = OrderFlow(FakeBroker(), unit=2, clock=lambda: next(ticks))
    try:
        flow.on_signal(Signal("demo-7", 1, 100))
    except TradingPaused as exc:
        print(f"  暫停：{exc}")


if __name__ == "__main__":
    main()
