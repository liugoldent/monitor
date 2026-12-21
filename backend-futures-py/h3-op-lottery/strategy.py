"""H3 same-day options. No broker or HTTP dependency."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import json

TZ = timezone(timedelta(hours=8))
ENTRY = 9*3600 + 50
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


def candidates(options, day, side):
    pool = {}
    for group in GROUPS:
        try:
            contracts = getattr(options, group)
        except (KeyError, AttributeError):
            continue
        for c in contracts:
            date = str(c.delivery_date).replace('/', '').replace('-', '')
            right = str(c.option_right).split('.')[-1]
            if date == day.strftime('%Y%m%d') and right == ('Call' if side == 1 else 'Put'):
                pool[c.code] = c
    return pool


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
    if not entry_allowed(bid, ask, size):
        raise ValueError('invalid book')
    return dict(code=code, side=side, qty=1, buy=str(ask), cost=str(ask*50),
                entry_bid=str(bid), entry_spread=str(ask-bid), quote_time=ts, status='open')


def simulate_sell(position, bid):
    if position['status'] != 'open' or bid <= 0:
        raise ValueError('no fill')
    return dict(position, status='closed', sell=str(bid),
                pnl=str((bid-D(position['buy']))*50))
