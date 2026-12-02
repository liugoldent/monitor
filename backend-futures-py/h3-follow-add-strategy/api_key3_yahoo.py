"""Read a time-stamped micro TAIEX futures trade from Yahoo Taiwan."""
from datetime import datetime
import json
import re
import time

import requests

from api_key3_replay import SnapshotUnavailable
from strategy import number

YAHOO_MONTH_CODES = 'FGHJKMNQUVXZ'
QUOTE_DATA = re.compile(r'"quote"\s*:\s*\{\s*"data"\s*:\s*')
HEADERS = {
    'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                   'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'),
    'Accept-Language': 'zh-TW,zh;q=0.9',
    'Cache-Control': 'no-cache',
}


def yahoo_quote(contract_code, max_age):
    contract = re.fullmatch(r'TMF([A-L])([0-9])', contract_code)
    if contract is None:
        raise SnapshotUnavailable('Yahoo 無法對應指定月份微台')
    month, year = contract.groups()
    symbol = f'WTM{YAHOO_MONTH_CODES[ord(month) - ord("A")]}{year}'
    try:
        response = requests.get(f'https://tw.stock.yahoo.com/quote/{symbol}',
                                headers=HEADERS, timeout=(1, 2))
        response.raise_for_status()
    except requests.RequestException as exc:
        raise SnapshotUnavailable(f'Yahoo {symbol} 行情查詢失敗（{type(exc).__name__}）') from exc

    try:
        page = response.text
        start = page.index('"QuoteFundamental"')
        match = QUOTE_DATA.search(page, start, start + 1000)
        if match is None:
            raise ValueError('quote data missing')
        quote, _ = json.JSONDecoder().raw_decode(page, match.end())
        if (quote['symbol'] != symbol or quote['exchange'] != 'TFE'
                or quote['exchangeDataDelayedBy'] != 0):
            raise SnapshotUnavailable(f'Yahoo {symbol} 商品不符或報價有延遲')
        price = number(quote['price']['raw'], positive=True)
        trade_time = datetime.fromisoformat(quote['regularMarketTime'].replace('Z', '+00:00'))
        if trade_time.tzinfo is None:
            raise ValueError('timezone missing')
        quoted = trade_time.timestamp()
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise SnapshotUnavailable(f'Yahoo {symbol} 成交價或時間格式無效') from exc
    captured = time.time()
    if not 0 <= captured - quoted <= max_age:
        raise SnapshotUnavailable(f'Yahoo {symbol} 成交時間超出有效範圍')
    return contract_code, price, quoted, captured, 'yahoo'
