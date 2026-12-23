"""Account-two fixed-quantity H3/H2 following monitor; no price-based exits."""
import argparse
from datetime import datetime
import json
import os
import time

import protection_bootstrap
from protection_bootstrap import BASE, BACKEND
from broker import PyramidBroker
from portfolio_runtime import FixedPortfolioEngine
from monitor_and_trade import watch as watch_portfolio
from signal_journal import SignalJournal
from net_positions import positions_initialized
from reconcile import reconcile_filled_order
import protection_account as account
from protection_runtime import ProtectionEngine
from protection_rollover import ProtectionRollover
from h_core import Store, TradingError
from h3_check_schedule import wait_for_checks
from order_units import api_key2_units
from h3_signal_retry import reconnect_broker
from console_status import ConsoleStatus
from runtime import LedgerError
from rollover import ledger_symbol
from auto_rollover import AutomaticRollover, ROLLOVER_PHASES
from ef_trade_runtime import Notifications, position_text
from shioaji_reconnect_watchdog import BrokerReconnectWatchdog

H2_SOURCE = BACKEND / 'telegram-relay-records/h2_signal_events.jsonl'
SOURCE = BACKEND / 'telegram-relay-records/h3_signal_events.jsonl'


def mode_paths(simulation):
    mode = 'simulation' if simulation else 'live'
    return (BASE / 'runtime' / mode, BASE / 'records' / mode,
            BASE / 'runtime' / mode / f'api_key2.{mode}.sqlite')


RUNTIME, RECORDS, STATE_PATH = mode_paths(account.BROKER_SIMULATION)
# Same lock as the previous account-two strategy. Never run both concurrently.
LEGACY = BACKEND / 'ef-morning-weekend-hedge-strategy'
LOCK = LEGACY / 'runtime/monitor.lock'
WEBHOOK_ENV = 'DISCORD_H3_TP_WEBHOOK_URL'


