"""Single-contract shadow curves for API_KEY3. This module never uses a broker."""
from __future__ import annotations

import csv
import hashlib
import io
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import os

from runtime import LedgerError
from strategy import number

TAIPEI = timezone(timedelta(hours=8))


def stamp(value):
    value = datetime.fromisoformat(value.replace('/', '-'))
    return (value if value.tzinfo else value.replace(tzinfo=TAIPEI)).timestamp()


@dataclass(frozen=True)
class Curve:
    equity: str = '0'
    peak: str = '0'
    losses: int = 0
    large_loss: bool = False
    longest_streak: int = 0
    drawdown_750_at: float | None = None
    direction: int = 0
    entry: str | None = None
    at: float = 0
    closed: int = 0
    max_drawdown: str | None = None

    @property
    def drawdown(self):
        return number(self.peak) - number(self.equity)

    def close(self, price, at):
        if not self.direction or self.entry is None:
            raise ValueError('虛擬持倉缺少進場價')
        pnl = (price - number(self.entry)) * self.direction
        equity = number(self.equity) + pnl
        peak = max(number(self.peak), equity)
        drawdown = peak - equity
        max_drawdown = max(drawdown, number(self.max_drawdown or '0'))
        losses = self.losses + 1 if pnl < 0 else 0
        return replace(self, equity=str(equity), peak=str(peak),
                       max_drawdown=str(max_drawdown), losses=losses,
                       large_loss=bool(drawdown and (self.large_loss or pnl <= -1000)),
                       longest_streak=max(self.longest_streak, losses) if drawdown else 0,
                       drawdown_750_at=(self.drawdown_750_at if self.drawdown_750_at is not None
                                        else at if drawdown >= 750 else None) if drawdown else None,
                       direction=0, entry=None, at=at, closed=self.closed + 1)

    def enter(self, direction, price, at):
        if self.direction or direction not in (-1, 1) or at < self.at:
            raise ValueError('歷史進場順序或方向無效')
        return replace(self, direction=direction, entry=str(price), at=at)

    def signal(self, direction, price, at, *, entry_price=None):
        if at < self.at:
            raise ValueError('訊號時間早於前一筆虛擬成交')
        if direction == self.direction:
            return replace(self, at=at)
        curve = self.close(price, at) if self.direction else replace(self, at=at)
        return curve.enter(direction, price if entry_price is None else entry_price, at) if direction else curve


@contextmanager
def history_rows(path):
    try:
        with path.open(encoding='utf-8-sig', newline='') as handle:
            yield csv.DictReader(handle, strict=True)
    except (OSError, csv.Error, ValueError, KeyError, TypeError) as exc:
        raise LedgerError(f'{path.name} 歷史無法回溯：{exc}') from exc


def tradingview_events(path, cutoff):
    """TradingView export repeats P&L on entries; pair by trade number and price."""
    position, open_id, last_at = 0, None, 0
    with history_rows(path) as rows:
        for row in rows:
            kind = row['類型']
            if not kind and row['交易No'] == '0':
                continue
            action, side = kind.split(' ')
            direction = {'Long': 1, 'Short': -1}[side]
            at = stamp(f"{row['日期']} {row['時間']}")
            if at > cutoff:
                break
            price = number(row['價格'], positive=True)
            if at < last_at or number(row['數量']) != 1:
                raise ValueError('H2 匯出時間或口數無效')
            if action == 'Entry' and not position:
                position, open_id = direction, row['No']
            elif action == 'Exit' and open_id == row['No'] and direction == position:
                position, open_id = 0, None
            else:
                raise ValueError('匯出交易無法配對')
            last_at = at
            yield at, position, price


def local_trade_events(path, cutoff):
    position, last_at = 0, 0
    with history_rows(path) as rows:
        for row in rows:
            at = stamp(row['timestamp'])
            if at > cutoff:
                break
            price = number(row['price'], positive=True)
            direction = {'bull': 1, 'bear': -1}[row['side']]
            if at < last_at or number(row['quantity'], positive=True) % 1:
                raise ValueError('H3 歷史時間或口數無效')
            if row['action'] == 'enter' and not position:
                position = direction
            elif row['action'] == 'exiting' and position == direction:
                position = 0
            else:
                raise ValueError('H3 交易無法配對')
            last_at = at
            yield at, position, price


