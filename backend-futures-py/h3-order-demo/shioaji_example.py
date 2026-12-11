"""Shioaji call sequence exercised with local stand-ins for api and sj."""

from types import SimpleNamespace as Record


ORDER_TIMEOUT_MS = 30_000
WORKING = {"Submitted", "PreSubmitted", "PartFilled"}
TERMINAL = {"Filled", "Cancelled", "Failed", "Inactive"}


def initialize_session(api):
    # 【登入】用假 API Key 與 Secret Key 呼叫本機假券商的 login()。
    api.login(api_key="DEMO-API-KEY", secret_key="DEMO-SECRET-KEY")
    print("api.login(api_key=..., secret_key=...) → 模擬登入成功")
    select_futures_account(api, broker_id="DEMO-BROKER", account_id="DEMO-ACCOUNT")
    activated = api.activate_ca(
        ca_path="demo-certificate.pfx",
        ca_passwd="DEMO-CA-PASSWORD",
        person_id="DEMO-PERSON-ID",
    )
    if not activated:
        raise RuntimeError("憑證啟用失敗，停止撤單與下單")
    print("api.activate_ca(ca_path=..., ca_passwd=..., person_id=...) → True（模擬）")


def select_futures_account(api, *, broker_id, account_id):
    default = api.futopt_account
    if default is None or not default.account_id:
        raise RuntimeError("登入後找不到可用的預設期貨帳戶")
    # The SDK returns different account classes for futures and stock accounts.
    matches = [account for account in api.list_accounts()
               if isinstance(account, type(default))
               and (account.broker_id, account.account_id) == (broker_id, account_id)]
    if len(matches) != 1:
        raise RuntimeError("找不到唯一符合分公司與帳號的期貨帳戶")
    print(f"api.list_accounts() → 找到 {broker_id}/{account_id}")
    api.set_default_account(matches[0])
    selected = api.futopt_account
    if (selected is None or (selected.broker_id, selected.account_id) != (broker_id, account_id)):
        raise RuntimeError("期貨帳戶切換後核對失敗")
    print(f"api.set_default_account(account) → {selected.account_id}")


def status_name(trade):
    status = trade.status.status
    return getattr(status, "value", status)


def trade_id(trade):
    return trade.order.id or getattr(trade.status, "id", "")


def build_order(api, sj, delta, *, close_only=False):
    if delta == 0:
        raise ValueError("目標庫存與目前庫存相同，無須組單")
    return api.Order(
        action=sj.constant.Action.Buy if delta > 0 else sj.constant.Action.Sell,
        price=0,
        quantity=abs(delta),
        price_type=sj.constant.FuturesPriceType.MKT,
        order_type=sj.constant.OrderType.IOC,
        octype=sj.constant.FuturesOCType.Cover if close_only else sj.constant.FuturesOCType.Auto,
        account=api.futopt_account,
    )


def cancel_working_orders(api, contract):
    account = api.futopt_account

    def contract_trades():
        return [trade for trade in api.list_trades()
                if trade.contract.code == contract.code
                and trade.order.account.broker_id == account.broker_id
                and trade.order.account.account_id == account.account_id]

    api.update_status(account, timeout=ORDER_TIMEOUT_MS)
    working = [trade for trade in contract_trades() if status_name(trade) not in TERMINAL]
    ids = [trade_id(trade) for trade in working]
    if (not all(ids) or len(set(ids)) != len(ids)
            or any(status_name(trade) not in WORKING for trade in working)):
        raise RuntimeError("原委託狀態未確認，停止撤單及後續下單")
    for trade in working:
        print(f"api.cancel_order(trade) → {trade_id(trade)}")
        api.cancel_order(trade, timeout=5000)

    api.update_status(account, timeout=ORDER_TIMEOUT_MS)
    refreshed = contract_trades()
    for order_id in ids:
        matches = [trade for trade in refreshed if trade_id(trade) == order_id]
        if len(matches) != 1 or status_name(matches[0]) not in TERMINAL:
            raise RuntimeError("撤單尚未確認，停止後續下單")
        print(f"api.list_trades() → {order_id} {status_name(matches[0])}")
    if any(status_name(trade) not in TERMINAL for trade in refreshed):
        raise RuntimeError("仍有未完成委託，停止後續下單")


def read_position(api, contract):
    # 【查部位】查預設期貨帳戶的庫存，只加總指定合約。多單為正，空單為負。
    positions = api.list_positions(api.futopt_account)
    return sum(position.quantity if position.direction == "Buy" else -position.quantity
               for position in positions if position.code == contract.code)


def submit_and_confirm(api, sj, contract, previous, target):
    order = build_order(api, sj, target - previous)
    print(f"api.Order(...) → {order.action} {order.quantity} 口 "
          f"{order.price_type} {order.order_type} {order.octype}，price={order.price}")
    if read_position(api, contract) != previous:
        raise RuntimeError("送單前庫存變動，停止下單")
    # 開倉與平倉都在這裡交給本機假券商撮合，方向與口數由目標和現有部位的差額決定。
    trade = api.place_order(contract, order, timeout=ORDER_TIMEOUT_MS)
    if trade is None:
        raise RuntimeError("券商未回傳委託，停止後續下單")
    print(f"api.place_order(contract, order) → {trade_id(trade)} {status_name(trade)}")

    api.update_status(trade=trade, timeout=ORDER_TIMEOUT_MS)
    status = status_name(trade)
    filled = trade.status.deal_quantity
    print(f"api.update_status(trade=trade) → {status}，成交 {filled}/{order.quantity} 口")
    for deal in trade.status.deals:
        print(f"  成交明細 {deal.quantity} 口 @ {deal.price}")

    actual = read_position(api, contract)
    print(f"api.list_positions(api.futopt_account) → {actual:+d} 口")
    if status not in {"Filled", "Cancelled"} or filled != order.quantity or actual != target:
        raise RuntimeError("成交或庫存未確認，停止後續下單")
    return actual


