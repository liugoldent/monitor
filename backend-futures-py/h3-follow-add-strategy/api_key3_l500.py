"""Follow raw L500 reversals with an independent, durable quote-based curve."""
import csv
from dataclasses import dataclass
from datetime import datetime
import math
import time

from api_key3_history import PreviousBarPending, TAIPEI, stamp
from api_key3_replay import SnapshotUnavailable
from l_simulation import EntryStats, HEADER, POINT_VALUE, _since
from order_units import api_key3_units
from runtime import RolloverPause


def entry_block(path, now):
    """Check the last two one-minute samples, independent of the paper signal."""
    try:
        with path.open('rb') as stream:
            header = next(csv.reader([stream.readline().decode('utf-8-sig')]))
            start = stream.tell()
            end = stream.seek(0, 2)
            offset = max(start, end - 4096)
            stream.seek(offset)
            if offset > start:
                stream.readline()
            tail = stream.read()
        if not tail.endswith(b'\n'):
            return '籌碼資料尚未寫完'
        rows = list(csv.reader(tail.decode('utf-8').splitlines()[-2:], strict=True))
        samples = []
        for fields in rows:
            if len(fields) != len(header):
                return '籌碼欄位不完整'
            row = dict(zip(header, fields))
            values = tuple(float(row[k]) for k in ('mtx_bvav', 'tx_bvav', 'mtx_tbta'))
            if not all(map(math.isfinite, values)):
                return '籌碼數值無效'
            samples.append((stamp(row['time']), values))
        (previous, old), (latest, current) = samples
    except (OSError, ValueError, KeyError, OverflowError, StopIteration, csv.Error):
        return '無法核對最近兩筆籌碼'
    # The monitor samples once per minute. Allow 15 seconds of scheduling jitter.
    if not (0 <= now - latest <= 75 and 0 < latest - previous <= 75):
        return '籌碼過期、缺漏或時間異常'
    if old == current:
        return '游擊、坦克、砲灰三項均未變動'
    return None


def paper_seed(path):
    stats = EntryStats(500)
    direction = entry = at = previous = 0
    with path.open(encoding='utf-8-sig', newline='') as stream:
        if stream.readline().strip() != HEADER:
            raise ValueError('L500 header')
        for ts, action, side, raw_price, pnl, qty in csv.reader(stream):
            price, current = int(raw_price), stamp(ts)
            if price <= 0 or qty != '1' or side not in ('bull', 'bear'):
                raise ValueError('L500 row')
            sign = 1 if side == 'bull' else -1
            if direction:
                if (action != 'exiting' or sign != direction or current <= at
                        or int(pnl) != (price - entry) * direction * POINT_VALUE):
                    raise ValueError('L500 exit')
                stats.close(int(pnl))
                previous = direction
                direction = 0
            else:
                # Older history includes overnight gaps between exit and re-entry.
                if (action != 'enter' or pnl or current < at or
                        (current == at and (price != entry or sign != -previous))):
                    raise ValueError('L500 entry')
                direction = sign
            entry, at = price, current
    if not direction:
        raise ValueError('L500 incomplete')
    return at, direction, entry, stats


def latest_curve(path, db=None):
    if db is not None and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='api_key3_l500_curve'").fetchone():
        row = db.execute('SELECT at,direction,price,losses,drawdown,following FROM api_key3_l500_curve '
                         'ORDER BY at DESC LIMIT 1').fetchone()
        if row:
            at, direction, entry, losses, drawdown, following = row
            return at, direction, entry, EntryStats(500, losses, drawdown, bool(following),
                                                   '持續跟單' if following else '等待下單')
    # A paper fill at minute T came from a signal before T. Include samples at T.
    at, direction, entry, stats = paper_seed(path)
    return at - 1, direction, entry, stats


def read_target(path, db=None):
    at, direction, _, stats = latest_curve(path, db)
    return at, direction if stats.following else 0, stats


@dataclass(frozen=True)
class L500Notice:
    losses: int
    drawdown: int
    following: bool
    warning: str = ''


