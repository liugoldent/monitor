"""Quote-only Shioaji adapter and one-shot daily paper service."""
import json
import os
import time
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path
from threading import Lock
from urllib.parse import urlparse
from txo_calendar import EXPIRIES

from strategy import (TZ, ENTRY, NOON, CAP, candidates, local, seconds, select, signal,
                      simulate_buy, simulate_sell, require_long, PositionError, MAX_ENTRY_SPREAD)

STATE = Path('/state')
SIGNALS = Path('/signals')
MAX_SUBSCRIPTIONS = 49  # lifetime attempts, including the TMF reference
MAX_BOOKS = MAX_SUBSCRIPTIONS - 1
NOTICE_END = 9*3600 + 5*60
CALENDAR_YEARS = {d.year for d in EXPIRIES}


def now():
    return datetime.now(TZ)


def read_signal():
    health = json.loads((SIGNALS/'h3_signal_health.json').read_text('utf8'))
    stamp = now()
    if not 0 <= (stamp-local(health['checked_at'])).total_seconds() < 5 or health['errors']:
        raise ValueError('router unhealthy')
    side, latest = signal(SIGNALS/'h3_signal_events.jsonl', stamp)
    if latest != (health['last_signal'] or {}).get('at', 0):
        raise ValueError('router changing')
    return side


def save(path, obj):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding='utf8')
    tmp.replace(path)


def verify_position(day, pos, code, side):
    require_long(pos, code, side)
    try:
        saved = json.loads((STATE/f'{day}.json').read_text('utf8'))
    except (OSError, ValueError) as exc:
        raise PositionError('無法讀取當日模擬持倉') from exc
    require_long(saved, code, side)
    for key in ('entered', 'strike', 'buy', 'cost', 'quote_time'):
        if pos.get(key) is None or saved.get(key) != pos[key]:
            raise PositionError('當日模擬持倉與進場紀錄不符')


def record(day, state, text=None):
    state = dict(state, updated=now().isoformat())
    save(STATE/f'{day}.json', state)
    with (STATE/'events.jsonl').open('a', encoding='utf8') as f:
        f.write(json.dumps(state, ensure_ascii=False)+'\n')
    if text:
        notify(day, text)


def notify(day, text):
    message = f'【H3 結算日・純模擬】{day} {now():%H:%M:%S} {text}'
    print(message)
    save(STATE/f'notify-{time.time_ns()}.json', {'content': message, 'allowed_mentions': {'parse': []}})


def notify_worker(url):
    import requests
    while True:
        for path in sorted(STATE.glob('notify-*.json')):
            try:
                response = requests.post(url, json=json.loads(path.read_text('utf8')),
                                         timeout=5, allow_redirects=False)
                if response.status_code in (200, 204):
                    path.unlink()
                else:
                    print('Discord HTTP', response.status_code)
                    break
            except Exception as exc:
                print('Discord', type(exc).__name__)
                break
        time.sleep(5)


