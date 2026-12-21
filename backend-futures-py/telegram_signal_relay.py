"""Receive H/EF Telegram signals, persist the raw event, and relay it to Discord.

H3 notices describe the guerrilla rules; this service never confirms or places orders.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from telethon import TelegramClient, events

from h_signal import h2_direction, is_h_signal, parse_h_direction, parse_h_event_direction
from h_signal import normalize_h_record_message as _normalize_h_record_message
from chart_mongo import mirror_batch, mirror_row, remove_trade_rows
from strategy_trade_sync import StrategyTradeSync
from market_archive import history_lines


BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
RECORDS_DIR = BASE_DIR / "telegram-relay-records"
EVENT_LOG_PATH = RECORDS_DIR / "telegram_signal_events.jsonl"
_DEFAULT_CONSULTANT_SIGNAL_LOG_PATH = (
    r"C:\Program Files (x86)\MR.AutoTrading\群益期貨顧問策略下單機\Log\Bridge_Lite_Signal.log"
)
CONSULTANT_SIGNAL_LOG_PATH = Path(
    os.getenv("CONSULTANT_SIGNAL_LOG_PATH", "").strip()
    or _DEFAULT_CONSULTANT_SIGNAL_LOG_PATH
)
CONSULTANT_SIGNAL_LOG_ENCODING = os.getenv("CONSULTANT_SIGNAL_LOG_ENCODING", "cp950")
CONSULTANT_SIGNAL_POLL_SECONDS = float(
    os.getenv("CONSULTANT_SIGNAL_POLL_SECONDS", "0.5")
)
CONSULTANT_SIGNAL_CHECKPOINT_PATH = RECORDS_DIR / "consultant_signal_log_checkpoint.json"
TV_DOC_DIR = BASE_DIR / "tv_doc"
EF_SIGNAL_LOG_PATH = TV_DOC_DIR / "six_strategy_signal_events.csv"
H_TRADE_LOG_PATH = TV_DOC_DIR / "h_trade.csv"
H2_TRADE_LOG_PATH = TV_DOC_DIR / "h2_trade.csv"
API_KEY3_LEDGER_PATH = BASE_DIR / "h3-follow-add-strategy/runtime/api_key3/api_key3.sqlite"
API_KEY_LEDGER_PATH = API_KEY3_LEDGER_PATH.parents[1] / "api_key.sqlite"
WEBHOOK_DATA_1MIN_PATH = TV_DOC_DIR / "webhook_data_1min.csv"
MXF_VALUE_CSV_PATH = TV_DOC_DIR / "mxf_value.csv"
H_POSITION_EVENT_PATH = RECORDS_DIR / "h_position_events.csv"
EF_POSITION_EVENT_PATH = RECORDS_DIR / "ef_position_events.csv"
SESSION_PATH = Path(
    os.getenv(
        "TELEGRAM_RELAY_SESSION_PATH",
        str(BASE_DIR / "telegram-relay-runtime" / "session_h_ef_relay"),
    )
)
TZ = ZoneInfo("Asia/Taipei")

RELAY_WEBHOOK_ENV = "DISCORD_SIX_STRATEGY_WEBHOOK_URL"
EF_POSITION_PATTERN = re.compile(
    r"《策略》\s*(?P<strategy>[A-Za-z0-9]+)\s*"
    r"《倉位》\s*(?P<old>[+-]?\d+(?:\.\d+)?)\s*->\s*"
    r"(?P<new>[+-]?\d+(?:\.\d+)?)"
)
ACCOUNT_PATTERN = re.compile(r"【(?P<account>\d+)】")
MESSAGE_TIME_PATTERN = re.compile(
    r"【(?P<month>\d{2})\.(?P<day>\d{2})\s+"
    r"(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})】"
)
STRATEGY_ALIASES = {"CFCWN01m": "CFCWIN01m"}
STRATEGY_NAMES = {
    "CFC07m": "財神列車7號",
    "CFCTX15m": "財神列車15號",
    "CFCTX17m": "財神列車17號",
    "CFCTX18m": "財神列車18號",
    "CFCTX19m": "財神列車19號",
    "CFCTX20m": "財神列車20號",
    "CFCTX21m": "財神列車21號",
    "CFCWIN01m": "智能引擎1號",
    "CFCPW3m": "新財神列車3號",
    "CFCCPm": "財神列車6號",
    "CFCTX16m": "財神列車16號",
    "CFCTX22m": "財神列車22號",
    "CFCTX23m": "財神列車23號",
}
PORTFOLIO_E = {
    "CFCTX15m",
    "CFC07m", "CFCTX17m", "CFCTX18m", "CFCTX19m", "CFCTX20m", "CFCTX21m",
}
EF_SIGNAL_FIELDS = [
    "received_at", "message_time", "account", "strategy_code",
    "raw_strategy_code", "strategy_name", "previous_position",
    "new_position", "action", "side", "quantity", "signal",
]
H_POSITION_EVENT_FIELDS = [
    "received_at", "event_key", "source", "action", "previous_position",
    "new_position", "raw_message",
]
EF_POSITION_EVENT_FIELDS = [
    "received_at", "event_key", "account", "strategy_code", "source",
    "action", "previous_position", "new_position", "state_reconciled",
    "raw_message",
]
DISCORD_CONTENT_LIMIT = 2000
DISCORD_MAX_ATTEMPTS = 3
RECONNECT_DELAY_SECONDS = 5
LOCAL_SIGNAL_SOURCE = "群益SignalLog"
LOCAL_SIGNAL_LINE_PATTERN = re.compile(
    r"^\[(?P<month>\d{2})/(?P<day>\d{2})\s+"
    r"(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})\]\s*"
    r"《策略》\s*(?P<strategy>[A-Za-z0-9]+)\s*"
    r"《倉位》\s*(?P<old>[+-]?\d+(?:\.\d+)?)\s*->\s*"
    r"(?P<new>[+-]?\d+(?:\.\d+)?)\s*$"
)


def load_env_file(path: Path = ENV_PATH) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"缺少必要環境變數: {name}")
    return value


def classify_signal(text: str) -> str | None:
    """Return the relay route for recognized signal messages."""
    if h2_direction(text, allow_flat=True) is not None:
        return "h2"
    if is_h_signal(text):
        return "h"
    if "訊號通知" in text and EF_POSITION_PATTERN.search(text):
        return "ef"
    return None


def _append_csv(path: Path, fields: list[str], row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = path.exists() and path.stat().st_size > 0
    source_order = 1
    if exists and path.name == "six_strategy_signal_events.csv":
        with path.open(encoding="utf-8") as existing:
            source_order = sum(1 for _ in existing)
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        if not exists:
            writer.writeheader()
        writer.writerow({field: row.get(field, "") for field in fields})
        handle.flush()
    if path.name in {"six_strategy_signal_events.csv", "ef_position_events.csv", "h_position_events.csv", "h_trade.csv"}:
        try:
            document = {field: row.get(field, "") for field in fields}
            if path.name == "six_strategy_signal_events.csv":
                document["source_order"] = source_order
            mirror_row(path.name, document)
        except Exception as exc:
            # A database outage must not stop Telegram receipt or Discord delivery.
            print(f"MongoDB strategy mirror failed for {path.name}: {type(exc).__name__}", flush=True)


def _parse_position(value: str) -> int | None:
    try:
        number = float(value)
    except ValueError:
        return None
    return int(number) if number in {-1.0, 0.0, 1.0} else None


def _position_event_action(previous: int | None, new: int) -> str:
    if previous == new:
        return "部位不變"
    if previous is None:
        return "初始多單" if new > 0 else "初始空單" if new < 0 else "初始空手"
    if previous == 0:
        return "多單進場" if new > 0 else "空單進場"
    if new == 0:
        return "多單平倉" if previous > 0 else "空單平倉"
    return "空單平倉並轉多" if new > 0 else "多單平倉並轉空"


def _message_time(text: str, received_at: datetime) -> str:
    time_match = MESSAGE_TIME_PATTERN.search(text)
    if not time_match:
        return ""
    try:
        return received_at.replace(
            month=int(time_match.group("month")),
            day=int(time_match.group("day")),
            hour=int(time_match.group("hour")),
            minute=int(time_match.group("minute")),
            second=int(time_match.group("second")),
            microsecond=0,
        ).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def _signal_fingerprint(
    strategy_code: str,
    previous: int,
    new: int,
    message_time: str,
) -> str:
    return f"{strategy_code}|{previous}|{new}|{message_time}"


def _is_duplicate_transition(
    strategy_code: str,
    previous: int,
    new: int,
) -> bool:
    current = _latest_ef_event_positions().get(strategy_code)
    # A transition is a duplicate when the strategy is already at its target
    # position. A later identical transition becomes valid again after the
    # strategy has moved away from that target and returns to `previous`.
    return current == new and current != previous


def parse_consultant_signal_line(
    line: str,
    received_at: datetime | None = None,
) -> dict[str, Any] | None:
    """Parse one CP950 Bridge_Lite_Signal.log line into a relay message."""
    match = LOCAL_SIGNAL_LINE_PATTERN.match(line.strip())
    if not match:
        return None
    received_at = received_at or datetime.now(TZ)
    try:
        event_at = received_at.replace(
            month=int(match.group("month")),
            day=int(match.group("day")),
            hour=int(match.group("hour")),
            minute=int(match.group("minute")),
            second=int(match.group("second")),
            microsecond=0,
        )
    except ValueError:
        return None
    previous = _parse_position(match.group("old"))
    new = _parse_position(match.group("new"))
    raw_code = match.group("strategy")
    strategy_code = STRATEGY_ALIASES.get(raw_code, raw_code)
    if (
        strategy_code not in STRATEGY_NAMES
        or previous is None
        or new is None
        or previous == new
    ):
        return None
    message = (
        f"訊號通知【{event_at.strftime('%m.%d %H:%M:%S')}】"
        f"《策略》{raw_code}《倉位》{match.group('old')} -> {match.group('new')}"
    )
    return {
        "message": message,
        "event_at": event_at,
        "strategy_code": strategy_code,
        "previous": previous,
        "new": new,
        "fingerprint": _signal_fingerprint(
            strategy_code,
            previous,
            new,
            event_at.strftime("%Y-%m-%d %H:%M:%S"),
        ),
    }


def _event_key_exists(path: Path, event_key: str) -> bool:
    if not event_key or not path.exists():
        return False
    with path.open(newline="", encoding="utf-8") as handle:
        return any(row.get("event_key") == event_key for row in csv.DictReader(handle))


def _latest_h_event_position() -> int | None:
    if not H_POSITION_EVENT_PATH.exists():
        return None
    latest = None
    with H_POSITION_EVENT_PATH.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            position = _parse_position(str(row.get("new_position") or ""))
            if position in {-1, 1}:
                latest = position
    return latest


def _latest_ef_event_positions() -> dict[str, int]:
    latest: dict[str, int] = {}
    if not EF_POSITION_EVENT_PATH.exists():
        return latest
    with EF_POSITION_EVENT_PATH.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            raw_code = str(row.get("strategy_code") or "").strip()
            code = STRATEGY_ALIASES.get(raw_code, raw_code)
            position = _parse_position(str(row.get("new_position") or ""))
            if code in STRATEGY_NAMES and position is not None:
                latest[code] = position
    return latest


def record_ef_signal(
    text: str,
    received_at: datetime,
    event_key: str = "",
    source: str = "群益Telegram",
) -> bool:
    match = EF_POSITION_PATTERN.search(text)
    if not match:
        return False
    raw_code = match.group("strategy")
    strategy_code = STRATEGY_ALIASES.get(raw_code, raw_code)
    if strategy_code not in STRATEGY_NAMES:
        return False
    previous = _parse_position(match.group("old"))
    new = _parse_position(match.group("new"))
    if previous is None or new is None or previous == new:
        return False

    if previous == 0:
        action, side = "enter", "bull" if new > 0 else "bear"
    elif new == 0:
        action, side = "exit", "bull" if previous > 0 else "bear"
    else:
        action, side = "reverse", "bull" if new > 0 else "bear"

    message_time = _message_time(text, received_at)
    fingerprint = _signal_fingerprint(strategy_code, previous, new, message_time)
    if _is_duplicate_transition(strategy_code, previous, new):
        return True

    account_match = ACCOUNT_PATTERN.search(text)
    account = account_match.group("account") if account_match else ""
    stored_previous = _latest_ef_event_positions().get(strategy_code)
    if not _event_key_exists(EF_POSITION_EVENT_PATH, event_key):
        _append_csv(
            EF_POSITION_EVENT_PATH,
            EF_POSITION_EVENT_FIELDS,
            {
                "received_at": received_at.strftime("%Y-%m-%d %H:%M:%S"),
                "event_key": event_key,
                "account": account,
                "strategy_code": strategy_code,
                "source": source,
                "action": _position_event_action(stored_previous, new),
                "previous_position": previous,
                "new_position": new,
                "state_reconciled": stored_previous != previous,
                "raw_message": text,
            },
        )
    _append_csv(
        EF_SIGNAL_LOG_PATH,
        EF_SIGNAL_FIELDS,
        {
            "received_at": received_at.strftime("%Y-%m-%d %H:%M:%S"),
            "message_time": message_time,
            "account": account,
            "strategy_code": strategy_code,
            "raw_strategy_code": raw_code,
            "strategy_name": STRATEGY_NAMES[strategy_code],
            "previous_position": previous,
            "new_position": new,
            "action": action,
            "side": side,
            # Keep the existing compatibility CSV convention: one strategy
            # position change is always one unit, including a reversal.
            "quantity": 1,
            "signal": (
                f"《策略》{raw_code}《倉位》"
                f"{float(previous):.1f} -> {float(new):.1f}"
            ),
        },
    )
    return True


_market_time = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}")
_ef_lookup_lock = asyncio.Lock()


class _LatestMarketRow:
    """Reuse a verified CSV prefix, including the first row winning a time tie."""

    def __init__(self, time_field, parse_value, default):
        self.time_field = time_field
        self.parse_value = parse_value
        self.default = default
        self.snapshot = (0, None, None, default)

    def read(self, path: Path, cutoff: datetime):
        try:
            file = path.open("rb")
        except FileNotFoundError:
            return self.default

        # Verify the previous contents in bounded chunks: a backfill can keep
        # the same size and timestamps. Retain only a digest between requests.
        size, digest, latest_at, value = self.snapshot
        with file:
            header = file.readline()
            file.seek(0)
            checksum = hashlib.sha256()
            if size and (latest_at is None or latest_at <= cutoff):
                while file.tell() < size:
                    block = file.read(min(1024 * 1024, size - file.tell()))
                    if not block:
                        break
                    checksum.update(block)
            if file.tell() == size and checksum.digest() == digest:
                suffix = file.read()
                if not suffix and latest_at is not None:
                    return value
                checksum.update(suffix)
                source = header + suffix
            else:
                file.seek(0)
                source = file.read()
                checksum = hashlib.sha256(source)
                latest_at, value = None, self.default
            end = file.tell()

        # Only cache complete, unquoted prefixes with no excluded future rows.
        # An unfinished quoted field can span a physical line boundary.
        cacheable = source.endswith(b"\n") and b'"' not in source
        with io.TextIOWrapper(io.BytesIO(source), encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                try:
                    raw = row.get(self.time_field, "")
                    stamp = (datetime.fromisoformat(raw) if _market_time.fullmatch(raw)
                             else datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")).replace(tzinfo=TZ)
                    candidate = self.parse_value(row)
                except (TypeError, ValueError):
                    continue
                if stamp > cutoff:
                    cacheable = False
                elif latest_at is None or stamp > latest_at:
                    latest_at, value = stamp, candidate
        if cacheable:
            self.snapshot = (end, checksum.digest(), latest_at, value)
        if latest_at is None and (path.parent / "archive").is_dir():
            with history_lines(path) as lines:
                for row in csv.DictReader(lines):
                    try:
                        stamp = datetime.strptime(row.get(self.time_field, ""), "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
                        candidate = self.parse_value(row)
                    except (TypeError, ValueError):
                        continue
                    if stamp <= cutoff and (latest_at is None or stamp > latest_at):
                        latest_at, value = stamp, candidate
        return value


_prices = _LatestMarketRow("Record Time", lambda row: float(row.get("Close", "")), None)


def _latest_mxf_close(cutoff: datetime) -> float | None:
    return _prices.read(WEBHOOK_DATA_1MIN_PATH, cutoff)


def _display_number(value: object) -> str:
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return "-"
    if number.is_integer():
        return str(int(number))
    return f"{number:.2f}".rstrip("0").rstrip(".")


_chips = _LatestMarketRow(
    "time",
    lambda row: tuple(_display_number(row.get(key)) for key in ("tx_bvav", "mtx_bvav", "mtx_tbta")),
    ("-", "-", "-"),
)


def _latest_mxf_chips(cutoff: datetime) -> tuple[str, str, str]:
    return _chips.read(MXF_VALUE_CSV_PATH, cutoff)


def build_ef_discord_message(text: str, received_at: datetime, *, net_position=None) -> str | None:
    """Build the former winner-portfolio notice, including current MXF data."""
    match = EF_POSITION_PATTERN.search(text)
    if not match:
        return None
    raw_code = match.group("strategy")
    strategy_code = STRATEGY_ALIASES.get(raw_code, raw_code)
    previous = _parse_position(match.group("old"))
    new = _parse_position(match.group("new"))
    if strategy_code not in STRATEGY_NAMES or previous is None or new is None:
        return None

    if net_position is None:
        net_position = sum(_latest_ef_event_positions().values())
    if net_position > 0:
        net_position_text = f"多{net_position}口"
    elif net_position < 0:
        net_position_text = f"空{abs(net_position)}口"
    else:
        net_position_text = "空手"

    price_text = _display_number(_latest_mxf_close(received_at))
    tank, guerrilla, retail = _latest_mxf_chips(received_at)
    portfolio = "贏家E投組" if strategy_code in PORTFOLIO_E else "贏家F投組"
    return (
        f"[{received_at.strftime('%H:%M:%S')}]：{portfolio}。"
        f"{STRATEGY_NAMES[strategy_code]}({strategy_code}) "
        f"{float(previous):.1f} -> {float(new):.1f}。"
        f"下單價位：{price_text}，下單後策略倉位：{net_position_text}\n"
        f"籌碼：坦克 {tank}，游擊 {guerrilla}，散戶 {retail}"
    )


def record_h_signal(
    text: str,
    received_at: datetime,
    event_key: str = "",
) -> bool:
    target = parse_h_direction(text)
    if target is None:
        return False
    previous = _latest_h_event_position()
    if previous != target and not _event_key_exists(H_POSITION_EVENT_PATH, event_key):
        _append_csv(
            H_POSITION_EVENT_PATH,
            H_POSITION_EVENT_FIELDS,
            {
                "received_at": received_at.strftime("%Y-%m-%d %H:%M:%S"),
                "event_key": event_key,
                "source": "浩克3V3",
                "action": _position_event_action(previous, target),
                "previous_position": "" if previous is None else previous,
                "new_position": target,
                "raw_message": _normalize_h_record_message(text),
            },
        )
    return True


def _now_text() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def append_event(record: dict[str, Any]) -> None:
    RECORDS_DIR.mkdir(parents=True, exist_ok=True)
    with EVENT_LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()


async def _process_consultant_signal(line: str) -> None:
    received_at = datetime.now(TZ)
    parsed = parse_consultant_signal_line(line, received_at)
    if parsed is None:
        return
    fingerprint = parsed["fingerprint"]
    append_event(
        {
            "received_at": received_at.isoformat(timespec="seconds"),
            "event": "signal_observation",
            "source": LOCAL_SIGNAL_SOURCE,
            "signal_fingerprint": fingerprint,
            "text": line.strip(),
        }
    )
    try:
        recorded = record_ef_signal(
            parsed["message"],
            received_at,
            f"file:{fingerprint}",
            source=LOCAL_SIGNAL_SOURCE,
        )
    except (OSError, ValueError, csv.Error) as exc:
        recorded = False
        print(f"本機 Signal.log 記錄失敗：{type(exc).__name__}: {exc}")
    print(
        f"收到本機 Signal.log 訊號: {fingerprint}"
        f" ({'已記錄' if recorded else '格式無效'})"
    )


async def monitor_consultant_signal_log() -> None:
    """Tail the rotating CP950 consultant signal log without blocking Telegram."""
    path = CONSULTANT_SIGNAL_LOG_PATH
    offset = 0
    pending = ""
    file_identity: tuple[str, int] | None = None
    checkpoint_loaded = False
    if CONSULTANT_SIGNAL_CHECKPOINT_PATH.exists():
        try:
            checkpoint = json.loads(
                CONSULTANT_SIGNAL_CHECKPOINT_PATH.read_text(encoding="utf-8")
            )
            if checkpoint.get("path") == str(path):
                offset = int(checkpoint.get("offset", 0))
                checkpoint_loaded = True
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            pass
    print(f"本機訊號監控: {path} ({CONSULTANT_SIGNAL_LOG_ENCODING})")
    while True:
        try:
            if not path.exists():
                await asyncio.sleep(CONSULTANT_SIGNAL_POLL_SECONDS)
                continue
            stat = path.stat()
            identity = (str(path.resolve()), stat.st_ino)
            if file_identity is None and not checkpoint_loaded:
                # Do not replay the historical file on the first installation.
                offset = stat.st_size
            if file_identity is not None and file_identity != identity:
                file_identity = identity
                offset = 0
                pending = ""
            elif stat.st_size < offset:
                offset = 0
                pending = ""
            file_identity = identity
            checkpoint_loaded = True
            with path.open(
                "r",
                encoding=CONSULTANT_SIGNAL_LOG_ENCODING,
                errors="replace",
            ) as handle:
                handle.seek(offset)
                chunk = handle.read()
                offset = handle.tell()
            if chunk:
                pending += chunk
                lines = pending.splitlines(keepends=True)
                pending = ""
                if lines and not lines[-1].endswith(("\n", "\r")):
                    pending = lines.pop()
                for line in lines:
                    await _process_consultant_signal(line)
            CONSULTANT_SIGNAL_CHECKPOINT_PATH.parent.mkdir(parents=True, exist_ok=True)
            CONSULTANT_SIGNAL_CHECKPOINT_PATH.write_text(
                json.dumps(
                    {"path": str(path), "offset": offset},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except (OSError, UnicodeError) as exc:
            print(f"本機 Signal.log 監控暫時失敗：{type(exc).__name__}: {exc}")
            await asyncio.sleep(max(CONSULTANT_SIGNAL_POLL_SECONDS, 1.0))
        await asyncio.sleep(CONSULTANT_SIGNAL_POLL_SECONDS)


def _discord_chunks(prefix: str, text: str) -> list[str]:
    available = DISCORD_CONTENT_LIMIT - len(prefix)
    if available <= 0:
        raise ValueError("Discord 訊息前綴過長")
    parts = [text[index : index + available] for index in range(0, len(text), available)]
    return [prefix + part for part in (parts or [""])]


def send_discord_notice(
    webhook_url: str,
    content: str,
    *,
    prefix: str = "",
) -> tuple[bool, str]:
    last_error = "Discord delivery failed"
    for attempt in range(1, DISCORD_MAX_ATTEMPTS + 1):
        try:
            for chunk in _discord_chunks(prefix, content):
                response = requests.post(webhook_url, json={"content": chunk}, timeout=15)
                response.raise_for_status()
            return True, f"delivered (attempt {attempt})"
        except requests.RequestException as exc:
            # Never include webhook URLs in logs or exception output.
            last_error = f"{type(exc).__name__}: Discord delivery failed"
            if exc.response is not None:
                last_error += f" (HTTP {exc.response.status_code})"
            if attempt < DISCORD_MAX_ATTEMPTS:
                time.sleep(attempt)
    return False, f"{last_error} after {DISCORD_MAX_ATTEMPTS} attempts"


def send_to_discord(webhook_url: str, route: str, text: str) -> tuple[bool, str]:
    if route == "ef":
        return send_discord_notice(webhook_url, text)
    return send_discord_notice(
        webhook_url,
        text,
        prefix=f"[Telegram {route.upper()} 原始訊號]\n",
    )


def build_h3_strategy_notice(direction: int, *, new_transition: bool = True) -> str:
    if direction not in (-1, 1):
        raise ValueError('H3 direction is invalid')
    label = '多' if direction == 1 else '空'
    status = (f'收到H3{label}向訊號。' if new_transition else
              f'收到 H3 同向或重複訊號（{label}）。')
    return (
        '【H3｜訊號接收】\n'
        f'狀態：{status}\n'
        'API_KEY 與 API_KEY2 各依設定合併 H3、H2 目標，按淨部位送差額。\n'
        '實際執行以各帳戶的成交及庫存核對通知為準。'
    )


def send_startup_notifications() -> None:
    started_at = _now_text()
    content = (
        "✅【服務啟動｜Telegram H/EF Relay】\n"
        f"時間：{started_at}\n"
        "接收路由：H3、H2、EF\n"
        "模式：接收、記錄並轉送，不下單；Relay啟動不代表API_KEY交易策略已啟動。"
    )
    delivered, detail = send_discord_notice(RELAY_WEBHOOK_URL, content)
    append_event(
        {
            "received_at": _now_text(),
            "event": "startup_notification",
            "route": "ef",
            "delivered": delivered,
            "detail": detail,
        }
    )
    print(f"Discord EF 啟動通知{'成功' if delivered else '失敗'} ({detail})")


load_env_file()
API_ID = int(require_env("API_ID"))
API_HASH = require_env("API_HASH")
RELAY_WEBHOOK_URL = require_env(RELAY_WEBHOOK_ENV)


async def relay_to_discord(base_record: dict[str, Any], content: str) -> None:
    route = base_record["route"]
    delivered, detail = await asyncio.to_thread(
        send_to_discord,
        RELAY_WEBHOOK_URL,
        route,
        content,
    )
    append_event(
        {
            **base_record,
            "event": "discord_delivery",
            "delivered": delivered,
            "detail": detail,
        }
    )
    print(
        f"Discord {route.upper()} {'轉送成功' if delivered else '轉送失敗'}: "
        f"{base_record['chat_id']}:{base_record['message_id']} ({detail})"
    )


SESSION_PATH.parent.mkdir(parents=True, exist_ok=True)
client = TelegramClient(str(SESSION_PATH), API_ID, API_HASH)


async def monitor_trade_history() -> None:
    sync = StrategyTradeSync(TV_DOC_DIR, RECORDS_DIR, API_KEY3_LEDGER_PATH, mirror_batch,
                             fallback_ledger=API_KEY_LEDGER_PATH, remove_replaced=remove_trade_rows)
    while True:
        try:
            await asyncio.to_thread(sync.run_once)
        except Exception as exc:
            print(f"【策略紀錄】讀取同步狀態失敗，稍後重試：{type(exc).__name__}: {exc}", flush=True)
        await asyncio.sleep(10)


@client.on(events.NewMessage)
async def telegram_message_handler(event) -> None:
    text = event.raw_text or ""
    route = classify_signal(text)
    if route is None:
        return

    received_at = datetime.now(TZ)
    sender = await event.get_sender()
    base_record = {
        "received_at": received_at.isoformat(timespec="microseconds" if route == "h2" else "seconds"),
        "telegram_message_at": event.date.isoformat() if event.date else None,
        "route": route,
        "chat_id": event.chat_id,
        "message_id": event.id,
        "sender_id": event.sender_id,
        "sender_username": getattr(sender, "username", None) if sender else None,
        "text": text,
    }
    append_event({**base_record, "event": "received"})
    print(f"收到 Telegram {route.upper()} 訊號: {event.chat_id}:{event.id}")

    if route == "h2":
        if event.date:
            arrival_age = (received_at - event.date).total_seconds()
            relay_delay = (datetime.now(TZ) - received_at).total_seconds()
            print(f"H2 訊息 #{event.id} 抵達已過 {arrival_age:.2f} 秒，轉送服務寫入耗時 {relay_delay:.2f} 秒",
                  flush=True)
        await relay_to_discord(base_record, text)
        return

    h_new_transition = False
    try:
        if route == "h":
            h_new_transition = (
                _latest_h_event_position() != parse_h_direction(text)
                and not _event_key_exists(H_POSITION_EVENT_PATH, f"{event.chat_id}:{event.id}")
            )
        recorded = (
            record_h_signal(text, received_at, f"{event.chat_id}:{event.id}")
            if route == "h"
            else record_ef_signal(text, received_at, f"{event.chat_id}:{event.id}")
        )
        record_detail = "recorded" if recorded else "unrecognized signal format"
    except (OSError, ValueError, csv.Error) as exc:
        recorded = False
        record_detail = f"{type(exc).__name__}: CSV recording failed"
    append_event({
        **base_record,
        "event": "csv_record",
        "recorded": recorded,
        "detail": record_detail,
    })
    print(
        f"{route.upper()} CSV {'記錄完成' if recorded else '格式無效，未寫入'}: "
        f"{event.chat_id}:{event.id} ({record_detail})"
    )

    discord_content = text
    if route == "ef" and recorded:
        # Capture this event's portfolio before yielding to the next signal.
        net_position = sum(_latest_ef_event_positions().values())
        async with _ef_lookup_lock:
            discord_content = await asyncio.to_thread(
                build_ef_discord_message, text, received_at, net_position=net_position
            ) or text
    elif route == "h":
        try:
            observation = (
                await asyncio.to_thread(
                    build_h3_strategy_notice,
                    parse_h_direction(text),
                    new_transition=h_new_transition,
                )
                if recorded and parse_h_event_direction({**base_record, "event": "received"}) is not None
                else "【H3｜訊號待核對】本次訊號記錄或來源待核對，僅轉送原文。"
            )
        except Exception:
            # Keep delivering the original signal even if the observer fails.
            observation = "【H3｜通知待核對】附註產生失敗，僅轉送原文。"
        discord_content = f"{text}\n\n{observation}"
    await relay_to_discord(base_record, discord_content)


async def monitor_signal_health() -> None:
    # A legacy container may still lack the new bind mount. Keep receiving TG.
    try:
        from signal_monitor.health_alerts import monitor
        await monitor(RECORDS_DIR, client.is_connected,
                      lambda text: send_discord_notice(RELAY_WEBHOOK_URL, text))
    except Exception as exc:
        print(f"訊號健康監控未運行，請檢查部署與掛載：{type(exc).__name__}", flush=True)


async def relay_main() -> None:
    print("=== Telegram H/EF 原始訊號接收與 Discord 轉送服務 ===")
    print(f"記錄檔: {EVENT_LOG_PATH}")
    print(f"EF CSV: {EF_SIGNAL_LOG_PATH}")
    print(f"H CSV: {H_TRADE_LOG_PATH}")
    print(f"H2 CSV: {H2_TRADE_LOG_PATH}")
    print(f"H position events: {H_POSITION_EVENT_PATH}")
    print(f"EF position events: {EF_POSITION_EVENT_PATH}")
    print(f"本機 Signal.log: {CONSULTANT_SIGNAL_LOG_PATH}")
    print(f"H3/H2/EF -> {RELAY_WEBHOOK_ENV}")
    print("策略計算與券商下單：停用")
    startup_notifications_sent = os.getenv("TELEGRAM_RELAY_SKIP_STARTUP_NOTICE") == "1"
    watcher = asyncio.create_task(monitor_consultant_signal_log())
    history = asyncio.create_task(monitor_trade_history())
    health = asyncio.create_task(monitor_signal_health())
    try:
        while True:
            try:
                await client.start()
                print("Telethon 已連線，開始接收 H/EF 訊號...")
                if not startup_notifications_sent:
                    await asyncio.to_thread(send_startup_notifications)
                    startup_notifications_sent = True
                await client.run_until_disconnected()
            except (ConnectionError, OSError, TimeoutError) as exc:
                print(
                    f"Telegram 連線中斷：{type(exc).__name__}，"
                    f"{RECONNECT_DELAY_SECONDS} 秒後重連"
                )
                await asyncio.sleep(RECONNECT_DELAY_SECONDS)
    except KeyboardInterrupt:
        print("收到停止指令，結束接收。")
    finally:
        watcher.cancel()
        history.cancel()
        health.cancel()
        await asyncio.gather(watcher, history, health, return_exceptions=True)


def main() -> None:
    try:
        asyncio.run(relay_main())
    except KeyboardInterrupt:
        print("收到停止指令，結束接收。")


if __name__ == "__main__":
    main()