def load_env():
    path = BACKEND / '.env'
    if path.is_file():
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            if line.strip() and not line.lstrip().startswith('#') and '=' in line:
                key, value = line.split('=', 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def check_legacy():
    # Never overwrite or assume ownership of the old account-two book.
    for path in (LEGACY / 'runtime/state.json', LEGACY / 'runtime/guard.json'):
        if path.is_file():
            value = json.loads(path.read_text(encoding='utf-8-sig'))
            if value:
                raise LedgerError('永豐2仍有舊EF狀態；須核對並封存後才能啟用新H3策略')
    old = LEGACY / 'runtime/live_state.json'
    if old.is_file():
        value = json.loads(old.read_text(encoding='utf-8-sig'))
        attempt = value.get('attempt') or {}
        if (value.get('position') != 0 or value.get('target') != 0
                or attempt.get('status') not in {None, 'no_order_needed', 'confirmed'}):
            raise LedgerError('永豐2舊EF帳本有部位或未確認委託，須先核對')
    # Legacy runtime files differ by version; unknown databases also require review.
    if (LEGACY / 'runtime').exists():
        for path in (LEGACY / 'runtime').glob('*.sqlite*'):
            if path.stat().st_size:
                raise LedgerError('永豐2仍有舊EF資料庫，先核對封存，不自動接管')


def check_config():
    account.credentials()
    account.required('H3_PROTECTION_ACCOUNT_ID')
    webhook = account.required(WEBHOOK_ENV)
    if not webhook.startswith('https://'):
        raise ValueError('DISCORD_H3_TP_WEBHOOK_URL 須為 HTTPS')
    for key in ('API_KEY', 'API_KEY3'):
        if os.getenv(key) and os.getenv(key) == os.getenv('API_KEY2'):
            raise ValueError('API_KEY2 與其他帳戶金鑰相同，停止設定檢查')
    for path, _ in signal_sources():
        if not path.is_file():
            raise ValueError('缺少輸入檔：'+path.name)
    check_legacy()


class AccountTwoEngine(FixedPortfolioEngine):
    account_label = 'API_KEY2'
    units = staticmethod(api_key2_units)
    simulation = account.BROKER_SIMULATION


class AccountTwoBroker(PyramidBroker):
    account_label = 'API_KEY2'


def signal_sources():
    return api_key2_units().signal_sources(SOURCE, H2_SOURCE)


def startup_notice(engine):
    positions = engine.strategy_positions()
    units = engine.units()
    mode = '模擬' if account.BROKER_SIMULATION else '實盤'
    return (f'【API_KEY2｜H3／H2 跟單啟動｜{mode}】\n'
            f'H3 {position_text(positions.h3)}｜固定 {units.h3} 口\n'
            f'H2 {position_text(positions.h2)}｜固定 {units.h2} 口\n'
            f'策略目標淨部位 {position_text(positions.net)}')


def watch(engine, journals, poll=2):
    watch_portfolio(engine, journals, poll, notice=startup_notice, console_label='永豐2 H3／H2')


def run_session(store, notify, poll, journals):
    try:
        check_legacy()
        pending = store.pending()
        roll_pending = bool(pending and pending.get('phase') in ROLLOVER_PHASES)
        if pending and not roll_pending and pending.get('phase') != 'net':
            raise LedgerError('永豐2有舊版未確認委託，須核對，不重送')
        api, sj = account.initialize()
        watchdog = BrokerReconnectWatchdog(120)
        api.set_event_callback(watchdog.on_event)
        if pending and not roll_pending:
            backup = RUNTIME / ('api_key2.before_recovery_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '.sqlite')
            evidence = reconcile_filled_order(store, api, backup, RECORDS, allow_rejected=True)
            if evidence.get('rejected'):
                notify('【API_KEY2｜H3／H2】原委託已確認零成交，等待新訊號。')
        broker = AccountTwoBroker(api, sj, store, watchdog, records=RECORDS, allow_pending=roll_pending)
        broker.unit = api_key2_units().h3
        broker.reconnect_for_signal = lambda: reconnect_broker(
            broker, account.close, lambda: account.initialize()[0])
        symbol = ledger_symbol(store, account.shared.tmf_contract_code(api))
        broker.contract_code = symbol
        if not positions_initialized(store):
            legacy = ProtectionEngine(store, broker, symbol, notify)
            rollover = ProtectionRollover(legacy, RUNTIME, follow_external_rollover=True)
            plan = rollover.plan()
            if plan and plan.get('stage') != 'done':
                rollover.synchronize()
            symbol = legacy.symbol
        engine = AccountTwoEngine(store, broker, symbol, notify)
        broker.rollover = AutomaticRollover(engine, RUNTIME, follow_external_rollover=True)
        watch(engine, journals, poll)
    finally:
        account.close()


def supervise(store, notify, poll):
    journals = tuple(SignalJournal(path, route) for path, route in signal_sources())
    last, last_at = None, 0
    while True:
        wait_for_checks()
        try:
            run_session(store, notify, poll, journals)
            raise RuntimeError('監控迴圈意外結束')
        except Exception as exc:
            # Do not put provider exceptions (possibly credentials) in notices.
            reason = str(exc) if isinstance(exc, TradingError) else type(exc).__name__
            delay = 60 if isinstance(exc, LedgerError) else 5
            if reason != last or time.monotonic()-last_at >= 300:
                store.audit('protection_recovering', dict(reason=reason, pending=bool(store.pending())))
                try:
                    notify('【永豐2｜H3／H2跟單異常】'+reason+
                           f'；{delay}秒後重新核對，未確認委託不重送。')
                except Exception:
                    print('永豐2異常通知失敗，保留原始帳本', flush=True)
                print('永豐2等待核對：'+reason, flush=True)
                last, last_at = reason, time.monotonic()
            time.sleep(delay)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-config', action='store_true')
    args = parser.parse_args(argv)
    load_env()
    units = api_key2_units()
    check_config()
    if args.check_config:
        print(f'永豐2 H3 固定 {units.h3} 口｜H2 固定 {units.h2} 口，跟單設定通過；simulation={account.BROKER_SIMULATION}；通知使用 DISCORD_H3_TP_WEBHOOK_URL；未登入、未送單。')
        return
    if not units.h2 and not units.h3:
        print('永豐2 H3／H2 皆為 0，不登入、不送單。')
        return
    if os.getenv('H3_PROTECTION_ENABLE_ORDERS', '').lower() != 'true':
        raise ValueError('尚未啟用永豐2委託：H3_PROTECTION_ENABLE_ORDERS 必須明確設為 true')
    from filelock import FileLock
    RUNTIME.mkdir(parents=True, exist_ok=True)
    RECORDS.mkdir(parents=True, exist_ok=True)
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(LOCK), timeout=0):
        check_legacy()
        store = Store(STATE_PATH)
        console = ConsoleStatus('永豐2 H3／H2跟單', account.BROKER_SIMULATION)
        console.write('服務啟動，準備連線及核對；進入監控後每60秒輸出心跳。')
        notify = console.notifications(Notifications(lambda: os.getenv(WEBHOOK_ENV, ''), RECORDS/'notifications.jsonl'))
        try:
            supervise(store, notify, max(0.1, float(os.getenv('H3_PROTECTION_POLL_SECONDS', '0.25'))))
        finally:
            store.db.close()


if __name__ == '__main__':
    main()
