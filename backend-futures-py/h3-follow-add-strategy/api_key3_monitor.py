"""Run the isolated API_KEY3 conditional H2/H3 strategy, or check it offline."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import sqlite3
import sys
import time

BASE = Path(__file__).resolve().parent
BACKEND = BASE.parent
sys.path[:0] = [str(BASE), str(BACKEND / 'h3-common'), str(BACKEND)]

from api_key3_history import MarketPrices, TAIPEI, local_trade_events, tradingview_events
from api_key3_peer_fills import peer_fill_quote
from api_key3_replay import RoutedHistory, SnapshotUnavailable, active_h2, active_h3, replay_trades
from api_key3_strategy import ConditionalPortfolio
from api_key3_reports import TradeReports
from api_key3_yahoo import yahoo_quote
from auto_rollover import AutomaticRollover, ROLLOVER_PHASES
from broker import PyramidBroker
from ef_trade_runtime import Notifications
from h3_check_schedule import notify_resumed, wait_for_checks
from order_units import api_key3_units
from h3_signal_retry import handle_signal, reconnect_broker
from h_core import Store, TradingError
from reconcile import reconcile_filled_order
from rollover import ledger_symbol
from runtime import LedgerError, RolloverPause
from shioaji_reconnect_watchdog import BrokerReconnectWatchdog
from signal_journal import SignalJournal
from strategy import number
import shioaji_tmf_target as shared

RUNTIME = BASE / 'runtime/api_key3'
RECORDS = BASE / 'records/api_key3'
SOURCE_H2 = BACKEND / 'telegram-relay-records/h2_signal_events.jsonl'
SOURCE_H3 = BACKEND / 'telegram-relay-records/h3_signal_events.jsonl'
HISTORY_H3 = BACKEND / 'tv_doc/h_trade.csv'
MARKET = BACKEND / 'tv_doc/webhook_data_1min.csv'
SNAPSHOT_TIMEOUT_MS = 2000
SNAPSHOT_MAX_AGE_SECONDS = 10
TAIPEI_OFFSET_SECONDS = TAIPEI.utcoffset(None).total_seconds()


class LiveTrades:
    """Cache the latest real trade for one SDK connection and delivery month."""

    def __init__(self, api, contract):
        self.api = api
        self.contract = contract
        self.code = contract.code
        self.latest = None

    def on_tick(self, exchange, tick):
        if tick.code != self.code or tick.simtrade:
            return
        try:
            price = number(tick.close, positive=True)
            traded_at = tick.datetime
            if traded_at.tzinfo is None:
                traded_at = traded_at.replace(tzinfo=TAIPEI)
            quoted = traded_at.timestamp()
        except (AttributeError, OverflowError, ValueError):
            return
        if quoted > time.time():
            return
        previous = self.latest
        if previous is None or quoted >= previous[1]:
            self.latest = price, quoted
        if previous is None:
            print(f'【API_KEY3】已收到 {self.code} 即時成交行情', flush=True)

    def read(self):
        latest = self.latest
        if latest is None:
            return None
        price, quoted = latest
        captured = time.time()
        if 0 <= captured - quoted <= SNAPSHOT_MAX_AGE_SECONDS:
            return self.code, price, quoted, captured
        return None


class Key3Broker(PyramidBroker):
    account_label = 'API_KEY3'
    live_trades = None

    def __init__(self, api, *args, **kwargs):
        self.verified_identity = account_identity(api)
        super().__init__(api, *args, **kwargs)

    def check(self):
        super().check()
        if account_identity(self.api) != self.verified_identity:
            raise LedgerError('API_KEY3 連線期貨帳號已變動，停止策略委託')

    def signal_quote(self, key, direction, at):
        self.check()
        try:
            return (*self.snapshot_quote(), 'sinopac_snapshot')
        except SnapshotUnavailable as exc:
            stream = self.live_trades
            if stream is not None and stream.api is self.api and stream.code == self.contract_code:
                quote = stream.read()
                if quote is not None:
                    print(f'【API_KEY3】{exc}，改用 {stream.code} 即時成交', flush=True)
                    return (*quote, 'sinopac_tick')
            quote = peer_fill_quote(key, direction, at, self.contract_code, SNAPSHOT_MAX_AGE_SECONDS)
            if quote is not None:
                return quote
            try:
                return yahoo_quote(self.contract_code, SNAPSHOT_MAX_AGE_SECONDS)
            except SnapshotUnavailable as yahoo_error:
                raise SnapshotUnavailable(f'{exc}｜無有效永豐即時成交或同訊號成交｜{yahoo_error}') from yahoo_error

    def subscribe_signal_quotes(self):
        stream = self.live_trades
        if stream is not None and stream.api is self.api:
            if stream.code == self.contract_code:
                return
            try:
                self.api.quote.unsubscribe(stream.contract, quote_type=self.sj.constant.QuoteType.Tick,
                                           version=self.sj.constant.QuoteVersion.v1)
            except Exception as exc:
                print(f'【API_KEY3】{stream.code} 即時成交取消訂閱失敗（{type(exc).__name__}）', flush=True)
        contract = shared._contract(self.api, self.contract_code)
        stream = LiveTrades(self.api, contract)
        self.live_trades = stream
        try:
            self.api.set_on_tick_fop_v1_callback(stream.on_tick)
            self.api.quote.subscribe(contract, quote_type=self.sj.constant.QuoteType.Tick,
                                     version=self.sj.constant.QuoteVersion.v1)
        except Exception as exc:
            print(f'【API_KEY3】{stream.code} 即時成交訂閱失敗（{type(exc).__name__}），有訊號時使用快照', flush=True)
        else:
            print(f'【API_KEY3】已訂閱 {stream.code} 即時成交行情', flush=True)

    def snapshot_quote(self):
        try:
            contract = shared._contract(self.api, self.contract_code)
            snapshots = self.api.snapshots([contract], timeout=SNAPSHOT_TIMEOUT_MS)
        except Exception as exc:
            raise SnapshotUnavailable(f'永豐行情快照查詢失敗（{type(exc).__name__}）') from exc
        if not isinstance(snapshots, (list, tuple)):
            raise SnapshotUnavailable('永豐行情快照回傳格式無效')
        if len(snapshots) != 1:
            raise SnapshotUnavailable(f'永豐行情快照回傳 {len(snapshots)} 筆，預期 1 筆')
        snapshot = snapshots[0]
        code = getattr(snapshot, 'code', None)
        if code != self.contract_code:
            raise SnapshotUnavailable(f'永豐行情快照合約不符（收到 {code!r}，預期 {self.contract_code}）')
        try:
            price = number(getattr(snapshot, 'close', None), positive=True)
        except ValueError as exc:
            raise SnapshotUnavailable('永豐行情快照成交價無效') from exc
        try:
            quoted = int(getattr(snapshot, 'ts', None)) / 1_000_000_000
        except (TypeError, ValueError, OverflowError) as exc:
            raise SnapshotUnavailable('永豐行情快照時間格式無效') from exc
        captured = time.time()
        # Some SDK versions encode Taiwan wall time as a UTC epoch value.
        if quoted > captured:
            quoted -= TAIPEI_OFFSET_SECONDS
        age = captured - quoted
        if not 0 <= age <= SNAPSHOT_MAX_AGE_SECONDS:
            raise SnapshotUnavailable(f'永豐行情快照時間超出有效範圍（距查詢 {age:.2f} 秒）')
        return self.contract_code, price, quoted, captured


def load_env(path):
    if path.is_file():
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                key, value = line.split('=', 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def credentials():
    key, secret, person = (os.getenv(k, '').strip() for k in ('API_KEY3', 'SECRET_KEY3', 'PERSON_ID3'))
    if len(key) < 10 or not secret or not person:
        raise LedgerError('請設定 API_KEY3、SECRET_KEY3、PERSON_ID3')
    if key in (os.getenv('API_KEY'), os.getenv('API_KEY2')):
        raise LedgerError('API_KEY3 與另一個交易帳號使用相同金鑰')
    ca = Path(os.getenv('CA_PATH3') or os.getenv('CA_PATH') or BACKEND / 'Sinopac.pfx')
    if not ca.is_absolute():
        ca = BACKEND / ca
    if not ca.is_file():
        raise LedgerError('找不到永豐憑證，請檢查 CA_PATH3')
    return key, secret, person, ca


def expected_account():
    account = os.getenv('API_KEY3_ACCOUNT_ID', '').strip()
    if not account:
        raise LedgerError('請在 backend-futures-py/.env 設定 API_KEY3_ACCOUNT_ID，核對第三帳號後才登入')
    other_ids = ('API_KEY_ACCOUNT_ID', 'H3_PROTECTION_ACCOUNT_ID', 'H3_SHANE_ACCOUNT_ID')
    if account in {os.getenv(name, '').strip() for name in other_ids}:
        raise LedgerError('API_KEY3 期貨帳號與其他已設定的永豐策略重疊')
    return account


def account_identity(api):
    return tuple(shared._position_value(api.futopt_account, field) for field in ('broker_id', 'account_id'))


def connect(store, config):
    expected = expected_account()
    import shioaji as sj

    key, secret, person, ca = config
    api = sj.Shioaji(simulation=False)
    try:
        api.login(key, secret)
        broker_id, account = account_identity(api)
        if not account or not broker_id or str(account) != expected:
            raise LedgerError('永豐帳號與 API_KEY3_ACCOUNT_ID 不符，或沒有可用期貨帳號')
        identity = str(broker_id), str(account)
        api.activate_ca(ca_path=str(ca), ca_passwd=person, person_id=person)
        with store.db:
            store.db.execute('CREATE TABLE IF NOT EXISTS api_key3_account '
                             '(id INTEGER PRIMARY KEY CHECK(id=1), broker TEXT, account TEXT)')
            row = store.db.execute('SELECT broker,account FROM api_key3_account WHERE id=1').fetchone()
            if row is not None and row != identity:
                raise LedgerError('永豐帳號與 API_KEY3 專用帳本不符')
            store.db.execute('INSERT OR IGNORE INTO api_key3_account VALUES (1,?,?)', identity)
    except Exception:
        logout(api)
        raise
    return api, sj


def logout(api):
    try:
        api.logout()
    except Exception:
        print('API_KEY3 舊連線登出失敗', flush=True)


def seed_path():
    configured = os.getenv('API_KEY3_H2_HISTORY')
    local = RUNTIME / 'h2.csv'
    return Path(configured) if configured else local if local.is_file() else Path.home() / 'Downloads/h2.csv'


def history_seed(cutoff, h2_path, h3_path):
    h3 = tradingview_events(h3_path, cutoff) if h3_path else local_trade_events(HISTORY_H3, cutoff)
    return replay_trades(tradingview_events(h2_path, cutoff), h3)


def show_history(curves):
    for name, curve in curves.items():
        at = datetime.fromtimestamp(curve.at, TAIPEI).isoformat()
        print(f'{name.upper()} 已回溯 {curve.closed} 筆｜目前回撤 {curve.drawdown:f}點｜'
              f'歷史最大回撤 {curve.max_drawdown or "0"}點｜連輸 {curve.losses}筆｜'
              f'虛擬方向 {curve.direction:+d}｜進場價 {curve.entry or "空手"}｜最後紀錄 {at}', flush=True)
    h2, h3 = curves['h2'], curves['h3']
    print(f'H2 條件 {"已啟動" if active_h2(h2, h3) else "待觸發"}｜'
          f'H3 條件 {"已啟動" if active_h3(h3) else "待觸發"}', flush=True)


def watch(engine, journals, poll):
    l500 = None
    if api_key3_units().l500:
        from api_key3_l500 import L500Feed
        l500 = L500Feed(BACKEND / 'tv_doc/l500_trade.csv', engine.store.db)
        engine.l500_notice = l500.notice
    last_failed_quote = None
    while True:
        wait_for_checks()
        engine.broker.check()
        if engine.broker.rollover.synchronize():
            engine.broker.subscribe_signal_quotes()
            notify_resumed(engine.notify, 'API_KEY3｜H2／H3 條件跟單')
            while True:
                available = [(j, item) for j in journals if (item := j.peek()) is not None]
                if not available:
                    break
                journal, (event, next_offset) = min(available, key=lambda pair: (
                    SignalJournal.arrival(pair[1][0]), pair[0].route != 'h'))
                try:
                    handle_signal(engine, event)
                except SnapshotUnavailable as exc:
                    if event.get('signal_key') != last_failed_quote:
                        last_failed_quote = event.get('signal_key')
                        engine.notify(f'【API_KEY3】{last_failed_quote}｜{exc}｜本筆不送單')
                    break
                except RolloverPause:
                    break
                journal.offset = next_offset
            if l500:
                try:
                    l500.poll(engine)
                except RolloverPause:
                    pass
        engine.reports.poll()
        time.sleep(poll)


def startup_notice(units, held, targets, actual):
    lines = [
        '【API_KEY3】條件跟單已啟動',
        f'H2 加碼 {units.h2}口，帳本 {held.h2:+d}口',
        f'H3 加碼 {units.h3}口，帳本 {held.h3:+d}口',
        f'L500 跟單 {units.l500}口，帳本 {held.l500:+d}口',
        f'H2／H3 歷史重算目標 {targets.net:+d}口',
    ]
    total = f'三策略帳本淨合計 {held.net:+d}口'
    if actual is None:
        lines.append(f'{total}｜換月原委託待核對')
    else:
        difference = actual - held.net
        status = f'⚠️ 券商減帳本 {difference:+d}口' if difference else '✅ 一致'
        lines.append(f'{total}｜券商 {actual:+d}口｜{status}')
    return '\n'.join(lines)


def run_session(store, notify, config, history, started_at, journals, poll):
    required = [key for (key,) in store.db.execute("SELECT id FROM signals WHERE id GLOB 'h[23]-dual:*'")]
    curves, targets = history.replay(required=required, before_at=started_at)
    wait_for_checks()
    api, sj = connect(store, config)
    try:
        watchdog = BrokerReconnectWatchdog(float(os.getenv('H3_REENTRY_RECONNECT_TIMEOUT_SECONDS', '120')))
        api.set_event_callback(watchdog.on_event)
        pending = store.pending()
        rollover_pending = bool(pending and pending.get('phase') in ROLLOVER_PHASES)
        if pending and not rollover_pending:
            backup = RUNTIME / f'before_recovery_{time.time_ns()}.sqlite'
            reconcile_filled_order(store, api, backup, RECORDS, allow_rejected=True)
        broker = Key3Broker(api, sj, store, watchdog, records=RECORDS, allow_pending=rollover_pending)
        broker.unit = api_key3_units().h3
        broker.reconnect_for_signal = lambda: reconnect_broker(
            broker, lambda: logout(broker.api), lambda: connect(store, config)[0])
        symbol = ledger_symbol(store, shared.tmf_contract_code(api))
        broker.contract_code = symbol
        engine = ConditionalPortfolio(store, broker, symbol, notify, started_at=started_at,
                                      history=history, live_quote=broker.signal_quote)
        engine.reports = TradeReports(store.db, RECORDS)
        engine.reports.refresh()
        broker.rollover = AutomaticRollover(engine, RUNTIME)
        actual = None if rollover_pending else broker.startup_position()
        if not rollover_pending:
            engine.refresh_virtual_history(curves)
            broker.subscribe_signal_quotes()
        show_history(curves)
        print(f'歷史重算目標｜H2 {targets.h2:+d}口｜H3 {targets.h3:+d}口｜合計 {targets.net:+d}口', flush=True)
        notify(startup_notice(api_key3_units(), engine.strategy_positions(), targets, actual))
        watch(engine, journals, poll)
    finally:
        logout(broker.api if 'broker' in locals() else api)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-config', action='store_true', help='回溯歷史並檢查本機設定；不登入')
    parser.add_argument('--h2-history', type=Path, help='TradingView H2 逐筆匯出 CSV')
    parser.add_argument('--h3-history', type=Path, help='TradingView H3 逐筆匯出 CSV')
    args = parser.parse_args(argv)
    load_env(BACKEND / '.env')
    units = api_key3_units()
    print(f'API_KEY3｜H2 條件跟單 {units.h2} 口｜H3 條件跟單 {units.h3} 口')
    config = credentials()
    started_at = time.time()
    h2_path = args.h2_history or seed_path()
    h3_path = args.h3_history
    if h3_path is None:
        configured_h3 = os.getenv('API_KEY3_H3_HISTORY')
        local_h3 = RUNTIME / 'h3.csv'
        h3_path = Path(configured_h3) if configured_h3 else local_h3 if local_h3.is_file() else None
    for path in (SOURCE_H2, SOURCE_H3, MARKET):
        if not path.is_file():
            raise LedgerError(f'缺少輸入檔：{path.name}')
    seed = history_seed(started_at, h2_path, h3_path)
    market = MarketPrices(MARKET)
    index_started = time.monotonic()
    market.refresh()
    print(f'行情索引已就緒｜{time.monotonic() - index_started:.2f} 秒', flush=True)
    history = RoutedHistory(seed, SOURCE_H2, SOURCE_H3, market)
    ledger = RUNTIME / 'api_key3.sqlite'
    if args.check_config:
        def check_l500(db=None):
            if units.l500:
                from api_key3_l500 import read_target
                _, direction, stats = read_target(BACKEND / 'tv_doc/l500_trade.csv', db)
                print(f'L500 跟單 {units.l500} 口｜目標 {direction * units.l500:+d} 口｜{stats.summary()}')

        if ledger.is_file():
            with closing(sqlite3.connect(ledger.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                check_l500(db)
                history.attach_quote_ledger(db)
                curves, targets = history.replay()
        else:
            check_l500()
            curves, targets = history.replay()
        show_history(curves)
        print(f'歷史重算目標｜H2 {targets.h2:+d}口｜H3 {targets.h3:+d}口｜合計 {targets.net:+d}口')
        try:
            expected_account()
        except LedgerError as exc:
            print(f'API_KEY3 歷史檢查完成，實盤設定待補：{exc}', flush=True)
        else:
            print('API_KEY3 本機設定及回溯檢查通過，未登入永豐。', flush=True)
        return

    from filelock import FileLock

    RUNTIME.mkdir(parents=True, exist_ok=True)
    with FileLock(str(RUNTIME / 'monitor.lock'), timeout=0):
        store = Store(ledger)
        try:
            history.attach_quote_ledger(store.db, writable=True)
            notify = Notifications(lambda: os.getenv('DISCORD_INCREASE_INVESTMENT', ''),
                                   RECORDS / 'notifications.jsonl')
            journals = (SignalJournal(SOURCE_H3, 'h', replay=True), SignalJournal(SOURCE_H2, 'h2', replay=True))
            poll = max(.1, float(os.getenv('H3_REENTRY_POLL_SECONDS', '0.25')))
            last_notice, last_time = None, 0
            while True:
                wait_for_checks()
                try:
                    run_session(store, notify, config, history, started_at, journals, poll)
                except Exception as exc:
                    reason = str(exc) if isinstance(exc, TradingError) else type(exc).__name__
                    now = time.monotonic()
                    if reason != last_notice or now - last_time >= 300:
                        notify(f'【API_KEY3】等待核對：{reason}')
                        last_notice, last_time = reason, now
                    time.sleep(5)
        finally:
            store.db.close()


if __name__ == '__main__':
    main()
