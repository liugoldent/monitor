"""H3 nearest-expiry options. No broker or HTTP dependency."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import json

TZ = timezone(timedelta(hours=8))
ENTRY = 9*3600
NOON = 12*3600
CAP = D('20')
MAX_ENTRY_SPREAD = D('2')
GROUPS = ('TXO', 'TX1', 'TX2', 'TX4', 'TX5', 'TXU', 'TXV', 'TXX', 'TXY', 'TXZ')


def local(t):
    if isinstance(t, str):
        t = datetime.fromisoformat(t)
    return t.astimezone(TZ) if t.tzinfo else t.replace(tzinfo=TZ)


def seconds(t):
    return t.hour*3600 + t.minute*60 + t.second + t.microsecond/1e6


def signal(path, now):
    """Reconstruct from journal so an intermediate reversal cannot be erased."""
    last = direction = None
    latest = 0
    with path.open('rb') as f:
        for line in f:
            if not line.endswith(b'\n'):
                raise ValueError('partial event')
            r = json.loads(line)
            if r.get('source') != 'h3_dual_source' or r.get('route') != 'h':
                continue
            received, observed = local(r['received_at']), local(r['observed_at'])
            side = r['direction']
            if side not in (-1, 0, 1) or observed > now or received > now:
                raise ValueError('invalid event')
            latest = received.timestamp()
            if received.date() == now.date() and direction != 0:
                if direction and direction != side:
                    # Keep scanning so the router watermark still matches after another flip.
                    direction = 0
                    continue
                if (not direction and last == -side and side
                        and received.hour == 8 and received.minute in (46, 47)):
                    direction = side
            last = side
    return direction, latest


def listed_contracts(options, group):
    # Shioaji 1.7 ContractCategory supports get() for optional groups.
    try:
        contracts = options.get(group)
        if contracts is not None:
            yield from contracts
    except Exception as exc:
        exc.add_note(f'Options group={group}')
        raise


def candidates(options, day, side):
    nearest = None
    pool = {}
    for group in GROUPS:
        for c in listed_contracts(options, group):
            raw = str(c.delivery_date).replace('/', '').replace('-', '')
            if len(raw) != 8 or not raw.isdigit():
                continue
            expiry = datetime.strptime(raw, '%Y%m%d').date()
            if expiry < day or (nearest and expiry > nearest):
                continue
            if expiry != nearest:
                nearest = expiry
                pool.clear()
            right = str(c.option_right).split('.')[-1]
            if right == ('Call' if side == 1 else 'Put'):
                pool[c.code] = c
    return nearest, pool


def entry_allowed(bid, ask, size):
    return 0 < bid <= ask <= CAP and ask - bid <= MAX_ENTRY_SPREAD and size >= 1


def select(strikes, quotes, side, spot, now):
    eligible = []
    for code, strike in strikes.items():
        if code not in quotes or (strike-spot)*side <= 0:
            continue
        ts, bid, ask, size = quotes[code]
        if 0 <= now-ts <= 3 and entry_allowed(bid, ask, size):
            eligible.append((abs(strike-spot), ask-bid, -ask, code))
    return min(eligible)[-1] if eligible else None


def simulate_buy(code, book, side):
    ts, bid, ask, size = book
    if not code or type(side) is not int or side not in (-1, 1) or not entry_allowed(bid, ask, size):
        raise ValueError('invalid book or contract')
    return dict(code=code, side=side, qty=1, long_qty=1, buy=str(ask), cost=str(ask*50),
                entry_bid=str(bid), entry_spread=str(ask-bid), quote_time=ts, status='open')


class PositionError(ValueError):
    """The paper ledger cannot confirm one matching long contract."""


def require_long(position, code, side):
    # side identifies Call/Put. Both must have one *long* contract available.
    if (not isinstance(position, dict) or position.get('status') != 'open'
            or not code or position.get('code') != code
            or type(side) is not int or side not in (-1, 1)
            or type(position.get('side')) is not int or position['side'] != side
            or any(type(position.get(k)) is not int or position[k] != 1
                   for k in ('qty', 'long_qty'))
            or 'sell' in position):
        raise PositionError('無可平倉的同合約買方部位')


def simulate_sell(position, bid, *, code, side):
    require_long(position, code, side)
    if bid <= 0:
        raise ValueError('no fill')
    pnl = (bid-D(position['buy']))*50
    position.update(status='closed', long_qty=0, sell=str(bid), pnl=str(pnl))
    return position
