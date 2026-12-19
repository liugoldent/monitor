"""API_KEY fixed-quantity H3 and H2 following."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

BASE = Path(__file__).resolve().parent
BACKEND = BASE.parent
LEGACY = BACKEND / 'h3-flatten-reentry-strategy'
sys.path.insert(0, str(BACKEND / 'h3-common'))
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(BASE))

from h_core import Store, TradingError
from h3_check_schedule import notify_resumed, wait_for_checks
from order_units import api_key_units
from h3_signal_retry import handle_signal, reconnect_broker
from console_status import ConsoleStatus
from runtime import LedgerError, RolloverPause
from portfolio_runtime import FixedPortfolioEngine as Engine
from signal_journal import SignalJournal
from mdd_runtime import MddEngine
from net_positions import positions_initialized
from inventory import InventoryReporter
from ef_trade_runtime import Notifications, now_local, position_text
from shioaji_reconnect_watchdog import BrokerReconnectWatchdog
from broker import PyramidBroker
from reconcile import reconcile_filled_order
from rollover import ledger_symbol
from auto_rollover import AutomaticRollover, ROLLOVER_PHASES
import auto_trade

SOURCE = BACKEND / 'telegram-relay-records/h3_signal_events.jsonl'
H2_SOURCE = BACKEND / 'telegram-relay-records/h2_signal_events.jsonl'
RUNTIME = BASE / 'runtime'
STATE_PATH = RUNTIME / 'api_key.sqlite'
RECORDS = BASE / 'records/api_key'
# Keep the migration lock; the account-one ledger never reuses account-three state.
LOCK = LEGACY / 'runtime/monitor.lock'


def load_env():
    path = BACKEND / '.env'
    if path.is_file():
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            if line.strip() and not line.lstrip().startswith('#') and '=' in line:
                key, value = line.split('=', 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def check_legacy():
    old = LEGACY / 'runtime/state.json'
    if old.is_file():
        data = json.loads(old.read_text(encoding='utf-8'))
        if (data.get('guard', {}).get('pending') or data.get('current_entry')
                or data.get('last_signal', {}).get('status') == 'pending'):
            raise TradingError('舊H3策略仍有持倉或待核對委託，不自動接管')
    old_db = LEGACY / 'runtime/recovery.sqlite'
    if old_db.is_file():
        db = sqlite3.connect(old_db.resolve().as_uri() + '?mode=ro', uri=True)
        try:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'guard' in tables and db.execute('SELECT 1 FROM guard').fetchone():
                raise TradingError('舊H3策略存在未確認委託')
            for table in ('h3_recovery_state', 'shioaji_order_state'):
                if table in tables:
                    for (payload,) in db.execute(f'SELECT payload FROM {table}'):
                        state = json.loads(payload)
                        if state.get('expected') or state.get('pending'):
                            raise TradingError('舊H3策略帳本仍有部位或未確認委託，請先核對')
        finally:
            db.close()


def signal_sources():
    return api_key_units().signal_sources(SOURCE, H2_SOURCE)


def check_config():
    if len(auto_trade.required('API_KEY')) < 10:
        raise TradingError('API_KEY 格式無效（少於10字元）')
    auto_trade.required('SECRET_KEY')
    ca = Path(os.getenv('CA_PATH') or BACKEND / 'Sinopac.pfx')
    if not ca.is_file():
        raise TradingError('找不到 API_KEY 憑證')
    auto_trade.required('PERSON_ID')
    for path, _ in signal_sources():
        if not path.is_file():
            raise TradingError('找不到策略訊號／游擊／行情輸入檔：' + path.name)
    check_legacy()


def startup_notice(positions, unit):
    return ('【API_KEY｜H3／H2 跟單啟動｜實盤】\n'
            f'H3 {position_text(positions.h3)}｜固定 {unit} 口\n'
            f'H2 {position_text(positions.h2)}｜固定 {api_key_units().h2} 口\n'
            f'策略目標淨部位 {position_text(positions.net)}')


def watch(engine, journals, poll=2, *, notice=None, console_label='永豐1 H3／H2'):
    while True:
        wait_for_checks()
        if engine.broker.rollover is None or engine.broker.rollover.synchronize():
            break
        engine.broker.check()
        time.sleep(poll)
    wait_for_checks()
    inventory = InventoryReporter(engine)
    if inventory.startup(now_local())['status'] != 'success':
        raise TradingError('啟動查倉失敗，重新連線核對')
    engine.notify(notice(engine) if notice else startup_notice(engine.strategy_positions(), engine.broker.unit))
    watch_loop(engine, journals, poll, inventory, console_label)


def watch_loop(engine, journals, poll, inventory, console_label='永豐1 H3／H2'):
    console = ConsoleStatus(console_label, getattr(type(engine), 'simulation', False))
    while True:
        wait_for_checks()
        engine.broker.check()
        if engine.broker.rollover is not None and not engine.broker.rollover.synchronize():
            time.sleep(poll)
            continue
        console.heartbeat(engine)
        notify_resumed(engine.notify, getattr(engine, 'account_label', 'API_KEY') + '｜H2／H3')
        while True:
            available = [(journal, item) for journal in journals if (item := journal.peek())]
            if not available:
                break
            journal, (event, next_offset) = min(available, key=lambda pair: pair[0].arrival(pair[1][0]))
            try:
                console.received(event)
                handle_signal(engine, event)
            except RolloverPause:
                break
            journal.offset = next_offset
        wait_for_checks()
        inventory.daily(now_local())
        time.sleep(poll)


def run_session(store, notify, poll, journals):
    """One connected session. A retry never submits the uncertain order again."""
    try:
        check_legacy()
        api = auto_trade.initialize_broker_session()
        watchdog = BrokerReconnectWatchdog(float(os.getenv('H3_REENTRY_RECONNECT_TIMEOUT_SECONDS', '120')))
        api.set_event_callback(watchdog.on_event)
        rollover_pending = bool(store.pending() and store.pending().get('phase') in ROLLOVER_PHASES)
        if store.pending() and not rollover_pending:
            backup = RUNTIME / ('api_key.before_recovery_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '.sqlite')
            evidence = reconcile_filled_order(store, api, backup, RECORDS, allow_rejected=True)
            if evidence.get('rejected'):
                reason = evidence['message'] or '券商委託已終止'
                notify(f'【API_KEY｜H3／H2 跟單】原委託已確認零成交（{reason}），'
                       f'庫存 {evidence["actual"]:+d} 口與送單前一致，等待新訊號。')
            else:
                print('原委託成交與庫存已核對，未重送：' + json.dumps(evidence), flush=True)
        broker = PyramidBroker(api, auto_trade._sj, store, watchdog, records=RECORDS,
                               allow_pending=rollover_pending, close_all_months=False)
        broker.reconnect_for_signal = lambda: reconnect_broker(
            broker, auto_trade.close_broker_session, auto_trade.initialize_broker_session)
        broker.unit = api_key_units().h3
        symbol = ledger_symbol(store, auto_trade.shared.tmf_contract_code(api))
        broker.contract_code = symbol
        if not positions_initialized(store):
            # Finish any persisted H3-only rollover using its original ledger
            # before assigning the confirmed post-roll H3 quantity to the H3 leg.
            legacy_engine = MddEngine(store, broker, symbol, notify)
            legacy_rollover = AutomaticRollover(legacy_engine, RUNTIME, follow_external_rollover=True)
            plan = legacy_rollover.plan()
            if plan and plan.get('stage') != 'done':
                legacy_rollover.synchronize()
            symbol = legacy_engine.symbol
        engine = Engine(store, broker, symbol, notify)
        broker.rollover = AutomaticRollover(engine, RUNTIME, follow_external_rollover=True)
        watch(engine, journals, poll)
    finally:
        auto_trade.close_broker_session()


def supervise(store, notify, poll):
    journals = tuple(SignalJournal(path, route) for path, route in signal_sources())
    last_failure = None
    last_notice_at = None
    retry = max(1, min(60, float(os.getenv('H3_RECOVERY_RETRY_SECONDS', '5'))))
    while True:
        wait_for_checks()
        try:
            run_session(store, notify, poll, journals)
            raise RuntimeError('監控迴圈意外結束')
        except Exception as exc:
            reason = str(exc) if isinstance(exc, (TradingError, auto_trade.shared.BrokerOrderError)) else type(exc).__name__
            retry_seconds = max(60, retry) if isinstance(exc, LedgerError) else retry
            pending = bool(store.pending())
            failure = (reason, pending)
            notice_at = time.monotonic()
            if failure != last_failure or last_notice_at is None or notice_at - last_notice_at >= 300:
                store.audit('pyramid_recovering', dict(reason=reason, pending=pending, retry_seconds=retry_seconds))
                try:
                    notify('【API_KEY｜H3／H2 跟單復原中】' + reason
                           + f'；程序仍在，{retry_seconds:g}秒後重新連線核對；未確認委託不重送。')
                except Exception:
                    print('復原通知失敗，服務仍繼續重試', flush=True)
                last_failure = failure
                last_notice_at = notice_at
                print(f'H3等待核對：{reason}；{retry_seconds:g}秒後重新核對，pending={pending}', flush=True)
            time.sleep(retry_seconds)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-config', action='store_true', help='只檢查本機設定，不登入、不下單')
    args = parser.parse_args(argv)
    load_env()
    units = api_key_units()
    check_config()
    if args.check_config:
        print(f'API_KEY｜H3 固定 {units.h3} 口｜H2 固定 {units.h2} 口')
        print('API_KEY H3／H2 本機設定通過；本次未登入、未送單。', flush=True)
        return
    if not units.h2 and not units.h3:
        print('永豐1 H3／H2 皆為 0，不登入、不送單。')
        return
    from filelock import FileLock
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    RUNTIME.mkdir(parents=True, exist_ok=True)
    with FileLock(str(LOCK), timeout=0):
        check_legacy()
        store = Store(STATE_PATH)
        console = ConsoleStatus('永豐1 H3／H2')
        console.write('服務啟動，準備連線及核對；進入監控後每60秒輸出心跳。')
        notify = console.notifications(Notifications(lambda: os.getenv('DISCORD_H3_GUERRILLA_WEBHOOK_URL', ''),
                               RECORDS / 'notifications.jsonl'))
        try:
            supervise(store, notify, max(0.1, float(os.getenv('H3_REENTRY_POLL_SECONDS', '0.25'))))
        finally:
            store.db.close()


if __name__ == '__main__':
    main()
