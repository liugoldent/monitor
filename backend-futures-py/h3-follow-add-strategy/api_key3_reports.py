"""Read-only projection of confirmed API_KEY3 events. CSVs are never order inputs."""
import csv
from datetime import datetime
from decimal import Decimal
import json
import time

from api_key3_history import TAIPEI

LEGS = ('h2', 'h3', 'l500')
FIELDS = ('audit_id', 'confirmed_at', 'strategy', 'trigger', 'contract', 'action', 'side',
          'quantity', 'price', 'price_source', 'entry_at', 'entry_price', 'entry_source',
          'gross_pnl_twd', 'position_after', 'broker_before', 'broker_after',
          'broker_avg_price', 'trade_id', 'last_fill_at')
POINT_VALUE = 10


def fill_metadata(result, trigger):
    """Optional audit evidence for recovery and rollover; never gate a confirmation."""
    try:
        from trade_records import entry_record
        from mdd_sizing import average_fill
        entry = entry_record(result, trigger, '')
        return dict(trade_id=entry['trade_id'], last_fill_at=entry['last_fill_time'],
                    broker_fill_price=average_fill(entry))
    except Exception:
        return {}


def position(size):
    return f'{"多" if size > 0 else "空"} {abs(size)} 口' if size else '0 口'


def price(value):
    if value in (None, ''):
        return None
    n = Decimal(str(value))
    return n if n.is_finite() and n > 0 else None


def replay(db):
    """Replay in commit order. Pair an exit only with a known matching open leg."""
    quotes = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='api_key3_signal_quotes'").fetchone():
        quotes = {key: (code, px) for key, code, px in db.execute(
            'SELECT signal_id,contract,price FROM api_key3_signal_quotes')}
    rows = {leg: [] for leg in LEGS}
    opened = {}
    rolling = {}
    for index, at, event, raw in db.execute(
            "SELECT id,at,event,detail FROM audit WHERE event IN "
            "('api_key_net_confirmed','pyramid_order_reconciled',"
            "'pyramid_auto_rollover_leg_confirmed','pyramid_auto_rollover_done') ORDER BY id"):
        data = json.loads(raw)
        payload = data.get('pending', data.get('payload', data))
        if event == 'pyramid_auto_rollover_done':
            # With zero net inventory there is no old/new broker trade.
            if not data.get('quantity'):
                opened.clear()
            continue
        key = payload['trigger']
        contract, quote = quotes.get(key, ('', None))
        contract = data.get('contract') or payload.get('contract_code') or contract
        if event == 'pyramid_auto_rollover_leg_confirmed':
            if payload['phase'] == 'roll_close':
                rolling = {leg: entry[0] for leg, entry in opened.items()}
                before, after = rolling, {}
            else:
                before, after = {}, rolling
        elif payload.get('api_key3_signal'):
            before, after = payload['positions_before'], payload['positions_after']
        else:
            continue
        when = datetime.fromisoformat(at).astimezone(TAIPEI).isoformat(timespec='milliseconds')
        previous, target = payload['previous'], payload['target']
        fill = price(data.get('broker_fill_price')) if previous != target else None
        px = fill if previous != target else price(quote)
        source = 'broker_avg' if fill else 'signal_quote' if px else 'missing'
        if previous != sum(before.values()):
            # Inventory reconciliation is not evidence of a fill on each strategy.
            px, source = None, 'inventory_mismatch'
        for leg in LEGS:
            old, new = before.get(leg, 0), after.get(leg, 0)
            if old != opened.get(leg, (0,))[0]:
                opened.pop(leg, None)
                if old:
                    opened[leg] = (old, '', None, 'unknown_open', contract)
            if old == new:
                continue
            common = dict(audit_id=index, confirmed_at=when, strategy=leg.upper(), trigger=key,
                          contract=contract, broker_before=previous, broker_after=target,
                          broker_avg_price=fill, trade_id=data.get('trade_id', ''),
                          last_fill_at=data.get('last_fill_at', ''), price=px, price_source=source)
            if old:
                _, start, cost, origin, code = opened.pop(leg)
                pnl = None
                if cost is not None and px is not None and not (code and contract and code != contract):
                    pnl = (px - cost) * old * POINT_VALUE
                rows[leg].append(dict(common, action='exit', side='long' if old > 0 else 'short',
                                      quantity=abs(old), position_after=0, entry_at=start,
                                      entry_price=cost, entry_source=origin, gross_pnl_twd=pnl))
            if new:
                opened[leg] = new, when, px, source, contract
                rows[leg].append(dict(common, action='enter', side='long' if new > 0 else 'short',
                                      quantity=abs(new), position_after=new, entry_at=when,
                                      entry_price=px, entry_source=source))
    return rows


def export(rows, folder):
    folder.mkdir(parents=True, exist_ok=True)
    for leg, trades in rows.items():
        dest = folder / f'{leg}_trade.csv'
        tmp = dest.with_suffix('.csv.tmp')
        with tmp.open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(trades)
        tmp.replace(dest)


class TradeReports:
    def __init__(self, db, folder):
        self.db, self.folder = db, folder
        self.retry_at = None
        self.version = None
        self.next_check = 0

    def refresh(self, trigger=None):
        # An unavailable CSV (e.g. open in Excel) must never change order handling.
        rows = {}
        try:
            version = self.db.execute('SELECT max(id) FROM audit').fetchone()[0]
            if not trigger and version == self.version and not self.retry_at:
                return []
            rows = replay(self.db)
            export(rows, self.folder)
            self.version, self.retry_at = version, None
        except Exception as exc:
            self.retry_at = time.monotonic() + 30
            print(f'API_KEY3 策略報表寫入失敗，30 秒後重試｜{type(exc).__name__}', flush=True)
        return [row for trades in rows.values() for row in trades if row['trigger'] == trigger]

    def poll(self):
        now = time.monotonic()
        if now >= (self.retry_at or self.next_check):
            self.next_check = now + 30
            self.refresh()