def curve_from_events(events):
    curve = Curve()
    for at, direction, price in events:
        curve = curve.signal(direction, price, at)
    if not curve.closed:
        raise LedgerError('缺少已平倉歷史')
    return curve


def h2_history(path, cutoff):
    return curve_from_events(tradingview_events(path, cutoff))


def h3_history(path, cutoff):
    return curve_from_events(local_trade_events(path, cutoff))


class PreviousBarPending(LedgerError):
    """The preceding minute's closing price is missing from the webhook file."""


class MarketPrices:
    """Index MXF1! closes by the minute they cover, including late webhooks."""

    def __init__(self, path):
        self.path = path
        self.bars = {}
        self.closed_bars = {}
        self.offset, self.identity = 0, None
        self.header = None
        self._seen = hashlib.sha256()
        self._length = self._archived = 0

    def _resume(self, handle):
        # A regular append still costs one seek. On rotation authenticate the
        # entire already-consumed logical prefix before accepting a new offset.
        from market_archive import archived_parts

        header = handle.readline()
        handle.seek(0)
        if self.header is None:
            self.header = next(csv.reader([header.decode('utf-8-sig')]))
            self._seen.update(header)
            self._length = len(header)

        if self._length < len(header):
            raise LedgerError('行情表頭不符，請核對歷史來源')
        remaining = self._length - len(header)
        expected = self._seen.digest()
        check = hashlib.sha256(header)
        archived = 0
        for part in archived_parts(self.path, handle):
            archived += len(part)
            used = min(len(part), remaining)
            check.update(part[:used])
            remaining -= used
            if used < len(part):
                if check.digest() != expected:
                    raise LedgerError('行情封存前後資料不一致，請核對歷史來源')
                yield from io.BytesIO(part[used:])
        if self.identity is not None and archived <= self._archived:
            raise LedgerError('行情檔已被替換或截斷，請核對歷史來源')
        handle.seek(len(header))
        check.update(handle.read(remaining))
        if check.digest() != expected:
            raise LedgerError('行情封存前後資料不一致，請核對歷史來源')
        self._archived = archived
        self.offset = handle.tell()

    def _records(self, handle):
        stat = os.fstat(handle.fileno())
        identity = stat.st_dev, stat.st_ino
        if identity != self.identity or stat.st_size < self.offset:
            try:
                yield from self._resume(handle)
            except (ValueError, OSError) as exc:
                raise LedgerError('行情封存驗證失敗，請核對歷史來源') from exc
            self.identity = identity
        handle.seek(self.offset)
        while raw := handle.readline():
            if not raw.endswith(b'\n'):
                break
            self.offset = handle.tell()
            yield raw

    def refresh(self):
        with self.path.open('rb') as handle:
            for raw in self._records(handle):
                self._seen.update(raw)
                self._length += len(raw)
                row = dict(zip(self.header, next(csv.reader([raw.decode('utf-8')]))))
                if row.get('Symbol') != 'MXF1!' or row.get('Timeframe') != '1':
                    continue
                try:
                    recorded, bar = stamp(row['Record Time']), stamp(row['TradingView Time'])
                    quote = number(row['Close'], positive=True)
                except (KeyError, ValueError):
                    continue
                if recorded < bar:
                    continue
                entry = recorded, quote
                previous = self.bars.get(bar)
                if previous is None or recorded < previous[0]:
                    self.bars[bar] = entry
                if recorded >= bar + 60:
                    previous = self.closed_bars.get(bar)
                    if previous is None or recorded < previous[0]:
                        self.closed_bars[bar] = entry

    def at(self, at):
        self.refresh()
        preceding_minute = (at // 60 - 1) * 60
        if preceding_minute not in self.bars:
            minute = datetime.fromtimestamp(preceding_minute, TAIPEI)
            raise PreviousBarPending(f'缺少 MXF1! 上一根 1 分 K（{minute:%Y-%m-%d %H:%M}），等待行情')
        return self.bars[preceding_minute][1]

    def latest_closed(self, at):
        self.refresh()
        minute = max((bar for bar, (recorded, _) in self.closed_bars.items()
                      if recorded <= at), default=None)
        if minute is None:
            raise PreviousBarPending('尚未收到已收盤的 MXF1! 1 分 K')
        return minute + 60, self.closed_bars[minute][1]