class Feed:
    def __init__(self):
        self.lock = Lock()
        self.spot = None
        self.books = {}
        self.subs = {}
        self.api = None
        self.count = 0

    def tick(self, exchange, tick):
        if not tick.simtrade and float(tick.close) > 0:
            ts = local(tick.datetime).timestamp()
            with self.lock:
                if not self.spot or ts >= self.spot[0]:
                    self.spot = (ts, D(str(tick.close)))

    def book(self, exchange, b):
        if b.simtrade:
            return
        ts = local(b.datetime).timestamp()
        bid = D(str(b.bid_price[0])) if b.bid_price and b.bid_volume[0] else D(0)
        ask = D(str(b.ask_price[0])) if b.ask_price else D(0)
        with self.lock:
            if ts >= self.books.get(b.code, (0,))[0]:
                self.books[b.code] = (ts, bid, ask, b.ask_volume[0] if b.ask_volume else 0)

    def snapshot_local(self):
        with self.lock:
            return self.spot, self.books.copy()

    def add(self, c, kind):
        if self.count >= MAX_SUBSCRIPTIONS or c.code in self.subs:
            raise RuntimeError('subscription guard')
        self.count += 1
        self.api.subscribe(c, quote_type=kind, version=self.version)
        self.subs[c.code] = (c, kind)

    def connect(self, day, side):
        if day not in EXPIRIES or side not in (-1, 1):
            return {}
        import shioaji as sj
        self.api = sj.Shioaji(simulation=False)
        self.api.login(os.environ['API_KEY3'], os.environ['SECRET_KEY3'], subscribe_trade=False)
        self.version = sj.QuoteVersion.v1
        # Leave a spare connection for the existing services.
        if not 1 <= self.api.usage().connections < 5:
            raise RuntimeError('shared connections full')
        opt = self.api.Contracts.Options
        contracts = candidates(opt, day, side)
        strikes = {k: D(str(c.strike_price)) for k,c in contracts.items()}
        if not strikes:
            return {}
        self.api.set_on_tick_fop_v1_callback(self.tick)
        self.api.set_on_bidask_fop_v1_callback(self.book)
        self.add(self.api.Contracts.Futures.TMF.TMFR1, sj.QuoteType.Tick)
        deadline = time.monotonic()+15
        while time.monotonic() < deadline:
            spot, _ = self.snapshot_local()
            if spot and 0 <= time.time()-spot[0] <= 5:
                break
            time.sleep(.2)
        else:
            raise TimeoutError('TMF')
        ordered = sorted(strikes, key=lambda k: abs(strikes[k]-spot[1]))
        codes = [k for k in ordered if (strikes[k]-spot[1])*side > 0][:MAX_BOOKS]
        if not codes:
            raise ValueError('no OTM')
        for code in codes:
            self.add(contracts[code], sj.QuoteType.BidAsk)
            time.sleep(.1)
        return {k: strikes[k] for k in codes}

    def prune(self, keep=None):
        for code, (c, kind) in list(self.subs.items()):
            if code != keep:
                try:
                    self.api.unsubscribe(c, quote_type=kind, version=self.version)
                except Exception as exc:
                    print('unsubscribe', type(exc).__name__)
                del self.subs[code]

    def close(self):
        if self.api is not None:
            self.prune()
            self.api.logout()


def run_day(day, side, feed):
    def skip(why):
        record(day, dict(status='skip', reason=why), why+'，本日不再進場。')

    strikes = feed.connect(day, side)
    if not strikes:
        record(day, dict(status='no_expiry'))
        return
    record(day, dict(status='watch', side=side), f'H3 轉{"多" if side==1 else "空"}，只看 {"Call" if side==1 else "Put"}，監看 {len(strikes)} 檔，09:00:50 選離現價最近的合格價外合約。')
    while seconds(now()) < ENTRY-12:
        time.sleep(.1)
    if seconds(now()) < ENTRY-1:
        if read_signal() != side:
            return skip('進場前已反向或轉平')
    while seconds(now()) < ENTRY:
        time.sleep(.1)
    if read_signal() != side:
        return skip('進場前已反向或轉平')
    stamp = now()
    if stamp.date()!=day or not ENTRY <= seconds(stamp) < ENTRY+1:
        return skip('錯過時間')
    spot, books = feed.snapshot_local()
    if not spot or not 0 <= stamp.timestamp()-spot[0] <= 5:
        return skip('微台行情過期')
    code = select(strikes, books, side, spot[1], stamp.timestamp())
    if not code:
        return skip(f'沒有符合委賣 ≤ {CAP} 點且價差 ≤ {MAX_ENTRY_SPREAD} 點的有效價外報價')
    pos = simulate_buy(code, books[code], side)
    pos.update(strike=str(strikes[code]), reference=str(spot[1]), entered=stamp.isoformat())
    record(day, pos, f'模擬買進 {"Call" if side==1 else "Put"} {code} 一口，履約價 {strikes[code]}，'
           f'委買 {pos["entry_bid"]} 點，委賣 {pos["buy"]} 點，價差 {pos["entry_spread"]} 點，權利金 {pos["cost"]} 元。')
    feed.prune(code)
    reason = None
    while True:
        stamp = now()
        if stamp.date()!=day or seconds(stamp)>=48600:
            verify_position(day, pos, code, side)
            record(day, dict(pos,status='unpriced'), f'{code} 無有效出場報價，待核對結算，未計損益。')
            return
        if not reason:
            if seconds(stamp)>=NOON:
                reason = '中午定時'
            else:
                try:
                    if read_signal()!=side:
                        reason = 'H3 反向或轉平'
                except (OSError, ValueError, KeyError, TypeError):
                    if not pos.get('stale'):
                        verify_position(day, pos, code, side)
                        pos['stale'] = True
                        record(day, pos, 'H3 資料暫時異常，仍監看部位。')
            if reason:
                verify_position(day, pos, code, side)
                pos.update(reason=reason, triggered=stamp.isoformat())
                record(day,pos)
        if reason:
            book = feed.snapshot_local()[1].get(code)
            if book and 0 <= time.time()-book[0] <= 3 and book[1]>0:
                verify_position(day, pos, code, side)
                closed = simulate_sell(pos, book[1], code=code, side=side)
                record(day,closed,f'{reason} 模擬賣出平倉 {code}，委買 {book[1]} 點，毛損益 {closed["pnl"]} 元。當日結束。')
                return
            if not pos.get('pending'):
                verify_position(day, pos, code, side)
                pos['pending'] = True
                record(day,pos,f'{reason}，{code} 暫無有效委買，等待新報價。')
        time.sleep(.25)


