"""Rebuild API_KEY3 targets independently of the order and position ledger."""
from dataclasses import replace
from datetime import datetime, timezone
import json
import os

from api_key3_history import Curve, stamp
from h2_trade_history import SIDES, TAIPEI, read_entry_prices, read_trade_corrections
from h_signal import parse_h2_dual_signal, parse_h2_signal
from net_positions import Positions
from order_units import api_key3_units
from runtime import LedgerError, signal
from signal_journal import SignalJournal
from strategy import number
from rollover_points import DATA_DIR, RolloverPoints


class SnapshotUnavailable(LedgerError):
    """A live signal could not obtain a valid quote."""


def h2_signal(event, now=None):
    if isinstance(event, dict) and event.get('source') == 'h2_dual_source':
        return parse_h2_dual_signal(event, now=now, allow_flat=True)
    return parse_h2_signal(event, now=now, allow_flat=True)


def active_h2(h2, h3, at=None):
    cross = h3.drawdown_750_at
    return h2.longest_streak >= 4 or (cross is not None and (at is None or cross < at))


def active_h3(h3):
    return h3.large_loss or h3.longest_streak >= 2


def reported_time(event):
    if event.get('source') == 'h2_dual_source' and event.get('source_kind') == 'telegram':
        return stamp(event['relay_received_at'])
    return stamp(event['received_at'])


def advance(curves, targets, leg, direction, at, quote, *, observed=None, entry_price=None):
    current = curves[leg]
    changed = direction != current.direction
    if changed:
        price = quote(at) if current.direction or entry_price is None else entry_price
        updated = current.signal(direction, price, at, entry_price=entry_price)
    else:
        updated = replace(current, at=at)
    if leg == 'h3' and current.drawdown_750_at is None and updated.drawdown_750_at is not None:
        updated = replace(updated, drawdown_750_at=max(at, observed if observed is not None else at))
    curves = dict(curves, **{leg: updated})
    h2, h3 = curves['h2'], curves['h3']
    targets = Positions(h2=targets.h2 if active_h2(h2, h3) else 0,
                        h3=targets.h3 if active_h3(h3) else 0)
    if changed:
        eligible = active_h2(h2, h3, at) if leg == 'h2' else active_h3(h3)
        targets = replace(targets, **{leg: direction if eligible else 0})
    return curves, targets


def replay_trades(h2_events, h3_events):
    events = [(at, leg, direction, price) for leg, rows in ((2, h2_events), (1, h3_events))
              for at, direction, price in rows]
    events.sort(key=lambda item: item[:2])  # Preserve close-before-entry within one export.
    curves, targets = {'h2': Curve(), 'h3': Curve()}, Positions()
    for at, order, direction, price in events:
        leg = 'h2' if order == 2 else 'h3'
        curves, targets = advance(curves, targets, leg, direction, at, lambda _: price)
    if not all(curve.closed for curve in curves.values()):
        raise LedgerError('API_KEY3 缺少已平倉歷史')
    return curves, targets


def order_targets(directions):
    # Historical curves and eligibility always use one contract per strategy.
    units = api_key3_units()
    return Positions(h2=directions.h2 * units.h2, h3=directions.h3 * units.h3)


