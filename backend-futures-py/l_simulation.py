"""Paper-only L strategies. Inputs and timestamps use local Taipei time."""
import csv
import json
import math
import os
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from market_archive import archived_parts


LEVELS = (500, 1800, 2300)
HEADER = "timestamp,action,side,price,pnl,quantity"
WEBHOOK = "DISCORD_L_STRATEGY_WEBHOOK_URL"
POINT_VALUE = 10
# Per-level (consecutive losses, drawdown in points). Never infer from signal levels.
ENTRY_LIMITS = {500: (7, 2000), 1800: (2, 1500), 2300: (2, 1500)}


@dataclass
class EntryStats:
    level: int
    losses: int = 0
    drawdown: int = 0  # Realized gross TWD below peak, including starting equity.
    following: bool = False
    status: str = "等待下單"

    def close(self, pnl):
        self.losses = self.losses + 1 if pnl < 0 else 0
        self.drawdown = max(0, self.drawdown - pnl)

        losses, dd = ENTRY_LIMITS[self.level]
        if self.following:
            self.following = self.drawdown > 0
            self.status = "持續跟單" if self.following else "回撤歸零，停止跟單，等待下單"
        elif self.losses >= losses and self.drawdown >= dd * POINT_VALUE:
            self.following = True
            self.status = "開始跟單"
        else:
            self.status = "等待下單"

    def summary(self):
        points = self.drawdown / POINT_VALUE
        current = (f"連輸 {self.losses} 筆｜回撤 {points:,.0f} 點"
                   f"（{self.drawdown:,} 元）")
        losses, dd = ENTRY_LIMITS[self.level]
        return (f"{current}\n啟動門檻：連輸 ≥ {losses} 筆且回撤 ≥ {dd:,} 點"
                f"\n本次：{self.status}（僅模擬）"
                + ("｜跟到回撤歸零" if self.following else ""))

    @classmethod
    def history(cls, path, level):
        stats = cls(level)
        if path.exists():
            with path.open(encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    if row["action"] == "exiting":
                        stats.close(int(row["pnl"]))
        return stats


def _replace(path, data):
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(path)


def _since(path, column, start):
    """Read complete rows from an append-only CSV, expanding for long outages."""
    with path.open("rb") as f:
        header = next(csv.reader([f.readline().decode("utf-8-sig")]))
        index = header.index(column)
        first = f.tell()
        f.seek(0)
        for part in archived_parts(path, f, start):
            for fields in csv.reader(part.decode("utf-8").splitlines()):
                if len(fields) == len(header) and fields[index] >= start:
                    yield dict(zip(header, fields))
        end = f.seek(0, 2)
        size = 65536
        while True:
            offset = max(first, end - size)
            f.seek(offset)
            if offset > first:
                f.readline()
            line = f.readline()
            fields = line.split(b",")
            if offset == first or (len(fields) > index and fields[index].decode() < start):
                break
            size *= 2
        f.seek(offset)
        if offset > first:
            f.readline()
        for raw in f:
            if not raw.endswith(b"\n"):
                break
            fields = next(csv.reader([raw.decode("utf-8")]))
            if len(fields) == len(header) and fields[index] >= start:
                yield dict(zip(header, fields))


def _position(path):
    if not path.exists():
        return "", "", 0
    with path.open("rb") as f:
        if f.readline().decode("utf-8-sig").strip() != HEADER:
            raise ValueError("L CSV header")
        start = f.tell()
        end = f.seek(0, 2)
        if end == start:
            return "", "", 0
        f.seek(max(start, end - 1024))
        at, action, side, price, _, qty = f.read().decode().strip().splitlines()[-1].split(",")
    datetime.fromisoformat(at)
    if action not in ("enter", "exiting") or side not in ("bull", "bear") or qty != "1":
        raise ValueError("L CSV position")
    if not float(price).is_integer() or float(price) <= 0:
        raise ValueError("L CSV price")
    return at, side if action == "enter" else "", int(float(price))


class LSimulation:
    def __init__(self, folder, notify):
        self.folder = Path(folder)
        self.notify = notify
        self.state = self.folder / "strategy_state" / "l_simulation.json"

    def _save(self, data):
        self.state.parent.mkdir(parents=True, exist_ok=True)
        _replace(self.state, json.dumps(data, ensure_ascii=False).encode())

    def _path(self, level):
        return self.folder / f"l{level}_trade.csv"

    def _commit(self, data):
        # The journal survives a stop between replacing a CSV and sending Discord.
        while data["writes"]:
            level, at, rows, message = data["writes"][0]
            path = self._path(level)
            if _position(path)[0] < at:
                before = path.read_bytes() if path.exists() else HEADER.encode()
                _replace(path, before.rstrip(b"\r\n") + b"\r\n" + rows.encode())
            if message:
                data["alerts"].append(message)
            data["writes"].pop(0)
            self._save(data)

    def _signals(self, data, now):
        cursor = data["cursor"]
        for row in _since(self.folder / "mxf_value.csv", "time", cursor):
            at = row["time"]
            if at <= data["cursor"] or at > now:
                continue
            try:
                value = float(row["mtx_bvav"])
            except ValueError:
                continue
            if not math.isfinite(value):
                continue
            for n in LEVELS:
                for edge, side in ((n, "bull"), (-n, "bear")):
                    # Equality does not erase the last strictly known side.
                    if value == edge:
                        continue
                    key = str(edge)
                    beyond = value > edge if edge > 0 else value < edge
                    if beyond and data["beyond"].get(key) is False:
                        data["pending"].append([at, n, side, value])
                    data["beyond"][key] = beyond
            data["cursor"] = at

    def _fills(self, data, positions, now):
        if not data["pending"]:
            return
        path = self.folder / "webhook_data_1min.csv"
        if not path.exists():
            return
        prices = {}
        for row in _since(path, "TradingView Time", data["pending"][0][0]):
            at = row["TradingView Time"]
            if (row["Symbol"] != "MXF1!" or row["Timeframe"] != "1"
                    or not at <= row["Record Time"] <= now):
                continue
            try:
                price = float(row["Open"])
            except ValueError:
                continue
            if price > 0 and price.is_integer():
                prices.setdefault(at, int(price))
        times = sorted(prices)
        targets = {}
        waiting = []
        for signal, n, side, value in data["pending"]:
            if signal < positions[n][0]:
                continue
            i = bisect_right(times, signal[:16] + ":59")
            if i == len(times):
                waiting.append([signal, n, side, value])
            else:
                # Multiple crosses before the same tradable open net to one target.
                targets[times[i], n] = (signal, side, value)
        data["pending"] = waiting
        stats = {}
        for (at, n), (signal, side, value) in sorted(targets.items()):
            last, old, entry = positions[n]
            if last >= at or old == side:
                continue
            price = prices[at]
            # Earlier fills in this batch have not reached the CSV yet.
            if n not in stats:
                stats[n] = EntryStats.history(self._path(n), n)
            rows = ""
            pnl_line = ""
            if old:
                pnl = (price - entry) * (1 if old == "bull" else -1) * POINT_VALUE
                stats[n].close(pnl)
                rows = f"{at},exiting,{old},{price},{pnl},1\r\n"
                pnl_line = f"\n前筆平倉損益 {pnl:+,} 元（未扣成本）"
            rows += f"{at},enter,{side},{price},,1\r\n"
            direction = "多" if side == "bull" else "空"
            message = (f"【L{n} 模擬交易】{'反手' if old else '進場'}做{direction} 1 口"
                       f"\n游擊 {value:g}｜訊號 {signal}\n模擬成交 {price}｜{at}{pnl_line}"
                       f"\n{stats[n].summary()}")
            data["writes"].append([n, at, rows, message if at >= data["since"] else ""])
            positions[n] = (at, side, price)

    def poll(self, now):
        now = now.strftime("%Y-%m-%d %H:%M:%S")
        if self.state.exists():
            data = json.loads(self.state.read_text(encoding="utf-8"))
            self._commit(data)
        else:
            # Seed from existing histories. Never announce old bootstrap trades.
            start = min((_position(self._path(n))[0] or now for n in LEVELS))
            data = dict(cursor=start[:10], since=now, beyond={}, pending=[], writes=[], alerts=[])
        positions = {n: _position(self._path(n)) for n in LEVELS}
        previous = data["cursor"]
        self._signals(data, now)
        self._fills(data, positions, now)
        if previous != data["cursor"] or data["writes"] or not self.state.exists():
            self._save(data)
        self._commit(data)
        while data["alerts"]:
            try:
                self.notify(data["alerts"][0])
            except Exception as exc:
                print(f"L 模擬通知待重試：{type(exc).__name__}", flush=True)
                break
            data["alerts"].pop(0)
            self._save(data)