def report_idle(day):
    if day.year not in CALENDAR_YEARS:
        reason = '結算日曆尚未涵蓋今年，無法確認結算日'
    elif day not in EXPIRIES:
        reason = '今日非臺指選擇權結算日'
    else:
        try:
            side = read_signal()
        except (OSError, ValueError, KeyError, TypeError):
            reason = 'H3 資料異常，無法確認開盤訊號'
        else:
            if side is None:
                reason = '今日為結算日，H3 開盤策略未觸發'
            elif side == 0:
                reason = 'H3 開盤後已反向或轉平'
            else:
                reason = '有 H3 開盤訊號，但已錯過進場時間'
    record(day, dict(status='idle', reason=reason), f'OP-Lottery 今日未進場。{reason}。')


def step(stamp):
    day = stamp.date()
    path = STATE/f'{day}.json'
    clock = seconds(stamp)
    if ENTRY <= clock < NOTICE_END:
        if day.weekday() < 5 and not path.exists():
            report_idle(day)
        return
    if day not in EXPIRIES or not 31680 <= clock < ENTRY or path.exists():
        return
    side = read_signal()
    if not side:
        if side == 0:
            record(day,dict(status='cancelled'),'開盤後已反向或轉平，取消當日交易。')
        return
    # Durable daily login reservation, even on failure or restart.
    with path.open('x') as f:
        json.dump({'status':'reserved'}, f)
    feed = Feed()
    try:
        run_day(day,side,feed)
    except PositionError as exc:
        # Never replace a closed or conflicting ledger with stale in-memory state.
        try:
            with path.open('x', encoding='utf8') as f:
                json.dump({'status': 'blocked'}, f)
        except FileExistsError:
            pass
        notify(day, f'平倉保護：{exc}，未模擬賣出，請核對持倉。')
    except Exception as exc:
        prior = json.loads(path.read_text())
        cause = '共用連線已滿' if str(exc)=='shared connections full' else type(exc).__name__
        record(day,dict(prior,status='interrupted',previous=prior['status']),
               f'行情或訊號中斷 {cause}，停止模擬，不重登。')
    finally:
        feed.close()


def main():
    from filelock import FileLock
    from threading import Thread
    url = os.environ['DISCORD_OP_LOTTERY_WEBHOOK_URL']
    u = urlparse(url)
    if u.scheme!='https' or u.hostname not in ('discord.com','discordapp.com','canary.discord.com','ptb.discord.com') or not u.path.startswith('/api/webhooks/'):
        raise ValueError('invalid notification target')
    with FileLock(str(STATE/'paper.lock'),timeout=0):
        Thread(target=notify_worker,args=(url,),daemon=True).start()
        today = now().date()
        upcoming = min((d for d in EXPIRIES if d >= today), default=None)
        print(f'H3 paper only | API_KEY3 | H3 side only | max subscriptions={MAX_SUBSCRIPTIONS}'
              f' | max entry spread={MAX_ENTRY_SPREAD}'
              f' | pre-login TXO calendar | next={upcoming} | last={max(EXPIRIES)}')
        for path in sorted(STATE.glob('20??-??-??.json')):
            old=json.loads(path.read_text())
            if old['status'] in ('open','watch','reserved'):
                record(path.stem,dict(old,status='interrupted',previous=old['status']),
                       '模擬曾中斷，當日不重登、不補單，未結部位需另核對。')
        last_error = 0
        while True:
            try:
                step(now())
            except Exception as exc:
                if time.time()-last_error>60:
                    print('loop',type(exc).__name__)
                    last_error=time.time()
            time.sleep(.5)


if __name__ == '__main__':
    main()
