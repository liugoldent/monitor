"""Project routed H2/H3 signals into the shared single-contract trade history."""

import csv
import io
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from rollover_points import RolloverPoints

from h2_trade_history import (
    FIELDS, SIDES, _price, _quotes, _stamp, _trade, read_entry_prices, read_trade_corrections, write_trades,
)


def read_signals(path):
    signals = {}
    with path.open("rb") as handle:
        for line in handle:
            if not line.endswith(b"\n"):
                break
            event = json.loads(line)
            if event["event"] == "received":
                at = _stamp(event["received_at"])
                direction = event["direction"]
                if type(direction) is not int or direction not in (-1, 0, 1):
                    raise ValueError(f"無效訊號方向 {event['signal_key']}")
                key = event["signal_key"]
                value = (at, SIDES.get(direction))
                if key in signals and signals[key] != value:
                    raise ValueError(f"訊號識別碼重複且內容不同 {key}")
                signals[key] = value
    return sorted((at, key, side) for key, (at, side) in signals.items())


def read_prices(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        source = "source" if any(row[1] == "source" for row in db.execute(
            "PRAGMA table_info(api_key3_signal_quotes)")) else "NULL"
        return {key: (at, _price(price), origin) for key, at, price, origin in db.execute(
            f"SELECT signal_id, signal_at, price, {source} FROM api_key3_signal_quotes"
        )}


def read_confirmed_fills(path):
    if not path.exists():
        return {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        rows = db.execute("SELECT at, detail FROM audit WHERE event='api_key_net_confirmed' ORDER BY id")
        fills = {}
        for logged_at, detail in rows:
            order = json.loads(detail)
            leg = order.get("strategy")
            key = order.get("trigger", "")
            if leg not in ("h2", "h3") or not key.startswith(f"{leg}-dual:"):
                continue
            previous, target, quantity = (order.get(field) for field in ("previous", "target", "quantity"))
            if any(type(value) is not int for value in (previous, target, quantity)):
                continue
            delta = target - previous
            side = order.get("side")
            if not delta or quantity != abs(delta) or side != ("buy" if delta > 0 else "sell"):
                continue
            before = order["positions_before"][leg]
            after = order["positions_after"][leg]
            if order.get("phase") != "net" or before == after or after not in (-1, 0, 1):
                continue
            at = datetime.fromisoformat(logged_at)
            if at.tzinfo is None or order.get("broker_fill_price") is None:
                continue
            fills[key] = (at, side, SIDES.get(after), _price(order["broker_fill_price"]))
        return fills


def fill_price(fills, key, at, previous, target):
    required_side = "buy" if target == "bull" or (target is None and previous == "bear") else "sell"
    for source in fills:
        record = source.get(key)
        if record:
            confirmed, side, after, price = record
            if side == required_side and after == target and timedelta(0) <= confirmed - at <= timedelta(seconds=30):
                return price
    return None


def write_json(path, data):
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                prefix=f".{path.name}.", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(json.dumps(data, indent=2) + "\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def find_anchor(rows, signals):
    if not rows:
        return {"timestamp": None, "signal": None}
    last = rows[-1]
    at = _stamp(last["timestamp"])
    side = last["side"] if last["action"] == "enter" else None
    matches = [(abs((time - at).total_seconds()), key)
               for time, key, target in signals
               if target == side and abs((time - at).total_seconds()) <= 30]
    return {"timestamp": last["timestamp"], "signal": min(matches)[1] if matches else None}


def rebuild(rows, signals, anchor, prices, market_path, fills=(), *, confirmed_entries=None, corrections=None,
            rollover=None):
    boundary = _stamp(anchor["timestamp"]) if anchor["timestamp"] else None
    first = anchor["signal"]
    entry_prices = {_stamp(at): _price(price) for at, price in anchor.get("entry_prices", {}).items()}
    first_order = next(((at, key) for at, key, _ in signals if key == first), None)
    if first is not None and first_order is None:
        raise ValueError(f"訊號紀錄缺少同步起點 {first}")
    prefix = [row for row in rows if boundary is not None and (
        _stamp(row["timestamp"]) < boundary if first else _stamp(row["timestamp"]) <= boundary
    )]
    managed_start = len(prefix)
    previous = prefix[-1] if prefix else None
    side = previous["side"] if previous and previous["action"] == "enter" else None
    entry = _price(previous["price"]) if side and previous["price"] else None
    entered = _stamp(previous["timestamp"]) if side else None
    existing = {(_stamp(row["timestamp"]), row["action"]): _price(row["price"])
                for row in rows[len(prefix):] if row["price"]}

    transitions = []
    target = side
    for at, key, direction in signals:
        if first_order is not None and (at, key) < first_order:
            continue
        if first_order is None and boundary is not None and at <= boundary:
            continue
        if direction == target:
            continue
        correction = (corrections or {}).get((key, at, direction))
        recorded = correction.at if correction else boundary if key == first else at
        if transitions:
            recorded = max(recorded, transitions[-1][0] + timedelta(microseconds=1))
        price_record = prices.get(key)
        price = price_record[1] if price_record and price_record[0] == at.timestamp() else None
        origin = price_record[2] if price is not None else "fill"
        if price is None:
            price = fill_price(fills, key, at, target, direction)
        entry_price = None
        if direction:
            entry_price = (confirmed_entries or {}).get(at) or entry_prices.get(recorded)
        action = "exiting" if not direction or entry_price else "enter"
        if correction:
            price, entry_price = correction.exit_price, correction.entry_price
            origin = "manual"
        elif price is None:
            price = existing.get((recorded, action))
            origin = "cached" if price is not None else "tradingview_1m"
        transitions.append((recorded, at, key, direction, price, entry_price, bool(target), origin))
        target = direction

    missing_times = [at for _, at, _, _, price, entry_price, closes, _ in transitions
                     if price is None and (closes or entry_price is None)]
    bars = []
    if missing_times:
        try:
            bars = _quotes(market_path, missing_times)
        except (OSError, UnicodeError, csv.Error):
            pass  # Publish unpriced transitions and retry the price lookup next cycle.
    pending = []
    for recorded, at, key, target, price, entry_price, closes, origin in transitions:
        if price is None and (closes or entry_price is None):
            price = next((close for received, bar, close in bars
                          if received <= at and (at - bar).total_seconds() <= 120), None)
            if price is None:
                pending.append(key)
        if side:
            exit_price = price
            if rollover and price is not None:
                if origin == "tradingview_1m":
                    offset = rollover.adjustment(entered, recorded, key, remember=True)
                    if offset:
                        exit_price = _price(price - offset)
                elif origin == "cached" and key in rollover.history:
                    # Cached reversal entries are raw, cached exits are already adjusted.
                    exit_price = existing.get((recorded, "exiting"), price)
            pnl = (exit_price - entry) * (10 if side == "bull" else -10) if exit_price is not None and entry is not None else None
            row = _trade(recorded, "exiting", side, exit_price or 0, format(pnl, "f") if pnl is not None else "")
            prefix.append({**row, "price": format(exit_price, "f") if exit_price is not None else ""})
        if target:
            entered = recorded
            entry_price = entry_price or price
            row = _trade(recorded, "enter", target, entry_price or 0)
            prefix.append({**row, "price": format(entry_price, "f") if entry_price is not None else ""})
        side, entry = target, entry_price
    return prefix, pending, managed_start


class StrategyTradeSync:
    def __init__(self, data_dir, journal_dir, ledger_path, mirror, *, fallback_ledger=None, remove_replaced=None):
        self.data_dir = data_dir
        self.journal_dir = journal_dir
        self.ledger_path = ledger_path
        self.fallback_ledger = fallback_ledger
        self.mirror = mirror
        self.remove_replaced = remove_replaced
        self.state_path = journal_dir / "strategy_trade_sync.json"
        self.mirrored = {}
        self.removed = {}
        self.status = {}

    def sync_leg(self, leg, source, anchors, prices, fills, confirmed_entries, corrections):
        path = self.data_dir / source
        rows = []
        raw_lines = []
        row_ends = []
        if path.exists():
            with path.open(encoding="utf-8-sig", newline="") as handle:
                contents = handle.read()
                raw_lines = contents.splitlines(keepends=True)
                reader = csv.DictReader(io.StringIO(contents, newline=""), strict=True)
                if tuple(reader.fieldnames or ()) != FIELDS:
                    raise ValueError(f"{source} 欄位無效")
                for row in reader:
                    rows.append(row)
                    row_ends.append(reader.line_num)
        signals = read_signals(self.journal_dir / f"{leg}_signal_events.jsonl")
        if leg not in anchors:
            saved = {**anchors, leg: find_anchor(rows, signals)}
            write_json(self.state_path, saved)
            anchors.update(saved)
        rollover = RolloverPoints(self.data_dir)
        updated, pending, managed_start = rebuild(rows, signals, anchors[leg], prices,
                                                  self.data_dir / "webhook_data_1min.csv", fills,
                                                  confirmed_entries=confirmed_entries, corrections=corrections,
                                                  rollover=rollover)
        # CSV quantities are read as strings. Keep the comparison stable across runs.
        updated = [{**row, "quantity": str(row["quantity"])} for row in updated]
        identity = ("timestamp", "action", "side")
        before_keys = {tuple(row[field] for field in identity) for row in rows}
        by_key = {tuple(row[field] for field in identity): row for row in updated}
        corrected_times = {(at.replace(tzinfo=None).isoformat(sep=" ")):
                           corrections[key, at, side].at.replace(tzinfo=None).isoformat(sep=" ")
                           for at, key, side in signals if (key, at, side) in corrections}
        if any((corrected_times.get(at, at), action, side) not in by_key
               for at, action, side in before_keys - by_key.keys()):
            raise ValueError(f"{source} 已有進出場無法與訊號對應")
        if rollover.changed:
            write_json(rollover.path, rollover.history)
        if rows != updated:
            prefix_end = row_ends[managed_start - 1] if managed_start else 0
            write_trades(path, updated[managed_start:], prefix="".join(raw_lines[:prefix_end]))
        status = (tuple(pending), updated[-1] if updated else None)
        if self.status.get(leg) != status:
            print(f"【策略紀錄】{leg.upper()} 最新 {status[1]}；待補價格 {', '.join(pending) or '無'}", flush=True)
            self.status[leg] = status
        if leg == "h2" and updated:
            last = updated[-1]
            entry = {"side": None, "price": None}
            if last["action"] == "enter":
                entry["side"] = {"bull": "long", "bear": "short"}[last["side"]]
                if last["price"]:
                    entry["price"] = float(_price(last["price"]))
            entry_path = self.data_dir / "h2_entry.json"
            if not entry_path.exists() or json.loads(entry_path.read_text(encoding="utf-8")) != entry:
                write_json(entry_path, entry)
        before = self.mirrored.get(leg, {})
        managed = {tuple(row[field] for field in identity): row for row in updated[managed_start:]}
        changed = [row for key, row in managed.items() if before.get(key) != row]
        for index in range(0, len(changed), 500):
            self.mirror(source, changed[index:index + 500])
        self.mirrored[leg] = managed
        if self.remove_replaced:
            stale = {(old_at, action, side) for old_at, new_at in corrected_times.items()
                     for at, action, side in managed if at == new_at
                     and (old_at, action, side) not in by_key}
            outstanding = stale - self.removed.get(leg, set())
            if outstanding:
                self.remove_replaced(source, [dict(zip(identity, key)) for key in sorted(outstanding)])
            self.removed[leg] = stale

    def run_once(self):
        anchors = json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.exists() else {}
        confirmed_entries = read_entry_prices()
        corrections = read_trade_corrections()
        try:
            prices = read_prices(self.ledger_path)
        except (OSError, sqlite3.Error, ValueError) as exc:
            print(f"【策略紀錄】單口行情帳本暫不可讀，使用備援價格：{exc}", flush=True)
            prices = {}
        fills = []
        for path in (self.ledger_path, self.fallback_ledger):
            if path is None:
                continue
            try:
                fills.append(read_confirmed_fills(path))
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                print(f"【策略紀錄】{path.name} 成交暫不可讀，改用其他價格來源：{exc}", flush=True)
        for leg, source in (("h2", "h2_trade.csv"), ("h3", "h_trade.csv")):
            try:
                self.sync_leg(leg, source, anchors, prices, fills, confirmed_entries.get(leg, {}), corrections)
            except Exception as exc:
                print(f"【策略紀錄】{leg.upper()} 同步失敗，稍後重試：{type(exc).__name__}: {exc}", flush=True)
