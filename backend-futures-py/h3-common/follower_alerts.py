"""Best-effort Discord diagnostics for the three independent H3 followers."""
from datetime import datetime, timedelta, timezone
import time

from runtime import LedgerError, signal
from h_core import TradingError
from shioaji_tmf_target import BrokerOrderError


class FollowerAlerts:
    def __init__(self, label, simulation, notify):
        self.prefix = f'【{label}｜H3跟單異常｜{"模擬" if simulation else "正式"}】'
        self.notify = notify
        self.current = None
        self.last = {}

    def _send(self, reason, *, event=None, repeat=False):
        # Never forward SDK exception strings, journal text, IDs or credentials.
        detail = ''
        if isinstance(event, dict):
            direction = {1: '多', -1: '空', 0: '空手'}.get(event.get('direction'), '未知')
            detail = f'訊號方向 {direction}。'
        now = time.monotonic()
        if not repeat and now - self.last.get(reason, -float('inf')) < 60:
            return
        if self.notify(self.prefix + detail + reason) is not False and not repeat:
            self.last[reason] = now

    def reconnecting(self):
        try:
            self._send('訊號執行遇到異常，正在重連核對，仍可能自動重試。請先確認委託與庫存。',
                       event=self.current, repeat=True)
        except Exception:
            print('H3 重連通知失敗', flush=True)

    def ignored(self, event, store):
        # Only a valid but stale signal warrants an alert. Do not change consumption.
        try:
            if not isinstance(event, dict):
                return
            received = datetime.fromisoformat(event['received_at'])
            if received.tzinfo is None:
                received = received.replace(tzinfo=timezone(timedelta(hours=8)))
            if (datetime.now(timezone.utc) - received).total_seconds() <= 30:
                return
            parsed = signal(event, now=received)
            if parsed and not store.db.execute('SELECT 1 FROM signals WHERE id=?', (parsed[0],)).fetchone():
                self._send('訊號已超過 30 秒，未繼續執行。請核對委託與庫存。', event=event, repeat=True)
        except (KeyError, TypeError, ValueError):
            return
        except Exception:
            print('H3 逾時通知失敗', flush=True)

    def failure(self, exc, pending):
        try:
            phase = {'flatten': '平倉', 'entry': '進場'}.get((pending or {}).get('phase'), '')
            # A reconnect can wrap the original rejection in a reconciliation error.
            cause = exc
            reason = '連線或監控中斷，請查閱服務日誌。'
            if isinstance(exc, (LedgerError, TradingError)):
                reason = '交易或帳本核對異常，請查閱服務日誌。'
            for _ in range(6):
                if cause is None:
                    break
                text = str(cause)
                if ('保證金' in text and '不足' in text) or 'insufficient margin' in text.lower():
                    reason = '券商回報保證金不足。'
                    break
                if '訊號已超過30秒' in text:
                    reason = '訊號逾時，未繼續執行。'
                    break
                if '永豐委託失敗' in text:
                    reason = '券商拒單。'
                    break
                if isinstance(cause, BrokerOrderError):
                    reason = '委託或成交核對失敗。'
                if '連線中斷' in text:
                    reason = '券商連線中斷。'
                cause = cause.__cause__ or cause.__context__
            if pending:
                reason += f'{phase}委託待核對，後續訊號可能受阻。'
            elif self.current is not None:
                reason += '本次訊號處理中斷。'
            self._send(reason + '請先確認券商委託、成交與庫存。',
                       event=self.current, repeat=self.current is not None)
        except Exception:
            print('H3 異常通知失敗', flush=True)
        finally:
            self.current = None
