"""Discord alerts in the relay process. Routers remain offline and read-only."""
import asyncio
from datetime import datetime
import json
from zoneinfo import ZoneInfo


TAIPEI = ZoneInfo("Asia/Taipei")
WARN_SECONDS = 3
STALE_SECONDS = 10
LOCAL = "concord_sqlite"
TG = "telegram"
LABEL = {LOCAL: "康和 SQLite", TG: "Telegram 備援"}


def read_health(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        checked = datetime.fromisoformat(data["checked_at"])
        if not checked.tzinfo or not isinstance(data["errors"], dict):
            return None
        for field in ("error_since", "sqlite_errors"):
            if not isinstance(data.get(field, {}), dict):
                return None
        for value in data.get("error_since", {}).values():
            if not datetime.fromisoformat(value).tzinfo:
                return None
        if all(isinstance(v, dict) for v in data.get("sqlite_errors", {}).values()):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


class SourceWatch:
    def __init__(self, strategy, started):
        self.strategy = strategy
        self.last_check = started
        self.since = {}
        self.warned = set()
        self.stale = False

    def update(self, data, connected, now):
        messages = []

        def emit(icon, title, body):
            messages.append(f"{icon}【{self.strategy.upper()}｜{title}】\n"
                            f"台北 {now:%m/%d %H:%M:%S}　{body}")

        if data:
            checked = datetime.fromisoformat(data["checked_at"])
            self.last_check = max(self.last_check, checked)
        if (now - self.last_check).total_seconds() >= STALE_SECONDS:
            if not self.stale:
                emit("🚨", "路由器健康紀錄逾時", "已逾 10 秒未更新，請檢查訊號服務。")
                self.stale = True
            return messages
        if not data or (now - checked).total_seconds() >= STALE_SECONDS:
            return messages
        if self.stale:
            emit("✅", "路由器恢復更新", "已重新讀到健康紀錄。")
            self.stale = False

        failed = set(data["errors"]).intersection(LABEL)
        if not connected:
            failed.add(TG)
        recovered = []
        for name in LABEL:
            if name in failed:
                if name not in self.since:
                    since = data.get("error_since", {}).get(name)
                    self.since[name] = datetime.fromisoformat(since) if since else now
            elif name in self.since:
                duration = (now - self.since.pop(name)).total_seconds()
                if name in self.warned:
                    self.warned.remove(name)
                    recovered.append(f"{LABEL[name]} 已恢復，異常約 {duration:.1f} 秒")
        if recovered:
            remaining = "、".join(LABEL[k] for k in LABEL if k in failed)
            suffix = f"；{remaining} 仍異常" if remaining else ""
            emit("✅", "訊號來源恢復", "；".join(recovered) + suffix + "。")

        def describe(name):
            detail = data.get("sqlite_errors", {}).get(name, {})
            code = detail.get("sqlite_errorname")
            reason = f" {code} ({detail.get('sqlite_errorcode')})" if code else ""
            if name == TG and not connected:
                reason += " 連線中斷"
            return f"{LABEL[name]}{reason}，已持續 {(now-self.since[name]).total_seconds():.1f} 秒"

        if len(failed) == 2 and self.warned != failed:
            self.warned = failed.copy()
            emit("🚨", "雙來源同時異常", "；".join(map(describe, LABEL)) + "。可能漏接訊號，請立即檢查。")
        elif len(failed) == 1:
            name = next(iter(failed))
            # A stalled router must not turn one transient error into a
            # sustained source outage. Only count time confirmed by polls.
            observed = now if name == TG and not connected else checked
            if name not in self.warned and (observed-self.since[name]).total_seconds() >= WARN_SECONDS:
                self.warned.add(name)
                emit("⚠️", "訊號來源異常", describe(name) + "。請檢查訊號來源。")
        return messages


def deliver(directory, strategy, message, send):
    try:
        delivered, detail = send(message)
    except Exception as exc:
        delivered, detail = False, type(exc).__name__
    print(f"{message} Discord={'sent' if delivered else 'failed'}", flush=True)
    record = dict(at=datetime.now(TAIPEI).isoformat(), delivered=delivered,
                  detail=detail, message=message)
    try:
        with (directory / f"{strategy}_signal_alerts.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        print("訊號異常通知紀錄寫入失敗", flush=True)


async def monitor(directory, connected, send):
    queue = asyncio.Queue(maxsize=100)

    async def worker():
        while True:
            strategy, message = await queue.get()
            await asyncio.to_thread(deliver, directory, strategy, message, send)

    sender = asyncio.create_task(worker())
    watches = {key: SourceWatch(key, datetime.now(TAIPEI)) for key in ("h2", "h3")}
    print("H2／H3 訊號健康監控啟動", flush=True)
    try:
        while True:
            for key, watch in watches.items():
                data = await asyncio.to_thread(read_health, directory / f"{key}_signal_health.json")
                for message in watch.update(data, connected(), datetime.now(TAIPEI)):
                    try:
                        queue.put_nowait((key, message))
                    except asyncio.QueueFull:
                        print("訊號異常通知佇列已滿", flush=True)
            await asyncio.sleep(0.2)
    finally:
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)