# The executable entry point only creates these local, in-memory stand-ins.
class FakeFutureAccount(Record):
    pass


class FakeShioaji:
    constant = Record(
        Action=Record(Buy="Buy", Sell="Sell"),
        FuturesPriceType=Record(MKT="MKT"),
        OrderType=Record(IOC="IOC"),
        FuturesOCType=Record(Auto="Auto", Cover="Cover"),
    )

    def __init__(self, *, simulation):
        if simulation is not True:
            raise ValueError("離線 Demo 僅使用 simulation=True")
        default = FakeFutureAccount(broker_id="DEMO-BROKER", account_id="DEMO-DEFAULT")
        target = FakeFutureAccount(broker_id="DEMO-BROKER", account_id="DEMO-ACCOUNT")
        stock = Record(broker_id="DEMO-BROKER", account_id="DEMO-ACCOUNT")
        self._accounts = [stock, default, target]
        self._default_account = default
        self.futopt_account = None
        self._ca_active = False
        contract = Record(code="TMF-DEMO-MONTH")
        self.Contracts = Record(Futures=Record(TMF=(contract,)))
        self.positions = {default.account_id: 0, target.account_id: 3}
        self.trades = [Record(contract=contract,
                              order=Record(id="DEMO-OLD-1", account=target),
                              status=Record(status="Submitted", deal_quantity=0, deals=[]))]

    def login(self, *, api_key, secret_key):
        if (api_key, secret_key) != ("DEMO-API-KEY", "DEMO-SECRET-KEY"):
            raise ValueError("離線 Demo 只接受範例金鑰")
        self.futopt_account = self._default_account
        self._ca_active = False
        return self.list_accounts()

    def list_accounts(self):
        return list(self._accounts) if self.futopt_account is not None else []

    def set_default_account(self, account):
        if not isinstance(account, FakeFutureAccount) or account not in self.list_accounts():
            raise ValueError("請指定已登入的期貨帳戶")
        self.futopt_account = account

    def activate_ca(self, *, ca_path, ca_passwd, person_id):
        # Simulate the boolean result without opening a certificate file.
        self._ca_active = self.futopt_account is not None and (
            ca_path, ca_passwd, person_id
        ) == ("demo-certificate.pfx", "DEMO-CA-PASSWORD", "DEMO-PERSON-ID")
        return self._ca_active

    def logout(self):
        self.futopt_account = None
        self._ca_active = False
        return True

    def Order(self, **fields):
        return Record(**fields)

    def place_order(self, contract, order, *, timeout):
        if not self._ca_active or order.account != self.futopt_account:
            raise RuntimeError("憑證或期貨帳戶未確認，停止模擬送單")
        trade = Record(contract=contract, order=Record(id=f"DEMO-NEW-{len(self.trades)}", **vars(order)),
                       status=Record(status="PendingSubmit", deal_quantity=0, deals=[]))
        self.trades.append(trade)
        return trade

    def cancel_order(self, trade, *, timeout):
        if not self._ca_active or trade.order.account != self.futopt_account:
            raise RuntimeError("憑證或期貨帳戶未確認，停止模擬撤單")
        trade.status.status = "PendingCancel"

    def update_status(self, account=None, *, trade=None, timeout):
        trades = ([trade] if trade is not None
                  else [item for item in self.trades if item.order.account == account])
        for item in trades:
            if item.status.status == "PendingCancel":
                item.status.status = "Cancelled"
            elif item.status.status == "PendingSubmit":
                quantity = item.order.quantity
                delta = quantity if item.order.action == "Buy" else -quantity
                self.positions[item.order.account.account_id] += delta
                item.status = Record(status="Filled", deal_quantity=quantity,
                                     deals=[Record(quantity=quantity, price=100)])

    def list_trades(self):
        return list(self.trades)

    def list_positions(self, account):
        position = self.positions[account.account_id]
        direction = "Buy" if position > 0 else "Sell"
        return [Record(code=self.Contracts.Futures.TMF[0].code, direction=direction,
                       quantity=abs(position))] if position else []


def main():
    sj = Record(Shioaji=FakeShioaji, constant=FakeShioaji.constant)
    api = sj.Shioaji(simulation=True)
    print("離線模擬：登入、選期貨帳戶、啟用憑證、撤單與反手")
    try:
        initialize_session(api)
        contract, = api.Contracts.Futures.TMF
        cancel_working_orders(api, contract)
        previous = read_position(api, contract)
        # 【平倉】目標部位設為零，確認成交且庫存歸零後才繼續。
        flat = submit_and_confirm(api, sj, contract, previous, target=0)
        # 【開倉】從空手建立目標部位。這個例子開空 2 口。
        submit_and_confirm(api, sj, contract, flat, target=-2)
    finally:
        # 【登出】流程成功或失敗都會在這裡結束本機模擬會話。
        api.logout()
        print("api.logout() → 模擬登出")


if __name__ == "__main__":
    main()
