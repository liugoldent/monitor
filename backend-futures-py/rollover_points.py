"""Adjust only TradingView marks and exits of positions open at the switch."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path

TAIPEI = timezone(timedelta(hours=8))
DATA_DIR = Path(__file__).resolve().parent / "tv_doc"


def timestamp(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("/", "-"))
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=TAIPEI)).timestamp()
    return value


def read_setting(directory):
    path = directory / "換月.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        points = Decimal(str(data["換月點數"]))
        if not points.is_finite():
            raise ValueError("換月點數必須是有限數字")
        if points:
            return timestamp(datetime.fromisoformat(data["生效時間"])), points
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, KeyError, InvalidOperation) as exc:
        print(f"【換月】設定無效，本次不套用新修正：{exc}", flush=True)
    return None, Decimal(0)


class RolloverPoints:
    def __init__(self, directory, *, live_only=False):
        self.start, self.points = read_setting(directory)
        self.path = directory / "換月紀錄.json"
        self.history = {}
        if not live_only and self.path.exists():
            self.history = json.loads(self.path.read_text(encoding="utf-8-sig"))
        self.changed = False

    def adjustment(self, entered, at, key=None, *, remember=False):
        saved = self.history.get(key)
        if saved and timestamp(saved["出場時間"]) == timestamp(at):
            return Decimal(saved["點數"])
        if self.points and entered is not None and timestamp(entered) < self.start <= timestamp(at):
            if remember:
                self.history[key] = {"點數": str(self.points), "出場時間": at.isoformat()}
                self.changed = True
            return self.points
        return Decimal(0)
