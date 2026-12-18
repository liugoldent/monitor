"""Daily Taipei breaks between H3 broker checks."""
from datetime import datetime, time
from time import sleep

from ef_trade_runtime import now_local


BREAKS = ((time(5, 15), time(8, 30)), (time(14), time(14, 45)))


def wait_for_checks():
    """Wait before starting a check, leaving in-flight orders uninterrupted."""
    while True:
        now = now_local()
        for start, end in BREAKS:
            if start <= now.time() < end:
                resume = datetime.combine(now.date(), end)
                sleep(min(60, (resume - now).total_seconds()))
                break
        else:
            return
