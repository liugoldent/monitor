"""TAIFEX TXO scheduled last trading days, Taipei dates. No network or SDK.

https://www.taifex.com.tw/file/taifex/CHINESE/4/2026Calendar.pdf
https://www.taifex.com.tw/file/taifex/CHINESE/4/2027Calendar.pdf
Include monthly (green) and Wednesday/Friday (red/yellow corner) markers.
Apply subsequent exchange changes here. Unknown dates never permit login.
"""
from datetime import date


_MONTHS = {
    2026: (
        (2, 7, 9, 14, 16, 21, 23, 28, 30),
        (4, 6, 11, 23, 25),
        (2, 4, 6, 11, 13, 18, 20, 25, 27),
        (1, 7, 8, 10, 15, 17, 22, 24, 29),
        (4, 6, 8, 13, 15, 20, 22, 27, 29),
        (3, 5, 10, 12, 17, 22, 24, 26),
        (1, 3, 8, 10, 15, 17, 22, 24, 29, 31),
        (5, 7, 12, 14, 19, 21, 26, 28),
        (2, 4, 9, 11, 16, 18, 23, 29, 30),
        (2, 7, 12, 14, 16, 21, 23, 28, 30),
        (4, 6, 11, 13, 18, 20, 25, 27),
        (2, 4, 9, 11, 16, 18, 23, 28, 30),
    ),
    2027: (
        (4, 6, 8, 13, 15, 20, 22, 27, 29),
        (11, 12, 17, 19, 24, 26),
        (3, 5, 10, 12, 17, 19, 24, 26, 31),
        (2, 7, 9, 14, 16, 21, 23, 28),
        (3, 5, 7, 12, 14, 19, 21, 26, 28),
        (2, 4, 10, 11, 16, 18, 23, 25, 30),
        (2, 7, 9, 14, 16, 21, 23, 28, 30),
        (4, 6, 11, 13, 18, 20, 25, 27),
        (1, 3, 8, 10, 16, 17, 22, 24, 29),
        (1, 6, 8, 13, 15, 20, 22, 27, 29),
        (3, 5, 10, 12, 17, 19, 24, 26),
        (1, 3, 8, 10, 15, 17, 22, 27, 29),
    ),
}

EXPIRIES = frozenset(date(year, month, day)
                     for year, months in _MONTHS.items()
                     for month, days in enumerate(months, 1)
                     for day in days)

# TAIFEX 115/116 年期貨集中交易市場開（休）市日期表，包括春節前無交易日。
_CLOSED = {
    2026: {101, 212, 213, 216, 217, 218, 219, 220, 227, 403, 406, 501,
           619, 925, 928, 1009, 1026, 1225},
    2027: {101, 202, 203, 204, 205, 208, 209, 210, 301, 405, 406, 430,
           609, 915, 928, 1011, 1025, 1224, 1231},
}


def trading_day(day):
    return (day.weekday() < 5 and day.year in _CLOSED
            and day.month*100 + day.day not in _CLOSED[day.year])
