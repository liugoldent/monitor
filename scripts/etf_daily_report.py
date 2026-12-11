#!/usr/bin/env python3
"""Render a dated ETF research snapshot from verified holdings and ToAlpha pages."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from html import escape
import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from math import ceil
from pathlib import Path
from statistics import median, mean
from threading import Event, Lock
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from lxml import html
from pypdf import PdfReader
from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import A2, A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Paragraph, Table, TableStyle


BASE = "https://toalpha.tw"
HOLDINGS_URL = "https://www.cmoney.tw/etf/tw/{fund}/fundholding"
SINGLE_FUND_LABEL = "00981A"
POOL_FUNDS = (SINGLE_FUND_LABEL, "00982A", "00991A", "00406A", "00992A")
POOL_LABEL = "主動式 ETF 選股池"
NUM = r"[+\-−]?[0-9][0-9,]*(?:\.[0-9]+)?"
SECTIONS = ("main", "estimates", "valuation", "eps", "technical")
CYCLICAL = {"2002", "1802", "2408", "2637", "2618", "5347", "2303"}


def compact(text):
    return " ".join(text.replace("\u200b", "").split())


def number(text):
    match = re.search(NUM, str(text))
    return float(match[0].replace(",", "").replace("−", "-")) if match else None


def capture(text, pattern):
    match = re.search(pattern, text, re.M)
    return match[1] if match else ""


def relative(a, b):
    return (a / b - 1) * 100 if a is not None and b else None


def numeric(value, precision=2):
    if value is None:
        return "未取得"
    return f"{value:,.{precision}f}".rstrip("0").rstrip(".") if precision else f"{value:,.0f}"


def percent(value):
    return f"{value:+.1f}%" if value is not None else "未估"


def price(value):
    if value is None:
        return "未估"
    return numeric(value, 2 if value < 100 else (1 if value < 1000 else 0))


def remaining_drop(close, target):
    drop = max(close - target, 0)
    return drop, drop / close


def drop_percent(share):
    if not share:
        return "0%"
    return "<0.1%" if share < .001 else f"{share:.1%}"


def distance_to_entry(close, target, lower=None):
    if target is None or not close:
        return "距收盤跌幅待估"
    if lower is not None and close < lower:
        return "收盤已低於可買區間，待重估"
    drop, share = remaining_drop(close, target)
    if not drop:
        return "已到價（0 元／0%）"
    lead = "到區間上緣還要跌" if lower is not None and lower < target else "還要跌"
    return f"{lead} {numeric(drop)} 元（{drop_percent(share)}）"


def level(value):
    unit = 10 if value >= 1000 else (5 if value >= 500 else (1 if value >= 100 else 0.1))
    return round(value / unit) * unit


def stock_price_floor(value, day, listing):
    # TWSE lowers the NT$1,000+ tick from NT$5 to NT$1 on 2027-07-05.
    high_tick = "1" if listing == "上市" and day >= "2027-07-05" else "5"
    bands = ((1000, high_tick), (500, "1"), (100, ".5"), (50, ".1"), (10, ".05"), (0, ".01"))
    tick = next(Decimal(step) for floor, step in bands if value >= floor)
    return float(value // tick * tick)


class Page:
    def __init__(self, location, cached=""):
        self.raw = html.parse(str(location)).getroot() if location.exists() else None
        self.rows = []
        self.title = ""
        self.text = ""
        if self.raw is not None:
            for line in self.raw.xpath("//tr"):
                row = [compact(cell.text_content()) for cell in line.xpath("./th|./td")]
                if row:
                    self.rows.append(row)
            self.title = self.raw.findtext(".//title") or ""
            self.text = "\n".join(compact(n.text_content()) for n in self.raw.xpath(
                "//h1|//h2|//h3|//div[not(div) and not(table) and not(script)]|//p|//tr"))
        else:
            self.title = cached.strip().splitlines()[0] if cached.strip() else ""
            lines = [re.sub(r"^L\d+:\s*", "", line) for line in cached.splitlines()]
            self.text = "\n".join(lines)
            self.rows = [[cell.strip() for cell in line.split("|")] for line in lines
                         if " | " in line and not re.match(r"^\s*---", line)]

    def row(self, key):
        return next((r for r in self.rows if r[0].startswith(key)), [])

    def data(self, key):
        vals = self.row(key)
        return number(vals[1]) if len(vals) > 1 else None

    def payload(self, name):
        if self.raw is None:
            return []
        for script in self.raw.xpath("//script[not(@src)]"):
            source = script.text or ""
            marker = f'\\"{name}\\":['
            if marker not in source:
                continue
            outer = re.fullmatch(r"self\.__next_f\.push\((.*)\)\s*", source, re.S)
            if not outer:
                continue
            try:
                value = json.loads(outer[1])[1]
                start = value.index(f'"{name}":[') + len(name) + 3
                return json.JSONDecoder().raw_decode(value[start:])[0]
            except (ValueError, IndexError, TypeError):
                continue
        return []


def field(row, offset):
    return number(row[offset]) if len(row) > offset else None


def forecast(pages, year):
    estimates, eps = pages["estimates"], pages["eps"]
    est = estimates.row(f"{year}E")
    annual = eps.row(f"{year} 預估")
    old_annual = eps.row(f"{year - 1} 預估")
    sales = field(annual, 3)
    old_sales = field(old_annual, 3)
    if sales is None or old_sales is None:
        header = estimates.row("項目")
        rev = estimates.row("營業收入")
        if f"{year}預估" in header:
            sales = sales or field(rev, header.index(f"{year}預估"))
        if f"{year - 1}預估" in header:
            old_sales = old_sales or field(rev, header.index(f"{year - 1}預估"))
    consensus = field(est, 1) or field(annual, 1)
    if consensus is None:
        val = pages["valuation"].row("前瞻本益比(下年度共識")
        if val and str(year) in val[0]:
            consensus = number(capture(val[0], rf"共識 EPS\s*({NUM})"))
    bounds = re.findall(NUM, est[6]) if len(est) > 6 else []
    snapshot = capture(eps.text, r"共識預估\((\d{4}-\d\d-\d\d)\)")
    return dict(eps=consensus, sales=sales, old_sales=old_sales,
                growth=field(est, 2) or field(annual, 2), low=number(bounds[-1]) if bounds else None,
                high=number(bounds[0]) if bounds else None, date=snapshot)


def history(row):
    if len(row) < 5:
        return None
    bands = [number(x) for x in re.findall(rf"({NUM})\s*(?:x|倍)", row[2])]
    mid = field(row, 4)
    if len(bands) != 2 or not mid or not 0 < bands[0] <= mid <= bands[1]:
        return None
    return dict(low=bands[0], high=bands[1], mid=mid, percentile=field(row, 3))


def chips_and_technicals(pages, close, day):
    technical = pages["technical"]
    bars = [b for b in technical.payload("bars") if b.get("time", "") <= day and b.get("close")]
    chips = [b for b in technical.payload("chips") if b.get("time", "") <= day]
    if bars and bars[-1].get("time") != day:
        bars = []
    if chips and chips[-1].get("time") != day:
        chips = []
    ma20 = mean(b["close"] for b in bars[-20:]) if len(bars) >= 20 else number(capture(technical.text, rf"\bMA20\s+({NUM})"))
    ma60 = mean(b["close"] for b in bars[-60:]) if len(bars) >= 60 else number(capture(technical.text, rf"\bMA60\s+({NUM})"))
    fgn = sum(b.get("fgn") or 0 for b in chips[-5:]) if len(chips) >= 5 else pages["main"].data("外資五日累計")
    trust = sum(b.get("trust") or 0 for b in chips[-5:]) if len(chips) >= 5 else pages["main"].data("投信五日累計")
    pivots, atr = [], None
    if len(bars) >= 21 and abs((bars[-1]["close"] / close) - 1) < .001:
        recent = bars[-62:]
        pivots = [(b["low"], b["time"]) for i, b in enumerate(recent[2:-2], 2)
                  if b.get("low") and b["low"] <= min(k["low"] for k in recent[i-2:i+3] if k.get("low"))]
        pairs = zip(bars[-14:], bars[-15:-1])
        atr = mean(max(b["high"] - b["low"], abs(b["high"] - prev["close"]),
                       abs(b["low"] - prev["close"])) for b, prev in pairs)
    return dict(ma20=ma20, ma60=ma60, fgn=fgn, trust=trust, pivots=pivots, atr=atr)


def scenarios_for(item, pages, year, overrides):
    ref = item["forward"]
    multiple = "本益比"
    earnings = item["forecast"]
    base = earnings["eps"]
    forward_eps = base is not None and base > 0
    own = item["own_eps"]
    explanation = "基準先用該年 EPS 共識，倍數以各股歷史區間為參考。"
    if base and base > 0 and own and own > 0 and item["id"] not in CYCLICAL | {"2891"}:
        base = min(base, (base + own) / 2)
        explanation = "基準用較保守的共識或共識與淨利率推估的平均，倍數以該股歷史區間為參考。"
    rule = overrides.get(item["id"], {})
    if "cases" in rule:
        return rule["cases"], rule["note"], multiple, rule.get("forward_eps", forward_eps)
    if item["id"] in {"2002", "1802", "2408"}:
        book = item["book"]
        book_ref = history(pages["valuation"].row("股價淨值比"))
        if not book_ref:
            monthly = {}
            for bar in pages["technical"].payload("chips"):
                stamp, pb = bar.get("time", ""), bar.get("pb")
                if stamp and stamp <= item["day"] and pb and pb > 0:
                    monthly[stamp[:7]] = pb
            levels = sorted(monthly.values())
            if len(levels) >= 12:
                book_ref = {"low": levels[int(len(levels) * .05)], "mid": median(levels),
                            "high": levels[int(len(levels) * .95)]}
        if book and book_ref:
            explanation = "獲利隨景氣波動，採每股淨值與自身月末股價淨值比中位數，兩端以中位數上下約 15% 作情境。"
            band = book_ref
            return [[book, max(band["low"], band["mid"] * .85)], [book, band["mid"]],
                    [book, min(band["high"], band["mid"] * 1.15)]], explanation, "股價淨值比", False
        explanation = "獲利隨景氣波動，歷史前瞻倍數容易受低獲利扭曲。以歷史近四季本益比做較嚴格的壓力試算。"
        ref = item["trailing"]
        if item["ttm"] and item["ttm"] > 0 and (not base or item["ttm"] <= base):
            base, forward_eps = item["ttm"], False
    if not base or base <= 0:
        base = item["ttm"]
        ref = item["trailing"]
        forward_eps = False
        explanation = "可用前瞻獲利資料有限，暫用已公布的近四季 EPS 和同口徑歷史倍數。"
    if not ref and item["trailing"]:
        ref = item["trailing"]
        explanation += " 前瞻歷史倍數缺漏，參考歷史近四季倍數。"
    if not ref or not base or base <= 0:
        return [], "可核對的獲利或倍數資料不足，先保留估值，等財報或預估補齊再判斷。", multiple, False

    mid = ref["mid"]
    low_pe = max(ref["low"], mid * .82)
    high_pe = min(ref["high"], mid * 1.15)
    low_eps = min(base * .9, earnings["low"]) if earnings["low"] and earnings["low"] > 0 else base * .85
    upper_eps = max(base, min(base * 1.18, earnings["eps"] or base * 1.05))
    if item["id"] in CYCLICAL:
        upper_eps = min(upper_eps, base * 1.05)
        explanation += " 景氣循環股採較窄的樂觀獲利假設。"
    if ref["mid"] > 45 and ref["high"] / ref["mid"] > 2.5:
        explanation += " 歷史估值分散，樂觀倍數以中位數上方約 15% 為限。"
    return [[low_eps, low_pe], [base, mid], [upper_eps, high_pe]], explanation, multiple, forward_eps


def make_item(holding, raw, fallback, day, overrides):
    code = holding["id"]
    pages = {k: Page(raw / f"{code}_{k}.html", fallback.get(f"{code}_{k}", "")) for k in SECTIONS}
    main, val, eps, tech = [pages[k] for k in ("main", "valuation", "eps", "technical")]
    matching = [p for p in pages.values() if f"({code})" in p.title and "ToAlpha" in p.title]
    if not matching:
        return None
    quotes = [p for p in pages.values() if day in p.text or day.replace("-", "/") in p.text]
    close = main.data("收盤") if main in quotes else None
    if close is None:
        for page in quotes:
            close = number(capture(page.text, rf"現價\s*({NUM})")) or number(capture(
                page.text, rf"^({NUM})\s+[\d,]+\s*成交張數"))
            if close is not None:
                break
    if close is None:
        chart = tech.payload("bars")
        close = next((b["close"] for b in reversed(chart) if b.get("time") == day), None)
    open_price = main.data("開盤") if main in quotes else None
    trade_date = capture(main.text, r"最後更新\s*(\d{4}-\d\d-\d\d)") or day
    change = main.data("漲跌幅") if main in quotes else None
    if change is None:
        for page in quotes:
            change = number(capture(page.text, r"\(([+\-−][\d.]+)%\)\s*最後更新"))
            if change is not None:
                break
    year, month = int(day[:4]), int(day[5:7])
    target_year = year + int(month >= 7)
    newest_month = next((r for r in main.rows if re.fullmatch(r"20\d\d/\d\d", r[0]) and len(r) >= 4), [])
    qrows = [r for r in eps.rows if re.fullmatch(r"20\d\dQ[1-4]", r[0]) and len(r) >= 8]
    quarter = qrows[0] if qrows else []
    quarter_eps = field(quarter, 1) or main.data("單季 EPS(元)")
    ttm = field(quarter, 3) or main.data("近四季 EPS(元)")
    margin = field(quarter, 8)
    if margin is None:
        margin = main.data("淨利率")
    qnet = field(quarter, 4)
    latest_shares = main.data("已發行普通股")
    share_basis = "依近期股數粗估"
    if latest_shares:
        shares = latest_shares / 100_000
    elif qnet and quarter_eps and qnet / quarter_eps > 0:
        shares = qnet / quarter_eps
        share_basis = "股數以最新季歸母淨利除以單季 EPS 估回"
    else:
        shares = None
    f = forecast(pages, target_year)
    own_eps = f["sales"] * margin / 100 / shares if f["sales"] and margin is not None and shares else None
    forward = history(val.row("前瞻本益比(下年度共識" if month >= 7 else "前瞻本益比(本年度共識"))
    trailing = history(val.row("本益比(近四季)"))
    book = main.data("每股淨值")
    if book is None and close:
        pb = number(capture(main.text, rf"本益比\s*({NUM})\s*股價淨值比"))
        if pb and pb > 0:
            book = close / pb
    item = {**holding, "close": close, "trade_date": trade_date, "change": change,
            "open": open_price, "day": day, "year": target_year, "month": newest_month[0] if newest_month else "",
            "listing": capture(main.text, r"台灣\s*·\s*(上市|上櫃|興櫃)\s*·"),
            "month_rev": field(newest_month, 1), "month_yoy": field(newest_month, 3),
            "quarter": quarter[0] if quarter else "", "qeps": quarter_eps, "qyoy": field(quarter, 2),
            "ttm": ttm, "margin": margin, "before_margin": field(qrows[1], 8) if len(qrows) > 1 else None,
            "op_margin": field(quarter, 7), "quarter_cash": field(quarter, 5),
            "forecast": f, "own_eps": own_eps, "share_basis": share_basis,
            "forward": forward, "trailing": trailing, "book": book,
            "valuation_review": overrides.get(code, {}).get("valuation_review")}
    verified = overrides.get(code, {}).get("verified_financials", {})
    if verified.get("quarter") == item["quarter"]:
        for field_name in ("qeps", "qyoy", "ttm"):
            if field_name in verified:
                item[field_name] = verified[field_name]
    cases, note, multiple, forward_eps = scenarios_for(item, pages, target_year, overrides)
    item.update(cases=cases, note=note, multiple=multiple, forward_eps=forward_eps,
                market=chips_and_technicals(pages, close, day) if close else {})
    return item


def trade_plan(item, overrides):
    close, cases = item["close"], item["cases"]
    if not cases or not close:
        return "待補資料", "觀望", None, None, "等可驗證的資料補齊再評估。"
    fair = cases[1][0] * cases[1][1]
    difference = relative(fair, close)
    if difference > 12:
        verdict, action = "便宜", "等承接再評估"
    elif difference < -10:
        verdict, action = "偏貴", "觀望或評估減碼"
    elif difference < -1:
        verdict, action = "合理偏貴", "等回檔"
    else:
        verdict, action = "合理", "等回檔"
    if item["id"] in overrides and overrides[item["id"]].get("entry"):
        rule = overrides[item["id"]]
        return rule.get("verdict", verdict), rule.get("action", action), rule["entry"], rule["stop"], rule["trigger"]

    # A price below a valuation model is useful only if a nearby setup and loss budget exist.
    entry = level(fair * .85)
    if difference > 12 and close <= entry:
        entry = close
    support = [(p, stamp) for p, stamp in item["market"].get("pivots", []) if .88 * entry <= p < entry]
    if support:
        pivot, stamp = max(support)
        cushion = max(entry * .012, (item["market"].get("atr") or 0) * .25)
        stop = level(pivot - cushion)
        if stop < entry * .9:
            stop = level(entry * .9)
            note = f"前低 {price(pivot)} 距買價過遠，約 10% 為規劃上限，等更近的新支撐成形。"
        else:
            note = f"以 {stamp[5:]} 低點 {price(pivot)} 下方留緩衝。待回測有承接後才評估。"
    else:
        stop = level(entry * .93)
        note = "尚待確認觀察價附近的支撐，約 7% 作為暫定風險距離，進場前依新的波段低點重算。"
    return verdict, action, entry, stop, note


def entry_plan(item):
    _, _, entry, stop, _ = item["trade"]
    cases = item["cases"]
    plan = {"lower": None, "buy_limit": None, "fundamentals_ready": False, "stop_supported": False}
    if len(cases) < 2:
        return dict(plan, reason="資料待補", condition="等可核對的獲利資料及估值倍數補齊，再訂觀察價和可買價。")
    if not item["close"] or not entry or not stop:
        return dict(plan, reason="資料待補", condition="等同日收盤價及停損依據確認，再訂可買價。")

    lower = level(entry * .975)
    plan["lower"] = lower
    plan["stop_supported"] = entry * .9 <= stop < lower and any(
        stop < pivot < entry for pivot, _ in item["market"].get("pivots", []))
    required = {"qeps": "單季 EPS 為正", "qyoy": "單季 EPS 年增", "month_yoy": "月營收年增",
                "quarter_cash": "單季營業現金流為正"}
    pending = [label for key, label in required.items() if item[key] is None or item[key] <= 0]
    plan["fundamentals_ready"] = not pending
    conservative, target = (eps * multiple for eps, multiple in cases[:2])
    if item["multiple"] != "本益比" or not item["forward_eps"]:
        return dict(plan, reason="前瞻獲利待補", condition="等可核對的前瞻 EPS 與本益比估值補齊，再重算保守目標及可買價。")
    if item.get("valuation_review"):
        return dict(plan, reason="前瞻估值待複核", condition=item["valuation_review"])
    if conservative <= stop:
        comparison = "低於" if conservative < stop else "等於"
        return dict(plan, reason="保守估值不高於停損", condition=f"保守估值 {price(conservative)} 元{comparison}停損 {price(stop)} 元。"
                                    "等保守估值上修，或回落後形成可重設停損的支撐，再重算可買價。")
    # Conservative target minus entry must cover entry minus stop.
    midpoint = (Decimal(str(conservative)) + Decimal(str(stop))) / 2
    ceiling = stock_price_floor(min(midpoint, Decimal(str(entry))), item["day"], item["listing"])
    if ceiling < lower or target <= entry:
        return dict(plan, reason="保守報酬小於停損風險", condition="目前觀察區的報酬空間不足。等保守估值上修，或新的支撐可重設停損，再重算可買價。")
    if pending:
        return dict(plan, reason="獲利或現金流待確認", condition=f"等確認{'、'.join(pending)}，再檢查估值和進場條件。")
    if not plan["stop_supported"]:
        return dict(plan, reason="支撐與停損待確認", condition="等觀察價附近回測有承接、形成可核對的支撐，再重算停損及可買價。")
    return dict(plan, reason="", buy_limit=ceiling, condition="股價進入區間且回測有承接時可考慮買進。獲利假設或停損變動時重算。")


def buy_candidates(items):
    candidates = []
    for item in items:
        close = item["close"]
        verdict, _, entry, stop, _ = item["trade"]
        cases = item["cases"]
        if verdict != "便宜" or item["multiple"] != "本益比" or len(cases) < 2 or not all((entry, stop, close)):
            continue
        plan = item["entry_plan"]
        if not plan["fundamentals_ready"] or not plan["stop_supported"] or item.get("valuation_review"):
            continue
        conservative, target = (eps * pe for eps, pe in cases[:2])
        lower, buy_limit = plan["lower"], plan["buy_limit"]
        if not lower <= close <= entry <= conservative or target <= entry:
            continue
        candidates.append({"id": item["id"], "name": item["name"], "lower": lower, "upper": entry, "close": close,
                           "conservative_target": conservative, "conservative_upside": relative(conservative, entry),
                           "target": target, "upside": relative(target, entry), "stop": stop,
                           "stop_loss": relative(stop, entry), "earnings_growth": item["qyoy"],
                           "forward_eps": item["forward_eps"], "year": item["year"],
                           "base_eps": cases[1][0], "base_pe": cases[1][1], "buy_limit": buy_limit,
                           "recommend_buy": buy_limit is not None and close <= buy_limit})
    return sorted(candidates, key=lambda c: (-c["conservative_upside"], -c["earnings_growth"], c["id"]))


def nearest_buy_prices(items):
    eligible = []
    for item in items:
        close = item["close"]
        lower, upper = (item["entry_plan"][key] for key in ("lower", "buy_limit"))
        if upper is None or not close or close < lower:
            continue
        drop, share = remaining_drop(close, upper)
        eligible.append({"id": item["id"], "name": item["name"], "close": close, "lower": lower, "upper": upper,
                         "drop": drop, "drop_share": share})
    return sorted(eligible, key=lambda row: (row["drop_share"], row["id"]))[:3]


def cheap_stock_review(items, ranked):
    ready = {row["id"]: row for row in ranked if row["recommend_buy"]}
    groups = {}
    for item in items:
        if item["trade"][0] != "便宜" or item["id"] in ready:
            continue
        plan = item["entry_plan"]
        label = f"{item['id']} {item['name']}"
        reason = plan["reason"]
        if plan["buy_limit"] is not None:
            if item["close"] > plan["buy_limit"]:
                reason = "等跌到可買上限"
                label += f"（{price(plan['buy_limit'])} 元）"
            else:
                reason = "價位與進場區待複核"
        if item["quarter_cash"] is not None and item["quarter_cash"] < 0:
            label += "（營業現金流為負）"
        groups.setdefault(reason, []).append(label)
    return {"ready": list(ready.values()), "waiting": groups}


def overview_price_plan(item):
    """Keep qualified entry plans; price other stocks as conditional valuation research."""
    cases = item["cases"]
    if len(cases) != 3 or any(eps * multiple <= 0 for eps, multiple in cases):
        return dict(lower=None, upper=None, stop=None, targets=[], status="資料待補")
    targets = [eps * multiple for eps, multiple in cases]
    existing = item["entry_plan"]
    if existing["buy_limit"] is not None:
        return dict(lower=existing["lower"], upper=existing["buy_limit"], stop=item["trade"][3],
                    targets=targets, status="既有方案")
    # This is a new hypothetical setup, so the old setup's stop cannot be reused.
    def floor(value):
        return stock_price_floor(Decimal(str(value)), item["day"], item["listing"])
    conservative = Decimal(str(targets[0]))
    lower, upper = (floor(conservative * factor) for factor in (Decimal(".85"), Decimal(".90")))
    stop = floor(Decimal(str(lower)) * Decimal(".93"))
    review = (item.get("valuation_review") or not item["forward_eps"] or item["multiple"] != "本益比")
    return dict(lower=lower, upper=upper, stop=stop, targets=targets,
                status="待複核*" if review else "條件試算*")


FONT = "HK-Body"
BOLD = "HK-Medium"
INK = HexColor("#172C3D")
MUTED = HexColor("#526575")
NAVY = HexColor("#112C43")
TEAL = HexColor("#146C68")
AMBER = HexColor("#8E532B")
LIGHT = HexColor("#EBF2F4")
RULE = HexColor("#D1DDE3")
PW, PH = A4
MARGIN, CONTENT = 40, PW - 80


def typography():
    pdfmetrics.registerFont(TTFont(FONT, "/System/Library/Fonts/STHeiti Light.ttc"))
    pdfmetrics.registerFont(TTFont(BOLD, "/System/Library/Fonts/STHeiti Medium.ttc"))


def draw(canvas, text, x, y, size=10, font=FONT, color=INK):
    canvas.setFont(font, size)
    canvas.setFillColor(color)
    canvas.drawString(x, y, str(text))


def text_block(text, size, leading, color):
    style = ParagraphStyle("body", fontName=FONT, fontSize=size, leading=leading,
                           wordWrap="CJK", textColor=color)
    return Paragraph(escape(str(text)).replace("\n", "<br/>"), style)


def paragraph(canvas, text, x, y, width=CONTENT, size=11, leading=17, color=INK):
    block = text_block(text, size, leading, color)
    _, height = block.wrap(width, PH)
    block.drawOn(canvas, x, y - height)
    return y - height


def section(canvas, title, body, y, leading=17, gap=24, size=11):
    draw(canvas, title, MARGIN, y, 12, BOLD, TEAL)
    y = paragraph(canvas, body, MARGIN, y - 9, leading=leading, size=size)
    return y - gap


def header(canvas, date_label, page_no, total, kind, title, subtitle, details, report_label=SINGLE_FUND_LABEL):
    canvas.setFillColor(NAVY)
    canvas.rect(0, PH - 154, PW, 154, fill=1, stroke=0)
    draw(canvas, f"{report_label}  台股盤後研究", MARGIN, PH - 47, 12, BOLD, white)
    canvas.setFont(FONT, 10)
    canvas.drawRightString(PW - MARGIN, PH - 47, date_label)
    draw(canvas, kind, MARGIN, PH - 71, 9, BOLD, HexColor("#97C7C3"))
    draw(canvas, title, MARGIN, PH - 110, 32, BOLD, white)
    draw(canvas, subtitle, MARGIN, PH - 136, 10, FONT, white)
    width = CONTENT / 3
    for i, (label, value) in enumerate(details):
        left = MARGIN + i * width
        canvas.setFillColor(LIGHT)
        canvas.roundRect(left, PH - 219, width - 6, 49, 6, fill=1, stroke=0)
        draw(canvas, label, left + 11, PH - 188, 9, FONT, MUTED)
        draw(canvas, value, left + 11, PH - 209, 14, BOLD)
    canvas.setStrokeColor(RULE)
    canvas.line(MARGIN, 53, PW - MARGIN, 53)
    draw(canvas, f"{report_label}  基本面研究  /  新台幣，報酬為股價變動", MARGIN, 32, 8, FONT, MUTED)
    canvas.setFont(FONT, 8)
    canvas.drawRightString(PW - MARGIN, 32, f"{page_no} / {total}")


def links(canvas, sources, y=68):
    x = MARGIN
    for title, url in sources:
        scale = 8.5
        draw(canvas, title, x, y, scale, FONT, TEAL)
        width = pdfmetrics.stringWidth(title, FONT, scale)
        canvas.linkURL(url, (x, y - 2, x + width, y + 9), relative=0)
        x += width + 16


def holding_source(fund):
    return fund.get("source") or HOLDINGS_URL.format(fund=fund["id"])


def table(canvas, titles, rows, y, fractions=(.16, .215, .17, .23, .225), row_height=22, highlight_row=2):
    colx = [MARGIN + 9]
    for fraction in fractions[:-1]:
        colx.append(colx[-1] + CONTENT * fraction)
    for i, row in enumerate([titles, *rows]):
        is_header = i == 0
        canvas.setFillColor(NAVY if is_header else (LIGHT if i % 2 == 0 else white))
        canvas.roundRect(MARGIN, y - row_height, CONTENT, row_height, 3, fill=1, stroke=0)
        for x, label in zip(colx, row):
            draw(canvas, label, x, y - row_height / 2 - 4, 9.5, BOLD if is_header or i == highlight_row else FONT,
                 white if is_header else INK)
        y -= row_height
    return y - 17


def stock_page(canvas, item, total, page_no, overrides, fund_count):
    tag = item["id"]
    verdict, action, entry, stop, trigger = item["trade"]
    close, cases, f = item["close"], item["cases"], item["forecast"]
    base = cases[1][0] * cases[1][1] if len(cases) > 1 else None
    canvas.bookmarkPage(tag)
    canvas.addOutlineEntry(f"{tag} {item['name']}", tag)
    positions = item["funds"]
    subtitle = (f"ETF 池 {len(positions)}／{fund_count} 檔持有   /   {action}" if fund_count > 1 else
                f"ETF 權重 {item['w']:g}%   /   {item['shares']:,} 股   /   {action}")
    header(canvas, f"{item['day']} 收盤基準", page_no, total, f"持股研究  /  {tag}", item["name"],
           subtitle, [("收盤價", price(close)), ("基本面判斷", verdict), ("基準目標與空間", f"{price(base)}  {percent(relative(base, close))}")],
           POOL_LABEL if fund_count > 1 else positions[0]["id"])
    plan = item["entry_plan"]
    lower, buy_limit = plan["lower"], plan["buy_limit"]
    watch_price = f"{price(entry)} 元" if entry is not None else "待估"
    buy_price = "目前無可買價"
    if buy_limit is not None:
        buy_price = (f"{price(lower)} - {price(buy_limit)} 元" if lower < buy_limit else f"{price(buy_limit)} 元")
    top = PH - 235
    if fund_count > 1:
        memberships = [(f"{r['id']}  {r['w']:g}%  {r['shares']:,} 股", holding_source(r)) for r in positions]
        links(canvas, memberships[:3], top)
        if len(memberships) > 3:
            links(canvas, memberships[3:], top - 13)
        top -= 13 if len(memberships) <= 3 else 26
    width = CONTENT / 2
    entry_cards = (("跌到多少先觀察", watch_price, distance_to_entry(close, entry)),
                   ("跌到多少可以買", buy_price, distance_to_entry(close, buy_limit, lower)))
    for i, (label, value, distance) in enumerate(entry_cards):
        left = MARGIN + i * width
        canvas.setFillColor(LIGHT)
        canvas.roundRect(left, top - 54, width - 6, 54, 6, fill=1, stroke=0)
        draw(canvas, label, left + 11, top - 14, 9.3, FONT, MUTED)
        draw(canvas, value, left + 11, top - 32, 13, BOLD, AMBER if value == "目前無可買價" else INK)
        draw(canvas, distance, left + 11, top - 46, 9.3, FONT, MUTED)
    y = paragraph(canvas, plan["condition"], MARGIN, top - 60, size=10, leading=14) - 15
    fwd = item["forward"]
    valuation = []
    consensus = f["eps"]
    if consensus is not None and consensus > 0 and close:
        valuation.append(f"現價前瞻本益比約 {close / consensus:.1f} 倍"
                         f"（收盤 {price(close)} 元 ÷ {item['year']} 年共識 EPS {numeric(consensus)} 元）。")
    elif consensus is not None:
        valuation.append(f"{item['year']} 年共識 EPS {numeric(consensus)} 元。")
    else:
        valuation.append("年度 EPS 共識未取得。")
    if f["date"]:
        valuation.append(f"共識預估日 {f['date']}。")
    if fwd:
        p = fwd["percentile"]
        valuation.append(f"ToAlpha 歷史前瞻本益比中位 {fwd['mid']:g} 倍"
                         f"{f'，評價頁第 {p:g} 百分位' if p is not None else ''}。")
    elif item["trailing"]:
        valuation.append(f"ToAlpha 近四季本益比的歷史中位數為 {item['trailing']['mid']:g} 倍。")
    if item["trade_date"] != item["day"] and close is not None:
        valuation.append(f"個股頁最近更新顯示 {item['trade_date']}，本表收盤另從同日資料核對。")
    if verdict == "便宜":
        valuation.append("在基準獲利假設下相對折價，仍需確認獲利和承接。")
    elif verdict == "偏貴":
        valuation.append("現價需要較高的 EPS 或本益比，估值留給下修的空間較小。")
    y = section(canvas, "目前估值", " ".join(valuation), y, leading=16, gap=18)
    summary = []
    if item["month_rev"] is not None:
        summary.append(f"{item['month']} 月營收 {numeric(item['month_rev'])} 億元，年增率 {percent(item['month_yoy'])}。")
    if item["qeps"] is not None:
        summary.append(f"{item['quarter'] or '最近公布季度'} EPS {numeric(item['qeps'])} 元"
                       + (f"，年增率 {percent(item['qyoy'])}。" if item["qyoy"] is not None else "。"))
    if item["margin"] is not None:
        margin_change = item["margin"] - item["before_margin"] if item["before_margin"] is not None else None
        label = f"歸母淨利率 {numeric(item['margin'])}%"
        summary.append(label + (f"，比前季 {margin_change:+.1f} 個百分點。" if margin_change is not None else "。"))
    if item["quarter_cash"] is not None and item["quarter_cash"] < 0 and tag != "2891":
        summary.append(f"本季營業現金流 {numeric(item['quarter_cash'])} 億元，須留意獲利轉現。")
    if f["sales"] is not None:
        summary.append(f"{item['year']} 年共識營收 {numeric(f['sales'], 0)} 億元。")
    if item["own_eps"] is not None and tag not in CYCLICAL | {"2891"}:
        summary.append(f"維持最新季淨利率可推估 EPS 約 {numeric(item['own_eps'])} 元，{item['share_basis']}。")
    if overrides.get(tag, {}).get("extra"):
        summary.append(overrides[tag]["extra"])
    y = section(canvas, "營收與獲利", "".join(summary) or "可核對的近期財報數字不完整。", y, leading=16, gap=18)

    draw(canvas, "目標價情境", MARGIN, y, 12, BOLD, TEAL)
    y -= 10
    rows = [(label, numeric(earnings), f"{numeric(pe,2)} 倍", price(earnings * pe), percent(relative(earnings * pe, close)))
            for label, (earnings, pe) in zip(("保守", "基準", "樂觀"), cases)]
    if not rows:
        rows = [("待確認", "未估", "未估", "未估", "未估")]
    names = ("情境", "每股淨值" if item["multiple"] == "股價淨值比" else "EPS 假設", item["multiple"], "估值（元）", "較收盤")
    y = table(canvas, names, rows, y)
    y = paragraph(canvas, item["note"], MARGIN, y + 5, size=9.3, leading=14, color=MUTED) - 18

    technical = item["market"]
    signals = []
    if close and technical.get("ma20"):
        signals.append(f"收盤{'高於' if close > technical['ma20'] else '低於'}月線 {price(technical['ma20'])}"
                       + (f"，季線 {price(technical['ma60'])}。" if technical.get("ma60") else "。"))
    if technical.get("fgn") is not None and technical.get("trust") is not None:
        signals.append(f"近五日外資 {technical['fgn']:+,.0f} 張、投信 {technical['trust']:+,.0f} 張。")
    if item["change"] is not None:
        signals.append(f"單日 {percent(item['change'])}。")
    y = section(canvas, "技術與籌碼", "".join(signals) or "同日技術與籌碼資料待核對。", y, leading=16, gap=18)

    checks = "若實際出貨、毛利或獲利偏離預期，先下修估值再評估部位。"
    if f["sales"] and item["margin"] is not None:
        checks = f"若營收走勢持續偏離目標月均 {numeric(f['sales']/12)} 億元，或歸母淨利率跌離 {numeric(item['margin'])}%，先重算獲利。"
    checks = overrides.get(tag, {}).get("invalidation", checks)
    trade_line = trigger
    if entry and stop and len(cases) >= 3:
        change = relative(stop, entry)
        growth_mid = relative(base, entry)
        growth_high = relative(cases[2][0] * cases[2][1], entry)
        trade_line = (f"以先觀察價試算，基準／樂觀空間 {percent(growth_mid)}／{percent(growth_high)}。"
                      f"若買進，收破 {price(stop)} 元（{percent(change)}）檢查失效，隔日依行情處理。{trigger}")
        trade_line += " 到基準目標若獲利預估持平，可評估分批減碼。"
    y = section(canvas, "買賣與停損", trade_line + checks, y, leading=15, gap=13, size=10.5)
    if y < 63:
        raise ValueError(f"Stock page overflows: {tag}, final y={y:.1f}")
    root = f"{BASE}/stock/{tag}"
    sources = [("個股／籌碼", root), ("EPS／財報", root+"/eps"), ("財務預估", root+"/estimates"),
               ("歷史評價", root+"/valuation"), ("日線", root+"/technical")]
    sources.extend(overrides.get(tag, {}).get("sources", []))
    if fund_count == 1:
        sources.append(("ETF 持股", holding_source(positions[0])))
    links(canvas, sources)
    canvas.showPage()


def market_buy_section(canvas, candidates, recommendations, y):
    if recommendations:
        heading = "今日建議買進｜等回測有承接"
        decision = f"{len(recommendations)} 檔符合買進條件。確認承接後，掛單參考區間下緣至建議買進上限。"
    else:
        heading = "今日建議買進｜觀望"
        decision = ("今日沒有個股同時符合基本面、保守估值與進場條件。" if not candidates else
                    "候選仍須確認前瞻獲利或等收盤達到買進上限。")
    y = section(canvas, heading, decision, y, leading=12, gap=8, size=10)
    guide_text = (
        "買進區間｜基準目標 × 85% 取整為上緣。已判便宜且收盤不高於此價時，改用收盤。下緣取上緣 × 97.5% 再取整。\n"
        "建議買進上限｜（保守目標＋停損）÷ 2 與區間上緣取較低值，再向下取至可申報的價位。\n"
        "保守／基準目標｜各情境 EPS × 採用本益比。表內漲跌幅＝（目標價或停損價 ÷ 區間上緣 − 1）× 100%。\n"
        "收盤停損｜附近前低扣緩衝後取整。緩衝取上緣的 1.2% 與 14 日平均真實波幅的 25% 較大值。"
    )
    guide = text_block(guide_text, 9.1, 11.5, MUTED)
    _, guide_height = guide.wrap(CONTENT, PH)
    if candidates:
        draw(canvas, "今日買進候選", MARGIN, y, 12, BOLD, TEAL)
        for row_height in (15, 14, 13):
            if y - 17 - row_height * (len(candidates) + 1) >= 109 + guide_height:
                rows = [(f"{c['id']} {c['name']}",
                         f"{price(c['lower'])} - {price(c['upper'])}" if c['lower'] < c['upper'] else price(c['upper']),
                         price(c["buy_limit"]) if c["buy_limit"] is not None else "待重估",
                         f"{price(c['conservative_target'])}（{percent(c['conservative_upside'])}）",
                         f"{price(c['target'])}（{percent(c['upside'])}）",
                         f"{price(c['stop'])}（{percent(c['stop_loss'])}）") for c in candidates]
                y = table(canvas, ("股票", "買進區間", "建議買進上限", "保守目標／空間", "基準目標／空間", "收盤停損／幅度"),
                          rows, y - 7, fractions=(.16, .165, .138, .177, .18, .18), row_height=row_height, highlight_row=0) + 9
                break
        else:
            names = "、".join(f"{c['id']} {c['name']}（{price(c['buy_limit'])}）" for c in candidates)
            listing = text_block("括號為買進上限（元）。完整區間、目標與停損見個股頁。\n" + names, 9, 11, INK)
            _, height = listing.wrap(CONTENT, PH)
            if y - height < 124 + guide_height:
                names = "、".join(f"{c['id']} {c['name']}" for c in candidates)
                listing = text_block("區間、買進上限、目標及停損見個股頁。\n" + names, 8.5, 10, INK)
                _, height = listing.wrap(CONTENT, PH)
            listing.drawOn(canvas, MARGIN, y - height - 8)
            y -= height + 17
    guide.drawOn(canvas, MARGIN, y - guide_height)
    return y - guide_height - 8


def market_page(canvas, market, funds, holdings, items, excluded, candidates, recommendations, nearest):
    canvas.bookmarkPage("market")
    canvas.addOutlineEntry("大盤｜" + market["bias"], "market")
    total = len(items) + 3
    report_label = POOL_LABEL if len(funds) > 1 else funds[0]["id"]
    header(canvas, f"{market['date']} 收盤基準", 1, total, "大盤研究", market["bias"], market["summary"], market["cards"], report_label)
    y = PH - 242
    if nearest:
        draw(canvas, "最接近可買價", MARGIN, y, 12, BOLD, TEAL)
        draw(canvas, "依距可買區間上緣的跌幅排序", MARGIN + 105, y, 9.2, FONT, MUTED)
        rows = [(f"{c['id']}  {c['name']}", price(c["close"]),
                 f"{price(c['lower'])} - {price(c['upper'])}" if c['lower'] < c['upper'] else price(c['upper']),
                 numeric(c["drop"]), drop_percent(c["drop_share"])) for c in nearest]
        y = table(canvas, ("股票", "收盤價（元）", "可買價（元）", "還要跌（元）", "還要跌（%）"), rows, y - 7,
                  fractions=(.23, .17, .23, .185, .185), row_height=14, highlight_row=0) + 7
    else:
        y = section(canvas, "最接近可買價", "目前沒有可列入的可買價。", y, leading=13, gap=10, size=10)
    for title, body in market["sections"]:
        y = section(canvas, title, body, y, leading=13, gap=9, size=10.5)
    counts = Counter(item["trade"][0] for item in items)
    labels = [f"{key} {counts[key]} 檔" for key in ("便宜", "合理", "合理偏貴", "偏貴", "待補資料") if counts[key]]
    sources = [(f["id"], holding_source(f)) for f in funds]
    if len(funds) > 1:
        fund_counts = "、".join(f"{f['id']} {len(f['holdings'])} 檔" for f in funds)
        holding_summary = f"持股日 {market['holding_date']}。{fund_counts}。合併去重共 {len(holdings)} 檔。"
    else:
        largest = sum(r["w"] for r in sorted(holdings, key=lambda x: x["w"], reverse=True)[:10])
        holding_summary = f"持股日 {market['holding_date']}，CMoney 共 {len(holdings)} 檔股票，前十大股票權重合計 {largest:.2f}%。"
    holding_summary += f"收錄 {len(items)} 檔，略過 {len(excluded)} 檔。" + "、".join(labels) + "。"
    if excluded:
        holding_summary += f"查無個股頁：{'、'.join(excluded)}。"
    y = section(canvas, "ETF 持股與報告範圍", holding_summary,
                y, leading=13, gap=9, size=10.5)
    y = market_buy_section(canvas, candidates, recommendations, y)
    y = paragraph(canvas, "個股估值為情境試算。價格跳空時，實際停損成交價可能偏離表列價位。"
                  "ToAlpha 歷史前瞻倍數以當時股價除以之後四季實際 EPS 回算。", MARGIN, y + 7,
                  size=9.2, leading=14, color=MUTED)
    if y < 81:
        raise ValueError(f"Market page overflows: final y={y:.1f}")
    links(canvas, sources + [("ToAlpha 大盤", BASE+"/market"), ("市場恐慌度", BASE+"/market/fear"),
                             ("台指選擇權", BASE+"/market/options")] + market.get("extra_sources", []))
    canvas.showPage()


def review_page(canvas, market, funds, items, review):
    ready, waiting = review["ready"], review["waiting"]
    waiting_count = sum(map(len, waiting.values()))
    codes = "、".join(f["id"] for f in funds)
    report_label = POOL_LABEL if len(funds) > 1 else funds[0]["id"]
    canvas.bookmarkPage("review")
    canvas.addOutlineEntry("買進判斷總表", "review")
    header(canvas, f"{market['date']} 收盤基準", 2, len(items) + 3, "選股總覽", "買進判斷總表", codes,
           [("去重後收錄股票", f"{len(items)} 檔"), ("便宜且達買進條件", f"{len(ready)} 檔"),
            ("便宜但先觀察", f"{waiting_count} 檔")], report_label)

    ready_text = "、".join(f"{row['id']} {row['name']}（上限 {price(row['buy_limit'])}、基準目標 {price(row['target'])} 元）"
                          if len(ready) <= 12 else f"{row['id']} {row['name']}" for row in ready)
    rows = [("便宜，可考慮買進", "收盤在可買區間內，保守空間足以覆蓋停損風險，且營收、獲利與現金流條件符合。進場前確認承接。"
             + ("\n" + ready_text if ready_text else "\n這期沒有個股同時達到這些條件。"))]
    descriptions = {
        "等跌到可買上限": "已算出可買價，等收盤靠近括號內的買進上限，回測有承接再評估。",
        "保守估值不高於停損": "保守估值和停損之間缺乏可用的進場空間。等保守估值上修，或出現可重設停損的支撐。",
        "保守報酬小於停損風險": "等保守估值改善，或新支撐足以縮小停損風險。",
        "獲利或現金流待確認": "等營收、EPS 或營業現金流符合買進條件，個別缺項見個股頁。",
        "支撐與停損待確認": "等回測有承接，確認支撐後重算停損及可買價。",
        "價位與進場區待複核": "確認價格仍在有效區間內，回測後重新檢查估值和停損。",
        "前瞻估值待複核": "獲利跳升、共識分歧或景氣高檔使試算對假設敏感。等獲利與合理倍數經過複核，再訂買價。",
        "前瞻獲利待補": "等可核對的前瞻 EPS 與倍數，再重算保守估值。",
        "資料待補": "等可核對的行情、獲利或估值資料補齊。",
    }
    rows.extend((key, descriptions[key] + "\n" + "、".join(waiting[key])) for key in descriptions if key in waiting)
    if not waiting:
        rows.append(("便宜，先觀察", "這期沒有估值便宜且仍待確認的股票。"))

    y = PH - 243
    for size, leading, cell_gap in ((10.4, 14, 8), (9.5, 12, 6), (8.5, 11, 4)):
        body = ParagraphStyle("review", fontName=FONT, fontSize=size, leading=leading, wordWrap="CJK", textColor=INK)
        label = ParagraphStyle("review-label", parent=body, fontName=BOLD)
        cells = [["買進判斷", "原因與個股"]] + [
            [Paragraph(escape(name), label), Paragraph(escape(value).replace("\n", "<br/>"), body)] for name, value in rows]
        summary = Table(cells, colWidths=(CONTENT * .25, CONTENT * .75), style=TableStyle([
            ("FONTNAME", (0, 0), (-1, 0), BOLD), ("FONTSIZE", (0, 0), (-1, 0), 10),
            ("BACKGROUND", (0, 0), (-1, 0), NAVY), ("TEXTCOLOR", (0, 0), (-1, 0), white),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [LIGHT, white]), ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 9), ("RIGHTPADDING", (0, 0), (-1, -1), 9),
            ("TOPPADDING", (0, 0), (-1, -1), cell_gap), ("BOTTOMPADDING", (0, 0), (-1, -1), cell_gap),
        ]))
        _, height = summary.wrapOn(canvas, CONTENT, PH)
        if y - height >= 83:
            break
    else:
        raise ValueError("Buy review does not fit a single A4 page")
    summary.drawOn(canvas, MARGIN, y - height)
    draw(canvas, "各股的先觀察價、可買價及停損依據見個股頁。可從 PDF 書籤按股票代號跳轉。", MARGIN, 68, 8.5, FONT, MUTED)
    canvas.showPage()


def overview_holdings(item):
    positions = {fund["id"]: fund for fund in item.get("funds", []) if fund.get("shares", 0) > 0}
    return len(positions), max((fund["w"] for fund in positions.values()), default=0)


def overview_sort_key(item):
    count, weight = overview_holdings(item)
    return -count, -weight, item["id"]


def price_overview_page(canvas, market, items):
    """One readable landscape A2 sheet covering the complete stock pool."""
    width, height = landscape(A2)
    canvas.setPageSize((width, height))
    canvas.bookmarkPage("price-overview")
    canvas.addOutlineEntry("全股價位總表｜入手區間與三情境", "price-overview")
    canvas.setFillColor(NAVY)
    canvas.rect(0, height - 103, width, 103, fill=1, stroke=0)
    draw(canvas, f"{POOL_LABEL}  /  {market['date']} 收盤基準  /  全 {len(items)} 檔", 40, height - 30, 11, BOLD, white)
    draw(canvas, "全股價位總表｜建議入手評估區間與三情境", 40, height - 64, 25, BOLD, white)
    draw(canvas, "排序：ETF 持有檔數由多到少，同檔數依最高單檔權重由大到小，再依代號。閱讀：左、中、右各欄由上而下。單位：新台幣元。", 40, height - 88, 11, FONT, white)
    ordered = sorted(items, key=overview_sort_key)
    per_panel = ceil(len(ordered) / 3)
    gap, margin = 18, 40
    panel_width = (width - margin * 2 - gap * 2) / 3
    fractions = (.17, .08, .19, .105, .105, .105, .105, .14)
    widths = [panel_width * fraction for fraction in fractions]
    row_height = min(22, (height - 225) / (per_panel + 1))
    top = height - 123
    titles = ("股票／ETF檔數·權重", "收盤", "入手評估區間", "保守", "基準", "樂觀", "停損", "方案性質")
    for panel in range(3):
        left = margin + panel * (panel_width + gap)
        subset = ordered[panel * per_panel:(panel + 1) * per_panel]
        for row_index, item in enumerate([None, *subset]):
            y = top - row_index * row_height
            canvas.setFillColor(NAVY if item is None else (LIGHT if row_index % 2 == 0 else white))
            canvas.rect(left, y - row_height, panel_width, row_height, fill=1, stroke=0)
            if item is None:
                cells = titles
            else:
                plan = overview_price_plan(item)
                entry = (f"{price(plan['lower'])} - {price(plan['upper'])}" if plan["upper"] is not None else "待補資料")
                targets = [price(target) for target in plan["targets"]] or ["待補"] * 3
                cells = (f"{item['id']} {item['name']}", price(item["close"]), entry,
                         *targets, price(plan["stop"]) if plan["stop"] is not None else "待補", plan["status"])
            x = left
            for col, (cell, cell_width) in enumerate(zip(cells, widths)):
                size = 8.5 if item is None else 9
                font = BOLD if item is None or col == 2 else FONT
                color = white if item is None else (TEAL if col == 2 else INK)
                available = cell_width - 8
                while pdfmetrics.stringWidth(str(cell), font, size) > available and size > 7:
                    size -= .25
                if pdfmetrics.stringWidth(str(cell), font, size) > available:
                    raise ValueError(f"Price overview cell overflows: {cell}")
                baseline = y - row_height / 2 - 3 if item is None or col else y - 9
                draw(canvas, cell, x + 4, baseline, size, font, color)
                if item is not None and col == 0:
                    count, weight = overview_holdings(item)
                    draw(canvas, f"{count}檔 / {numeric(weight)}% / {item['trade'][0]}",
                         x + 4, y - row_height + 3, 7, FONT, MUTED)
                    canvas.linkRect("", item['id'], (x, y - row_height, x + cell_width, y), relative=0)
                x += cell_width
    notes = [
        "既有方案：沿用原報告已通過檢查的買進區間與停損；仍須回測有承接，且確認現價及基本面符合。第一頁的當日買進名單不因此擴大。",
        "條件試算*：入手下緣／上緣＝保守估值 × 85%／90%，向下取至申報價位；停損＝新區間下緣 × 93%。這是 7% 假設風險線，並非已確認的支撐或保證成交價。",
        "待複核*：仍列條件試算價，但原資料有前瞻獲利、估值或景氣假設待確認。資料待補：缺少完整三情境，不補造價位。估值計算與來源均見個股頁，點股票可跳轉。",
        "三情境沿用本期報告，不代表未來必達。到價須確認承接、以新的波段低點重算停損；若獲利預估下修、現價低於區間或支撐失守，先重估。此表不把原個股頁的舊停損套到新的試算買價。",
    ]
    footer_top = top - (per_panel + 1) * row_height - 16
    for note in notes:
        footer_top = paragraph(canvas, note, margin, footer_top, width=width - 2 * margin,
                               size=9.2, leading=14, color=MUTED) - 3
    if footer_top < 32:
        raise ValueError(f"Price overview footer overflows: {footer_top}")
    canvas.setFont(FONT, 8)
    canvas.setFillColor(MUTED)
    canvas.drawRightString(width - margin, 22, f"3 / {len(items) + 3}  ·  A2 橫式，可放大查閱")
    canvas.showPage()
    canvas.setPageSize(A4)


def load_json(path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def read_funds(data_dir, holding_date=None):
    funds = load_json(data_dir / "funds.json")
    if funds is None:
        holdings = load_json(data_dir / "holdings.json", [])
        funds = [{"id": SINGLE_FUND_LABEL, "date": holding_date, "holdings": holdings}]
    else:
        by_code = {fund["id"]: fund for fund in funds}
        if set(by_code) != set(POOL_FUNDS) or len(by_code) != len(funds):
            raise ValueError(f"Expected one holdings snapshot for each ETF: {', '.join(POOL_FUNDS)}")
        funds = [by_code[code] for code in POOL_FUNDS]
    for fund in funds:
        if holding_date is not None and fund["date"] != holding_date:
            raise ValueError(f"Holdings date mismatch for {fund['id']}: {fund['date']}")
        rows = fund["holdings"]
        if not rows or len({row["id"] for row in rows}) != len(rows):
            raise ValueError(f"Stock holdings are empty or contain duplicates for {fund['id']}")
        fund["holdings"] = [row for row in rows if row["shares"] > 0]
        if not fund["holdings"]:
            raise ValueError(f"No positive stock holdings for {fund['id']}")
    return funds


def merge_holdings(funds):
    pool = {}
    for fund in funds:
        for row in fund["holdings"]:
            stock = pool.setdefault(row["id"], {**row, "funds": []})
            position = {"id": fund["id"], "w": row["w"], "shares": row["shares"]}
            if fund.get("source"):
                position["source"] = fund["source"]
            stock["funds"].append(position)
    return sorted(pool.values(), key=overview_sort_key)


def collect(data_dir):
    """Download a snapshot into a fresh folder and leave unavailable pages for cached lookup."""
    raw = data_dir / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    funds = read_funds(data_dir)
    holdings = merge_holdings(funds)
    targets = [("market", f"{BASE}/market"), ("options", f"{BASE}/market/options"),
               ("fear", f"{BASE}/market/fear")]
    targets.extend((f"cmoney_{fund['id']}", HOLDINGS_URL.format(fund=fund["id"])) for fund in funds)
    for section in SECTIONS:
        targets.extend((f"{row['id']}_{section}", f"{BASE}/stock/{row['id']}"
                        + ("" if section == "main" else "/" + section)) for row in holdings if row['shares'] > 0)
    throttled = Event()
    start_lock = Lock()
    next_request = 0.0

    def fetch(target):
        nonlocal next_request
        name, url = target
        path = raw / f"{name}.html"
        if path.exists() and path.stat().st_size > 1024:
            return None
        with start_lock:
            sleep(max(0, next_request - monotonic()))
            if throttled.is_set() and url.startswith(BASE):
                return [name, "deferred until source is available"]
            next_request = monotonic() + .45
        try:
            req = Request(url, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
                                        "Accept": "text/html,application/xhtml+xml"})
            with urlopen(req, timeout=15) as response:
                source = response.read()
            if len(source) <= 1024:
                return [name, "short response"]
            temp = path.with_suffix(".html.tmp")
            temp.write_bytes(source)
            temp.replace(path)
        except HTTPError as err:
            if err.code == 429 and url.startswith(BASE):
                throttled.set()
            return [name, str(err.code)]
        except (URLError, TimeoutError) as err:
            return [name, str(err)]
        return None

    with ThreadPoolExecutor(max_workers=3) as workers:
        missing = [problem for problem in workers.map(fetch, targets) if problem]
    (data_dir / "fetch_gaps.json").write_text(json.dumps(missing, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"saved": len(list(raw.glob('*.html'))), "unavailable": len(missing)}, ensure_ascii=False))


def run(data_dir, destination, inspect):
    market = load_json(data_dir / "market.json")
    fallback = load_json(data_dir / "web_bundle.json", {})
    rules = load_json(data_dir / "reviewed.json", {})
    date.fromisoformat(market["date"])
    if market["date"] != market["holding_date"]:
        raise ValueError("Market and holdings dates must match for a daily file")
    funds = read_funds(data_dir, market["holding_date"])
    holdings = merge_holdings(funds)
    listed, excluded = [], []
    for holding in holdings:
        stock = make_item(holding, data_dir / "raw", fallback, market["date"], rules)
        if stock is None:
            if holding["id"] not in market.get("confirmed_missing", []):
                raise ValueError(f"ToAlpha status unverified: {holding['id']}")
            excluded.append(holding["id"])
            continue
        stock["trade"] = trade_plan(stock, rules)
        stock["entry_plan"] = entry_plan(stock)
        listed.append(stock)
    ranked = buy_candidates(listed)
    review = cheap_stock_review(listed, ranked)
    recommendations = review["ready"]
    candidates = recommendations or ranked[:3]
    nearest = nearest_buy_prices(listed)
    if inspect:
        print(json.dumps({"items": listed, "excluded": excluded, "candidates": candidates,
                          "recommendations": recommendations, "nearest": nearest, "review": review},
                         ensure_ascii=False, indent=2))
        return
    typography()
    canvas = Canvas(str(destination), pagesize=A4, pageCompression=1)
    canvas.setTitle(f"{'、'.join(fund['id'] for fund in funds)} 台股盤後研究 · {market['date']}")
    canvas.setAuthor("Codex")
    market_page(canvas, market, funds, holdings, listed, excluded, candidates, recommendations, nearest)
    review_page(canvas, market, funds, listed, review)
    price_overview_page(canvas, market, listed)
    for page, item in enumerate(listed, 4):
        stock_page(canvas, item, len(listed) + 3, page, rules, len(funds))
    canvas.save()
    pdf = PdfReader(destination)
    if len(pdf.pages) != len(listed) + 3 or any(
        abs(float(p.mediabox.width) - (landscape(A2)[0] if i == 2 else PW)) > 0.1
        or abs(float(p.mediabox.height) - (landscape(A2)[1] if i == 2 else PH)) > 0.1
        for i, p in enumerate(pdf.pages)
    ):
        raise ValueError("Unexpected PDF size or page count")
    overview_text = pdf.pages[2].extract_text()
    if listed != sorted(listed, key=overview_sort_key):
        raise ValueError("Stock analysis pages and price overview must share the ETF priority order")
    overview_positions = []
    for item in listed:
        label = f"{item['id']} {item['name']}"
        if label not in overview_text:
            raise ValueError(f"Stock missing from price overview: {item['id']}")
        overview_positions.append(overview_text.index(label))
    if overview_positions != sorted(overview_positions):
        raise ValueError("Price overview order differs from stock analysis pages")
    for item, page in zip(listed, pdf.pages[3:]):
        if item["name"] not in page.extract_text():
            raise ValueError(f"Stock text missing from PDF: {item['id']}")
    print(json.dumps({"funds": {f["id"]: len(f["holdings"]) for f in funds}, "holdings": len(holdings),
                      "stock_pages": len(listed), "pages": len(pdf.pages),
                      "excluded": excluded, "basis": market["date"], "file": str(destination)}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path, help="Folder with funds.json (or holdings.json), market.json and source snapshots")
    parser.add_argument("pdf", type=Path, help="Destination PDF")
    parser.add_argument("--inspect", action="store_true", help="Print the parsed stock data without rendering a PDF")
    parser.add_argument("--collect", action="store_true", help="Collect public source HTML into the data folder")
    args = parser.parse_args()
    if args.collect:
        collect(args.data)
    else:
        run(args.data, args.pdf, args.inspect)
