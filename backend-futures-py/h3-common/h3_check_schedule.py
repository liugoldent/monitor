"""Daily Taipei breaks between H3 broker checks."""
from datetime import datetime, time
from time import sleep

from ef_trade_runtime import now_local


BREAKS = ((time(5, 15), time(8, 30)), (time(14), time(14, 45)))
# Each monitor runs in its own process. Keep the pending notice across
# reconnects, including waits in the supervisor before a broker exists.
_pending_resume = None


def wait_for_checks():
    """Wait before starting a check, leaving in-flight orders uninterrupted."""
    global _pending_resume
    while True:
        now = now_local()
        for start, end in BREAKS:
            if start <= now.time() < end:
                resume = datetime.combine(now.date(), end)
                _pending_resume = resume
                sleep(min(60, (resume - now).total_seconds()))
                break
        else:
            return


def notify_resumed(notify, account):
    """Called only when the monitor is ready to read signals again."""
    global _pending_resume
    if _pending_resume is None:
        return
    resume = _pending_resume
    _pending_resume = None
    try:
        message = (f'✅【{account}｜已恢復訊號監控】\n'
                   f'台北時間 {resume:%Y-%m-%d %H:%M} 休息結束\n'
                   f'券商連線檢查通過，於 {now_local():%H:%M:%S} 恢復監控。')
        notify(message)
    except Exception:
        # A broken notifier must not take the trading loop down or flood it.
        print(f'【{account}】恢復監控通知失敗', flush=True)