class RoutedHistory:
    def __init__(self, seed, h2_path, h3_path, market):
        self.seed = seed
        self.paths = {'h2': h2_path, 'h3': h3_path}
        self.market = market
        self.checkpoints = {}
        self.quote_db = None
        self.failed_quotes = {}

    def attach_quote_ledger(self, db, *, writable=False):
        if writable:
            with db:
                db.execute('CREATE TABLE IF NOT EXISTS api_key3_signal_quotes ('
                           'signal_id TEXT PRIMARY KEY, signal_at REAL NOT NULL, contract TEXT NOT NULL, '
                           'price TEXT NOT NULL, quote_at REAL NOT NULL, captured_at REAL NOT NULL, '
                           "source TEXT NOT NULL DEFAULT 'sinopac_legacy')")
                if 'source' not in {row[1] for row in db.execute('PRAGMA table_info(api_key3_signal_quotes)')}:
                    db.execute("ALTER TABLE api_key3_signal_quotes ADD COLUMN source TEXT NOT NULL DEFAULT 'sinopac_legacy'")
        self.quote_db = db

    def saved_quotes(self):
        if self.quote_db is None or not self.quote_db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='api_key3_signal_quotes'").fetchone():
            return {}
        source = 'source' if any(row[1] == 'source' for row in self.quote_db.execute(
            'PRAGMA table_info(api_key3_signal_quotes)')) else 'NULL'
        return {key: (at, price, captured, origin) for key, at, price, captured, origin in self.quote_db.execute(
            f'SELECT signal_id, signal_at, price, captured_at, {source} FROM api_key3_signal_quotes')}

    def save_live_quote(self, key, at, live_quote, bar_quote):
        quote = None
        if key not in self.failed_quotes:
            try:
                quote = live_quote()
            except SnapshotUnavailable as exc:
                self.failed_quotes[key] = str(exc)
                print(f'【API_KEY3】{key}｜{exc}｜改用最新已收盤 MXF1! 1 分 K', flush=True)
        if quote is None:
            if bar_quote is None:
                raise SnapshotUnavailable(self.failed_quotes[key])
            quote = bar_quote()
        contract, price, quoted, captured, source = quote
        with self.quote_db:
            self.quote_db.execute('INSERT INTO api_key3_signal_quotes '
                                  '(signal_id,signal_at,contract,price,quote_at,captured_at,source) VALUES (?,?,?,?,?,?,?)',
                                  (key, at, contract, str(price), quoted, captured, source))
        self.failed_quotes.pop(key, None)
        print(f'【API_KEY3】{key}｜MDD 取價 {price}｜來源 {source}', flush=True)
        return price, captured, source

    def events(self, leg, path):
        try:
            with path.open('rb') as handle:
                info = os.fstat(handle.fileno())
                data = handle.read()
            identity = info.st_dev, info.st_ino
            if leg in self.checkpoints:
                old_identity, old_data = self.checkpoints[leg]
                if identity != old_identity or not data.startswith(old_data):
                    raise ValueError('訊號紀錄已替換、縮短或改寫')
            if data and not data.endswith(b'\n'):
                raise ValueError('最後一筆訊號尚未完整寫入')
            parser = h2_signal if leg == 'h2' else signal
            last_at = 0
            for seq, raw in enumerate(data.splitlines(), 1):
                event = json.loads(raw)
                ready = datetime.fromtimestamp(reported_time(event), timezone.utc)
                parsed = parser(event, now=ready)
                observed = SignalJournal.arrival(event)
                if (parsed is None or parsed[0] != f'{leg}-dual:{seq}'
                        or not last_at < parsed[2] <= observed < float('inf')):
                    raise ValueError(f'第 {seq} 筆資料無效或訊號序號不連續')
                last_at = parsed[2]
                yield observed, leg, parsed, event
            self.checkpoints[leg] = identity, data
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise LedgerError(f'API_KEY3 {leg.upper()} 訊號歷史無法核對：{exc}') from exc

    def replay(self, through=None, *, required=(), before_at=None, live_quote=None, bar_quote=None):
        curves, targets = self.seed
        saved_quotes = self.saved_quotes()
        rollover = RolloverPoints(self.market.path.parent if hasattr(self.market, 'path') else DATA_DIR)
        entered = {leg: curve.at for leg, curve in curves.items()}
        entry_prices = {leg: {at.timestamp(): price for at, price in entries.items()}
                        for leg, entries in read_entry_prices().items()}
        corrections = read_trade_corrections()
        events = [item for leg, path in self.paths.items() for item in self.events(leg, path)]
        if not set(required).issubset(item[2][0] for item in events):
            raise LedgerError('API_KEY3 訊號歷史缺少曾處理的訊號')
        events.sort(key=lambda item: (item[0], item[1] != 'h3'))
        for observed, leg, (key, direction, at), event in events:
            if before_at is not None and at >= before_at and key not in saved_quotes and key not in required:
                break
            match = through is not None and key == through.get('signal_key')
            if match and event != through:
                raise LedgerError('API_KEY3 即時訊號與歷史紀錄不一致')
            if match and live_quote is None:
                self.failed_quotes.pop(key, None)
            if at <= curves[leg].at:
                if match:
                    return None
                continue
            before = targets
            quote = self.market.at
            source = 'tradingview_1m'
            correction = corrections.get((key, datetime.fromtimestamp(at, TAIPEI), SIDES.get(direction)))
            trade_at = at
            entry_price = entry_prices.get(leg, {}).get(at)
            if correction:
                source = 'manual'
                trade_at = correction.at.timestamp()
                entry_price = correction.entry_price
                quote = lambda _: correction.exit_price
            elif key in saved_quotes:
                saved_at, price, captured, source = saved_quotes[key]
                if saved_at != at:
                    raise LedgerError('API_KEY3 已存行情與訊號時間不符')
                price = number(price, positive=True)
                observed = max(observed, captured)
                quote = lambda _: price
            elif match and live_quote is not None and direction != curves[leg].direction:
                price, captured, source = self.save_live_quote(key, at, live_quote, bar_quote)
                observed = max(observed, captured)
                quote = lambda _: price
            if direction != curves[leg].direction:
                if curves[leg].direction and source == 'tradingview_1m':
                    offset = rollover.adjustment(entered[leg], trade_at, key)
                    if offset:
                        raw = quote(trade_at)
                        entry_price = entry_price or raw
                        quote = lambda _: number(raw - offset, positive=True)
                entered[leg] = trade_at
            curves, targets = advance(curves, targets, leg, direction, trade_at, quote,
                                      observed=observed, entry_price=entry_price)
            if match:
                return curves, order_targets(before), order_targets(targets)
        if through is not None:
            raise LedgerError('API_KEY3 有效訊號缺少可核對的歷史紀錄')
        return curves, order_targets(targets)
