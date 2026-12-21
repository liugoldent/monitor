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