class L500Feed:
    def __init__(self, path, db=None):
        self.path = path
        self.chips = path.with_name('mxf_value.csv')
        self.db = db
        self.done = self.error = None
        self.scanned = 0

    def version(self):
        stat = self.chips.stat()
        return stat.st_mtime_ns, stat.st_size

    def notice(self):
        try:
            _, direction, stats = read_target(self.path, self.db)
            return L500Notice(stats.losses, stats.drawdown // POINT_VALUE, bool(direction))
        except (OSError, ValueError, KeyError, OverflowError, csv.Error):
            return None

    def poll(self, engine):
        if not api_key3_units().l500:
            return
        self.db = engine.store.db
        try:
            version = self.version()
            if version == self.done:
                return
            decision = self.observe(engine, version)
        except (OSError, ValueError, KeyError, OverflowError, csv.Error,
                PreviousBarPending, SnapshotUnavailable) as exc:
            if self.error != type(exc):
                engine.notify(f'【API_KEY3】L500 資料或行情無法核對，暫停 L500｜{type(exc).__name__}')
                self.error = type(exc)
            return
        self.error = None
        self.done = version
        if decision:
            at, direction, stats, fresh = decision
            try:
                self.submit(engine, version, at, direction, stats, fresh)
            except RolloverPause as exc:
                engine.notify(f'【API_KEY3】L500 交易中斷，請核對帳本與庫存｜{exc}')
                raise

    def observe(self, engine, version):
        cursor, previous, entry, stats = latest_curve(self.path, self.db)
        cursor = max(cursor, self.scanned)
        start = datetime.fromtimestamp(cursor, TAIPEI).strftime('%Y-%m-%d %H:%M:%S')
        rows = list(_since(self.chips, 'time', start))
        decision = None
        for index, row in enumerate(rows):
            at = stamp(row['time'])
            if at <= cursor:
                continue
            try:
                value = float(row['mtx_bvav'])
            except ValueError:
                continue
            if not math.isfinite(value):
                continue
            # From an established side only a strict opposite crossing reverses.
            direction = 1 if value > 500 else -1 if value < -500 else 0
            if not direction or direction == previous:
                continue
            now = time.time()
            if at > now:
                raise ValueError('future L500 sample')
            fresh = at >= engine.started_at and now - at <= 30 and index == len(rows) - 1
            contract, price, quoted, captured, source = self.quote(engine, at, direction, fresh)
            if self.version() != version:
                raise RolloverPause('L500 資料已更新')
            price = int(price)
            stats.close((price - entry) * previous * POINT_VALUE)
            with self.db:
                self.db.execute('CREATE TABLE IF NOT EXISTS api_key3_l500_curve ('
                                'at REAL PRIMARY KEY, direction INTEGER, price INTEGER, losses INTEGER, '
                                'drawdown INTEGER, following INTEGER, contract TEXT, quote_at REAL, '
                                'captured_at REAL, source TEXT, guerrilla REAL)')
                self.db.execute('INSERT INTO api_key3_l500_curve VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                                (at, direction, price, stats.losses, stats.drawdown, stats.following,
                                 contract, quoted, captured, source, value))
            cursor, previous, entry = at, direction, price
            decision = at, direction, stats, fresh
        if rows:
            # Recheck the tail on append, but never repeat a persisted reversal.
            self.scanned = min(stamp(rows[-1]['time']), time.time()) - 1
        return decision

    @staticmethod
    def quote(engine, at, direction, fresh):
        if fresh:
            key = f'l500:raw:{int(at)}'
            try:
                quote = engine.live_quote(key, direction, at)
            except SnapshotUnavailable:
                captured = time.time()
                quoted, price = engine.history.market.latest_closed(captured)
                quote = 'MXF1!', price, quoted, captured, 'tradingview_1m'
        else:
            # Historical catch-up never queries today's price or submits orders.
            price = engine.history.market.at(at)
            quote = 'MXF1!', price, at // 60 * 60, time.time(), 'history_1m'
        contract, price, quoted, captured, source = quote
        if price <= 0 or price != int(price):
            raise ValueError('invalid L500 quote')
        bar = source == 'tradingview_1m'
        if fresh and (contract != ('MXF1!' if bar else engine.symbol)
                      or not at <= captured <= time.time()
                      or not 0 <= captured - quoted <= (75 if bar else 10)):
            raise ValueError('invalid L500 quote time or contract')
        return quote

    def submit(self, engine, version, received, direction, stats, fresh):
        target = direction * api_key3_units().l500 if stats.following else 0
        held = engine.strategy_positions().l500
        if held == target:
            return
        if not fresh or not 0 <= time.time() - received <= 30:
            engine.notify(f'【API_KEY3】L500 舊訊號不補單，目標 {target:+d} 口與帳本不同，請核對')
            return
        key = f'l500:raw:{int(received)}'
        chips = self.chips
        points = stats.drawdown // POINT_VALUE
        warning = ''
        if target:
            reason = entry_block(chips, time.time())
            if reason:
                if not held:
                    with engine.store.db:
                        inserted = engine.store.db.execute(
                            'INSERT OR IGNORE INTO signals VALUES (?,?,?,?)',
                            (key, direction, received, 'blocked')).rowcount
                    if inserted:
                        engine.notify(f'【API_KEY3】L500 本次不進場｜{reason}｜連輸 {stats.losses} 筆｜回撤 {points:,} 點')
                    return
                target = 0
                warning = f'{reason}，只平倉不反手'

        def preflight():
            if not 0 <= time.time() - received <= 30 or version != self.version():
                raise RolloverPause('L500 訊號過期或已更新')
            if target and entry_block(chips, time.time()):
                raise RolloverPause('L500 送單前籌碼狀態改變，重新核對')

        notice = L500Notice(stats.losses, points, bool(direction), warning)
        engine.follow_l500(key, target, received, preflight, notice)
