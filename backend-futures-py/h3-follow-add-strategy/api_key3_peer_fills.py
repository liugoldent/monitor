"""Read confirmed fills from the two existing live strategy ledgers."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time

from strategy import number

BACKEND = Path(__file__).resolve().parents[1]
API_KEY_LEDGER = BACKEND / 'h3-follow-add-strategy/runtime/api_key.sqlite'
API_KEY2_LEDGER = BACKEND / 'h3-profit-protection-strategy/runtime/live/api_key2.live.sqlite'
PEER_WAIT_SECONDS = 1


def confirmed_fill(path, source, key, direction, signal_at, contract, max_age):
    api_key = source == 'api_key_fill'
    event = 'api_key_net_confirmed' if api_key else 'protection_confirmed'
    earliest = datetime.fromtimestamp(signal_at, timezone.utc).isoformat()
    side = 'buy' if direction == 1 else 'sell' if direction == -1 else None
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=.05)) as db:
            db.execute('BEGIN')
            row = db.execute('SELECT payload FROM shioaji_order_state WHERE id=1').fetchone()
            if row is None:
                return None
            resolved = json.loads(row[0]).get('last_resolved') or {}
            quantity = resolved.get('quantity')
            if (resolved.get('intent_id') != key or resolved.get('contract_code') != contract
                    or resolved.get('status') != 'filled' or not resolved.get('trade_id')
                    or type(quantity) is not int or quantity <= 0
                    or resolved.get('filled_quantity') != quantity
                    or resolved.get('actual_position') != resolved.get('target_position')
                    or (side is not None and resolved.get('side') != side)):
                return None
            rows = db.execute('SELECT at,detail,event FROM audit WHERE event IN (?, ?) AND at>=? ORDER BY id DESC',
                              (event, 'api_key_net_confirmed', earliest))
            for logged_at, detail, kind in rows:
                net = kind == 'api_key_net_confirmed'
                record = json.loads(detail)
                order = record if net else record['payload']
                if (order.get('trigger') != key or order.get('quantity') != quantity
                        or order.get('side') != resolved['side']
                        or order.get('previous') != resolved.get('previous_position')
                        or order.get('target') != resolved.get('target_position')):
                    continue
                price = number(record.get('broker_fill_price' if net else 'confirmed_price'), positive=True)
                confirmed = datetime.fromisoformat(logged_at)
                if confirmed.tzinfo is None:
                    return None
                quoted, captured = confirmed.timestamp(), time.time()
                if signal_at <= quoted <= signal_at + max_age and 0 <= captured - quoted <= max_age:
                    return contract, price, quoted, captured, source
                return None
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return None


def peer_fill_quote(key, direction, signal_at, contract, max_age):
    if not key.startswith(('h2-dual:', 'h3-dual:')):
        return None
    sources = [(API_KEY_LEDGER, 'api_key_fill')]
    if key.startswith('h3-dual:'):
        sources.append((API_KEY2_LEDGER, 'api_key2_fill'))
    deadline = time.monotonic() + PEER_WAIT_SECONDS
    while True:
        for path, source in sources:
            quote = confirmed_fill(path, source, key, direction, signal_at, contract, max_age)
            if quote is not None:
                return quote
        remaining = min(deadline - time.monotonic(), signal_at + max_age - time.time())
        if remaining <= 0:
            return None
        time.sleep(min(.1, remaining))
