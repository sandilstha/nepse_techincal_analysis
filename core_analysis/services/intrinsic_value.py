"""What a share is worth: fifteen valuation methods, blended with each sector's weights.

Fundamentals -> Intrinsic value. The recipe (methods, weights, risk premiums, growth limits, verdict
and confidence rules) is the one the user picked from their other research system; every figure put
into it is ours: filed statements, NEPSE's listed shares, our closes, declared dividends, our own
profit and dividend projections, and NRB's Treasury bill auctions.

  r   return an investor asks for = ten-year average of the 364-day T-bill + the sector's risk premium
  g   long-run growth = the lower of the sector's limit and the company's return on equity
  EPS net profit of the last 12 months (after any preference dividend) / shares listed today

``load_inputs`` reads the database and is slow, so its result is kept in ``computed_result`` until a
source table changes. Prices are laid over it on every call. Everything from ``methods`` down is plain
arithmetic without a database. Statement amounts and share counts are in thousands.
"""
from __future__ import annotations

import math
import re
import statistics as st
import threading
from collections import defaultdict
from datetime import date, timedelta

from django.core.cache import cache

from core_analysis.services import company_fundamentals as cf, saved_results, sector_grading as sg

VERSION = 5
SAVED_KEY = "intrinsic|inputs"
TBILL_364 = 61                       # NRB's id of the 364-day Treasury bill
BAND = 0.15                          # a price this far from the value earns a verdict
MIN_METHODS = 3
GROWTH_CAP = 0.15                    # yearly EPS growth used by the Graham growth formula
CASH_GROWTH_CAP = 0.10
CASH_YEARS, FADE_YEARS = 5, 10
DRIVER_SHIFT = 1 / 3                  # one method moving the value this much is pointed out
MIN_GAP = 0.01                       # r must stay this far above g
_building = threading.Lock()

FINANCIAL = {"Commercial Banks", "Development Banks", "Finance", "Microfinance", "Life Insurance", "Non Life Insurance"}
_LENDER = dict(book=1, graham=1, epv=1, sector_pe=1, sector_pb=1, just_pe=1, just_fwd=1, just_pb=2, ddm=1, residual=3)
_COMPANY = dict(book=1, graham=1, graham_growth=1, epv=1, sector_pe=1, sector_pb=1, sector_ps=1, just_pe=2, just_fwd=1,
                just_pb=1, ddm=1, fcfe=2, residual=1)
_HYDRO = dict(book=1, graham=1, epv=1, sector_pe=1, sector_pb=1, just_pe=2, just_fwd=1, just_pb=1, ddm=2, fcfe=3, residual=1)
_INVESTMENT = dict(book=2, graham=1, epv=1, sector_pe=1, sector_pb=2, just_pe=1, just_fwd=1, just_pb=2, ddm=1, fcfe=1, residual=2)
# sector -> (risk premium, growth limit, weights)
SECTORS = {
    "Commercial Banks": (0.065, 0.04, _LENDER), "Development Banks": (0.075, 0.04, _LENDER),
    "Finance": (0.085, 0.03, _LENDER), "Microfinance": (0.09, 0.03, _LENDER),
    "Life Insurance": (0.08, 0.045, _LENDER), "Non Life Insurance": (0.08, 0.03, _LENDER),
    "Hydro Power": (0.095, 0.02, _HYDRO), "Investment": (0.085, 0.04, _INVESTMENT),
    "Tradings": (0.085, 0.03, _COMPANY),
}
_OTHER = (0.085, 0.04, _COMPANY)

METHODS = (
    ("book", "Book value", "Balance sheet"), ("tangible", "Tangible book", "Balance sheet"),
    ("ncav", "Net current assets", "Balance sheet"),
    ("graham", "Graham number", "Earnings"), ("graham_growth", "Graham growth", "Earnings"), ("epv", "Earnings power", "Earnings"),
    ("sector_pe", "Sector P/E", "Relative, sector"), ("sector_pb", "Sector P/B", "Relative, sector"),
    ("sector_ps", "Sector P/S", "Relative, sector"),
    ("just_pe", "Justified P/E", "Relative, justified"), ("just_fwd", "Justified forward P/E", "Relative, justified"),
    ("just_pb", "Justified P/B", "Relative, justified"),
    ("ddm", "Dividend discount", "Dividends and cash flow"), ("fcfe", "Free cash flow", "Dividends and cash flow"),
    ("residual", "Residual income", "Dividends and cash flow"),
)

# The page replayed at the end of December of three past years with only what was known then (run by hand, 29 Dec
# 2026; the same replay for today gives this page's verdict for every company). Middle change of each group over the
# next 12 months, %, with bonus and right shares and cash dividends: [change, companies]. Thirds: profitable companies
# ranked by value / price. From early September of 2023-2025 the cheapest less the dearest third was -8, -6, +20.
PAST_TEST = {"starts": ["Dec 2023", "Dec 2024", "Dec 2025"], "over": [523, 260], "groups": [
    ["All companies", [[42, 240], [-5, 245], [-13, 259]]],
    ["Undervalued or fairly valued", [[24, 9], [11, 2], [7, 6]]], ["Overvalued", [[35, 152], [-3, 174], [-13, 197]]],
    ["Loss-making", [[63, 79], [-11, 69], [-19, 56]]],
    ["Cheapest third by value", [[24, 53], [3, 58], [5, 67]]], ["Dearest third by value", [[58, 53], [-8, 58], [-29, 67]]]]}

_NP = sg._ROLE_PATTERNS["net_profit"]
_SALES = ("income_from_services",) + cf._REVENUE
_DEPRECIATION = ("depreciation", "depreciation_amortization_expenses", "depreciation_and_amortisation",
                 "depreciation_and_amortization", "depreciation_and_amortization_expenses")
_INTANGIBLE = ("goodwill_and_intangible_assets", "goodwill_intangible_assets", "intangible_assets")


# ------------------------------------------------------------------ words
def num(v, d=2):
    """1234567.8 -> '12,34,567.80'"""
    s = f"{abs(v):.{d}f}"
    whole, _, dec = s.partition(".")
    head, tail = whole[:-3], whole[-3:]
    if head:
        tail = re.sub(r"(?<=\d)(?=(\d\d)+$)", ",", head) + "," + tail
    return ("−" if v < 0 and float(s) else "") + tail + ("." + dec if dec else "")


def pct(v, d=2):
    return num(v * 100, d) + "%"


def crore(v):
    """Rs '000 -> 'Rs 1,234.00 crore'"""
    return f"Rs {num(v / 1e4)} crore"


# ------------------------------------------------------------------ balance sheets
def _line(items, name):
    """The first filled line with this name; a number in front ('252_borrowings') pins one line."""
    rx = re.compile(r"_(?:bs|is)_(?:\d+_){0,2}" + re.escape(name) + "$")
    return next((v for c, v in items.items() if v and rx.search(c)), None)


def _sum(items, names):
    v = [x for x in (_line(items, n) for n in names) if x is not None]
    return sum(v) if v else None


def balance(items, whole=False):
    """{fixed, current, cash, owed, short, debt} of one balance sheet, or None when a part is missing.

    ``cash`` includes short-term investments: moving a fixed deposit earns nothing. ``owed`` is what falls due
    within a year and ``short`` the loans inside it. ``whole`` takes a manufacturer's fixed assets as all
    long-term assets less financial ones: some reports have no plant line.
    """
    has = lambda *starts: any(v and c.startswith(starts) for c, v in items.items())
    if has("hp_bs_170", "hp_bs_250", "ot_eg_bs_170", "ot_eg_bs_250"):
        fixed = _sum(items, ("net_fixed_assets", "work_in_progress"))
        current, cash = _line(items, "total_current_assets"), _line(items, "cash_at_hand")
        owed, short, debt = _line(items, "total_short_term_liabilities"), 0.0, _line(items, "long_term_liabilities")
    elif has("inv_bs_"):
        fixed = _sum(items, ("net_fixed_assets", "290_investments", "loans_extended"))      # what it invests in
        cash = _sum(items, ("cash_and_cash_equivalents", "term_deposits"))
        current = None if cash is None else cash + (_line(items, "other_current_assets") or 0.0)
        owed, short = _line(items, "250_current_liabilities_and_provisions"), 0.0
        debt = _line(items, "total_long_term_liabilities")
    elif has("mfg_bs_"):
        plant, every = _line(items, "property_plant_and_equipment"), _line(items, "total_non_current_assets")
        if whole or plant is None:
            fixed = None if every is None else every - (_sum(items, ("financial_assets", "deferred_tax_assets")) or 0.0)
        else:
            fixed = plant + (_sum(items, ("capital_work_in_progress", "intangible_assets")) or 0.0)
        current, cash = _line(items, "total_current_assets"), _line(items, "cash_and_cash_equivalents")
        owed, short = _line(items, "total_current_liabilities"), _line(items, "borrowings") or 0.0
        debt = _sum(items, ("borrowings", "secured_loan", "unsecured_loan"))
    elif has("ht_bs_"):
        fixed = _sum(items, ("net_fixed_assets", "capital_work_in_progress"))
        current, cash = _line(items, "total_current_assets"), _sum(items, ("cash_and_bank", "211_investments"))
        owed, short = _line(items, "total_current_liabilities"), _line(items, "short_term_loans") or 0.0
        debt = (_sum(items, ("secured_loan", "unsecured_loan")) or _line(items, "medium_and_long_term_loans") or 0.0) + short
    else:
        fixed = _sum(items, ("property_plant_and_equipment", "120_property", "capital_work_in_progress", "intangible_assets"))
        current = _line(items, "total_current_assets") or _line(items, "total_current_asset")
        cash = _line(items, "cash_and_cash_equivalents") or _line(items, "cash_cash_equivalents")
        if _line(items, "140_total_current_asset"):          # NTC's own layout; its newest report files them under 116
            cash = (cash or 0.0) + (_line(items, "136_investments") or _line(items, "116_investments") or 0.0)
        owed = _line(items, "total_current_liabilities") or _line(items, "total_current_liabilities_and_provision")
        short = _line(items, "252_borrowings") or _line(items, "322_borrowings") or 0.0
        debt = (_line(items, "232_borrowings") or _line(items, "301_borrowings") or 0.0) + short
    if fixed is None or current is None or owed is None:
        return None
    return {"fixed": fixed, "current": current, "cash": cash or 0.0, "owed": owed, "short": short if short <= owed else 0.0,
            "debt": debt or 0.0}


def _no_plant_line(items):
    return any(v and c.startswith("mfg_bs_") for c, v in items.items()) and _line(items, "property_plant_and_equipment") is None


def cash_flow(now, before):
    """Free cash flow to shareholders of one full year, Rs '000, or None.

    profit + depreciation - capital spending - rise in working capital + new borrowing, where capital
    spending is the rise in net fixed assets + depreciation."""
    whole = _no_plant_line(now) or _no_plant_line(before)
    a, b, profit = balance(now, whole), balance(before, whole), sg._pick(now, _NP)
    if a is None or b is None or profit is None:
        return None
    dep = abs(next(filter(None, (_line(now, n) for n in _DEPRECIATION)), 0.0))
    working = lambda x: x["current"] - x["cash"] - (x["owed"] - x["short"])
    out = {"profit": profit, "depreciation": dep, "spending": a["fixed"] - b["fixed"] + dep,
           "working": working(a) - working(b), "borrowing": a["debt"] - b["debt"], "owes": bool(a["debt"] or b["debt"])}
    out["free"] = profit + dep - out["spending"] - out["working"] + out["borrowing"]
    return out


def eps_growth(profits, newest):
    """(yearly growth held to 0-15%, growth as it was, first year) over up to five years, or None.

    ``profits`` {year: full-year profit}. Needs a profit at both ends, at least three years apart."""
    end = profits.get(newest)
    first = next((y for y in range(newest - 5, newest - 2) if (profits.get(y) or 0) > 0), None)
    if not end or end <= 0 or first is None:
        return None
    raw = (end / profits[first]) ** (1 / (newest - first)) - 1
    return min(max(raw, 0.0), GROWTH_CAP), raw, first


# ------------------------------------------------------------------ the fifteen methods
def medians(companies):
    """{sector: {pe, pb, ps: (median, companies, whole market?)}}; the market's when a sector has under three."""
    found = defaultdict(lambda: defaultdict(list))
    for x in companies:
        if not x["price"]:
            continue
        for key, per in (("pe", x["eps"]), ("pb", x["bvps"]), ("ps", x["sales"])):
            if per and per > 0:
                found[x["sector"]][key].append(x["price"] / per)
                found["*"][key].append(x["price"] / per)
    out = {}
    for sector in {x["sector"] for x in companies}:
        out[sector] = {}
        for key in ("pe", "pb", "ps"):
            own = found[sector][key]
            v = own if len(own) >= 3 else found["*"][key]
            out[sector][key] = (st.median(v), len(v), len(own) < 3) if v else None
    return out


def rates(x, rf, r=None, g=None):
    """(r, g used by the justified multiples or None, g used by the rest)"""
    premium, limit, _ = SECTORS.get(x["sector"], _OTHER)
    r = rf + premium if r is None else r
    limit = limit if g is None else g
    own = min(limit, x["roe"]) if x["roe"] and x["roe"] > 0 else None
    return r, own, limit if own is None else own


def residual_income(book, roe, r, g):
    """Rows of (year, return on equity, book value, return above r, its value today); ROE fades to r in ten years."""
    rows = []
    for t in range(1, FADE_YEARS + 1):
        now = roe + (r - roe) * t / FADE_YEARS
        extra = (now - r) * book
        rows.append((t, now, book, extra, extra / (1 + r) ** t))
        book *= 1 + min(g, now)
    return rows


def cash_projection(base, growth, r, g):
    """(rows of (year, cash flow, value today), value today of everything after year five)"""
    rows = [(t, base * (1 + growth) ** t, base * (1 + growth) ** t / (1 + r) ** t) for t in range(1, CASH_YEARS + 1)]
    return rows, rows[-1][1] * (1 + g) / (r - g) / (1 + r) ** CASH_YEARS


def methods(x, rf, med, r=None, g=None):
    """Every method for one company: {key, name, group, weight, value, how, why}; value None says why instead."""
    weights = SECTORS.get(x["sector"], _OTHER)[2]
    r, own_g, g = rates(x, rf, r, g)
    eps, book, roe, shares, m = x["eps"], x["bvps"], x["roe"], x["shares"], med.get(x["sector"], {})
    loss = "" if eps > 0 else "a loss over the last 12 months"
    no_book = "" if book > 0 else "shareholders' money is below zero"
    gap = "" if r - g >= MIN_GAP else "the return must be at least 1 point above growth"
    industrial = "" if not x["financial"] else "needs an industrial balance sheet; this is a bank, finance company or insurer"
    no_roe = "" if roe is not None else "shareholders' money was below zero on average over the year"
    flat = no_roe or ("" if own_g is None or roe > own_g else "its return on equity is not above growth, so nothing is left to pay out")
    payout = 1 - own_g / roe if own_g is not None and roe > own_g else 0.0
    count, out = f"{num(shares * 1000, 0)} shares", {}

    def put(key, why, value=None, how=None):
        out[key] = (None, why, "") if why else (value(), "", how())

    def multiple(key, name, per, why):
        found = m.get(key)
        why = why or ("" if found else "no company to compare with")
        put(name, why, lambda: per * found[0], lambda: f"{num(per)} × {num(found[0])} ({found[1]} companies{' of the whole market' if found[2] else ''})")

    put("book", no_book, lambda: book, lambda: f"{crore(book * shares)} ÷ {count}")
    put("tangible", no_book, lambda: book - x["intangible"] / shares,
        lambda: f"({crore(book * shares)} − {crore(x['intangible'])}) ÷ {count}")
    put("ncav", industrial or ("" if x["current"] is not None and x["liabilities"] is not None else "no current assets or liabilities filed"),
        lambda: (x["current"] - x["liabilities"]) / shares,
        lambda: f"({crore(x['current'])} − {crore(x['liabilities'])}) ÷ {count}")
    put("graham", loss or no_book, lambda: math.sqrt(22.5 * eps * book), lambda: f"√(22.5 × {num(eps)} × {num(book)})")
    up = x["growth"]
    put("graham_growth", loss or ("" if up else "needs two profitable full years at least three years apart"),
        lambda: eps * (8.5 + 200 * up[0]) * 4.4 / (rf * 100),
        lambda: f"{num(eps)} × (8.5 + 2 × {num(up[0] * 100)}) × 4.4 ÷ {num(rf * 100)}")
    avg = x["eps_avg"]
    put("epv", "no full-year results" if avg is None else "" if avg > 0 else "a loss on average over three years",
        lambda: avg / r, lambda: f"{num(avg)} ÷ {pct(r)}")
    multiple("pe", "sector_pe", eps, loss)
    multiple("pb", "sector_pb", book, no_book)
    multiple("ps", "sector_ps", x["sales"], "" if x["sales"] and x["sales"] > 0 else "no sales filed")
    why = loss or no_book or gap or flat
    put("just_pe", why, lambda: eps * payout * (1 + g) / (r - g), lambda: f"{num(eps)} × {pct(payout)} × (1 + {pct(g)}) ÷ ({pct(r)} − {pct(g)})")
    fwd = x["forward"]
    put("just_fwd", why or ("no projection for this year" if fwd is None else "" if fwd > 0 else "a loss is projected this year"),
        lambda: fwd * payout / (r - g), lambda: f"{num(fwd)} × {pct(payout)} ÷ ({pct(r)} − {pct(g)})")
    put("just_pb", why, lambda: book * (roe - g) / (r - g), lambda: f"{num(book)} × ({pct(roe)} − {pct(g)}) ÷ ({pct(r)} − {pct(g)})")
    paid = x["dividend"]
    put("ddm", gap or ("no dividend is expected" if not paid else ""), lambda: paid / (r - g),
        lambda: f"{num(paid)} ÷ ({pct(r)} − {pct(g)})")
    base, growth = cash_base(x), cash_growth(x, g)
    why = industrial or gap or ("no two full balance sheets in a row in the last two years" if base is None else
                                "" if base > 0 else "free cash flow is below zero: it spends more than it earns")
    years, after = ([], 0.0) if why else cash_projection(base, growth, r, g)
    five = sum(p for _, _, p in years)
    put("fcfe", why, lambda: five + after, lambda: f"the years below: {num(five)} + {num(after)} after year 5")
    why = no_book or no_roe
    extra = 0.0 if why else sum(v for *_, v in residual_income(book, roe, r, g))
    put("residual", why, lambda: book + extra,
        lambda: f"{num(book)} {'+' if extra >= 0 else '−'} {num(abs(extra))} return above r + 0.00 after year 10")
    return [{"key": k, "name": name, "group": group, "weight": weights.get(k, 0), "value": out[k][0], "why": out[k][1],
             "how": out[k][2] and f"{out[k][2]} = {num(out[k][0])}"} for k, name, group in METHODS]


def cash_base(x):
    """Free cash flow a share: the average of the full years we can work out. The newest two must include one."""
    if not any(c["year"] >= x["last_year"] - 1 for c in x["cash_flows"]):
        return None
    return st.mean(c["free"] for c in x["cash_flows"]) / x["shares"]


def cash_growth(x, g):
    """What the profit it keeps can grow by: ROE x the share not paid out in cash, between g and 10%."""
    return min(max((x["roe"] or 0.0) * (1 - x["cash_payout"]), g), max(CASH_GROWTH_CAP, g))


def verdict(price, value, eps):
    if eps <= 0:
        return "Loss-making"
    if value is None or not price:
        return "Not enough data"
    return "Undervalued" if price <= value * (1 - BAND) else "Overvalued" if price >= value * (1 + BAND) else "Fairly valued"


def blend(x, ms):
    """The weighted average of the methods with a value above nil, and how far to trust it."""
    used = [m for m in ms if m["weight"] and m["value"] is not None and round(m["value"], 2) > 0]
    total, weight = sum(m["weight"] * m["value"] for m in used), sum(m["weight"] for m in used)
    value = total / weight if len(used) >= MIN_METHODS else None
    out = {"value": value, "n": len(used), "weight": weight, "low": None, "high": None, "confidence": None, "driver": None,
           "up": value / x["price"] - 1 if value and x["price"] else None, "verdict": verdict(x["price"], value, x["eps"])}
    if value is None:
        return out
    low, high = min(m["value"] for m in used), max(m["value"] for m in used)
    out.update(low=low, high=high, confidence="High" if len(used) >= 6 and high <= 2 * low else
               "Medium" if len(used) >= 4 and high <= 3 * low else "Low")
    if len(used) > MIN_METHODS:
        without = {m["key"]: (total - m["weight"] * m["value"]) / (weight - m["weight"]) for m in used}
        top = max(used, key=lambda m: abs(without[m["key"]] - value))
        rest = without[top["key"]]
        if abs(rest / value - 1) >= DRIVER_SHIFT or verdict(x["price"], rest, x["eps"]) != out["verdict"]:
            out["driver"] = {"key": top["key"], "name": top["name"], "without": rest, "verdict": verdict(x["price"], rest, x["eps"])}
    return out


# ------------------------------------------------------------------ our own data
def risk_free():
    """{rate, first, last, auctions}: average of the 364-day T-bill auctions of the last ten years."""
    from core_analysis.models import NrbRateValue
    rows = list(NrbRateValue.objects.filter(rate_id=TBILL_364).order_by("date").values_list("date", "value"))
    if not rows:
        return None
    rows = [(d, float(v)) for d, v in rows if d >= rows[-1][0] - timedelta(days=3653)]
    return {"rate": st.mean(v for _, v in rows) / 100, "first": rows[0][0].isoformat(), "last": rows[-1][0].isoformat(), "auctions": len(rows)}


def load_reports(sector, tickers, since):
    """{(symbol, AD start year, quarter): {code: Rs '000}} of income statements and balance sheets."""
    from core_analysis.models import FinancialStatement
    rep = defaultdict(dict)
    for t, fy, q, code, amt in FinancialStatement.objects.filter(
            sector=sector, ticker__in=tickers, fs_type__in=("BS", "IS"), quarter__in=(1, 2, 3, 4)).values_list(
            "ticker", "fiscal_year_ad", "quarter", "item_code", "amount"):
        y = sg._fy_start(fy)
        if y and y >= since:
            rep[(t, y, q)][code] = None if amt is None else float(amt)
    for items in rep.values():
        cf.balance_reserves(items)
    return rep


def cash_payout(rep, dividends, t, years):
    """Share of three full years' profit paid out in cash (0 to 1)."""
    paid = profit = 0.0
    for y in years:
        items = rep.get((t, y, 4)) or {}
        cap, np = sg._pick(items, sg._ROLE_PATTERNS["paidup"]), sg._pick(items, _NP)
        if np is not None and cap:
            profit += np
            paid += cap * dividends.get((t, y), (0.0, 0.0))[1] / 100
    return min(max(paid / profit, 0.0), 1.0) if profit > 0 else 0.0


def company_inputs(row, sector, kind, rep, dividends, forward, expected):
    """Everything the methods need for one company, from its row in the sector table and its reports."""
    t, shares, pref, pd = row["symbol"], row["shares"], row["pref"], row["pref_dividend"]
    y, q = int(row["period"][:4]) - 57, int(row["period"][-1])
    now, same, year = rep.get((t, y, q), {}), rep.get((t, y - 1, q), {}), rep.get((t, y - 1, 4), {})
    # twelve months of a figure; without last year's same quarter, this year so far + the rest of last year pro rata
    # (over 509 company-years the middle miss is Rs 2.0 a share; quarter x 4 misses by 8.6)
    whole = lambda now_, year_: None if now_ is None or year_ is None else now_ + year_ * (1 - q / 4)
    eps, basis = row["ttm"]["eps"], ""
    if eps is None:
        rest = whole(sg._pick(now, _NP), sg._pick(year, _NP))
        eps, basis = (row["ann"]["eps"], "x4") if rest is None else ((rest - pd) / shares, "part")
    equity, before = row["bvps"] * shares - row["raised"], cf.equity_of(same, kind) if same else None
    mean_equity = (equity + before - pref) / 2 if before else equity
    sales = cf.twelve_months(sg._pick(now, _SALES), q, sg._pick(year, _SALES), sg._pick(same, _SALES))
    if sales is None and sg._pick(now, _SALES) is not None:
        sales = whole(sg._pick(now, _SALES), sg._pick(year, _SALES)) or sg._pick(now, _SALES) * 4 / q
    newest = y if q == 4 else y - 1
    own = lambda k: None if sg._pick(rep.get((t, k, 4)) or {}, _NP) is None else sg._pick(rep[(t, k, 4)], _NP) - pd
    if own(newest) is None and own(newest - 1) is not None:
        newest -= 1
    profits = {k: own(k) for k in range(newest - 5, newest + 1)}
    last3 = [k for k in range(newest, newest - 3, -1) if profits[k] is not None]
    # a reinsurer among Others, and an investment company that files as a bank or takes fund deposits, are lenders too
    financial = sector in FINANCIAL or bool(_line(now, "gross_insurance_contract_liabilities") or _line(now, "fund_deposits")) or \
        (sector == "Investment" and not any(v and c.startswith("inv_bs_") for c, v in now.items()))
    sheet, assets, total = balance(now), cf.assets_of(now), cf.equity_of(now, kind)
    flows = []
    for k in () if financial else range(newest, newest - 3, -1):
        if (t, k, 4) in rep and (t, k - 1, 4) in rep:
            c = cash_flow(rep[(t, k, 4)], rep[(t, k - 1, 4)])
            if c and abs(c["working"]) <= equity:        # a swing bigger than its own money is a change of heading, not cash
                flows.append({"year": k, **c})
    up = eps_growth(profits, newest)
    return {
        "s": t, "name": row["name"], "sector": sector, "period": row["period"], "behind": row["behind"], "shares": shares,
        "face": row["face"], "note": row["share_note"], "financial": financial, "eps": eps, "eps_basis": basis, "bvps": row["bvps"],
        "roe": eps * shares / mean_equity if equity > 0 and mean_equity > 0 else None,
        "sales": sales / shares if sales else None, "last_year": newest,
        "eps_years": [(k, profits[k] / shares) for k in last3], "eps_avg": st.mean(profits[k] for k in last3) / shares if last3 else None,
        "growth": up, "forward": forward, "dividend": expected[0], "dividend_from": expected[1],
        "last_cash": last_cash(dividends, t, row["face"]), "cash_payout": cash_payout(rep, dividends, t, last3), "intangible": _sum(now, _INTANGIBLE) or 0.0,
        "current": sheet["current"] if sheet and not financial else None,
        "liabilities": assets - total if assets and total is not None else None, "cash_flows": flows,
    }


def last_cash(dividends, t, face):
    """(AD start year, Rs a share) of the newest cash dividend declared, or None."""
    years = [y for (s, y), (_, cash) in dividends.items() if s == t and cash > 0]
    return (max(years), dividends[(t, max(years))][1] * face / 100) if years else None


def expected_dividend(d, face, done, following):
    """(Rs a share, words): last year's estimate while it is undeclared, else this year's."""
    if not d:
        return None, "no estimate"
    if d["declared"] is None or d["next"] is None:
        v = d["estimate"] if d["declared"] is None else d["declared"]
        words = f"our estimate for {done}, not declared yet" if d["declared"] is None else f"declared for {done}"
    else:
        v, words = d["next"], f"our estimate for {following}"
    return None if v is None else v * face / 100, words


def load_inputs():
    """Every company's inputs. Slow (about 15 seconds): use ``inputs``."""
    from core_analysis.services import bank_year, sector_outlook as so
    cf.forget()                          # the result is saved under today's stamp, so it must not start from older rows
    rf = risk_free()
    if not rf:
        return {"ok": False, "error": "NRB's 364-day Treasury bill rates are not loaded yet."}
    banks = bank_year.full_year()
    forward = {b["s"]: b["eps"] for b in banks["banks"]} if banks["ok"] else {}
    companies, left_out = [], []
    for sector, setup in sg.SECTOR_CONFIG.items():
        table = cf.sector_table(sector)
        if not table["ok"]:
            continue
        look, names = so.outlook(sector), [r["symbol"] for r in table["rows"]]
        forward.update({r["s"]: r["eps"] for r in (look["profit"] or {}).get("rows", [])})
        plan = look["dividend"] or {"rows": [], "done": "", "next": ""}
        by = {r["s"]: r for r in plan["rows"]}
        rep, paid = load_reports(sector, names, int(table["period_ad"][:4]) - 7), so.load_dividends(names)
        companies += [company_inputs(r, sector, setup["kind"], rep, paid, forward.get(r["symbol"]),
                                     expected_dividend(by.get(r["symbol"]), r["face"], plan["done"], plan["next"])) for r in table["rows"]]
        left_out += [{**x, "sector": sector} for x in table["left_out"]]
    return {"ok": True, "rf": rf, "companies": companies, "left_out": left_out}


def saved_stamp():
    """Changes when a report, dividend, share count or NRB figure behind the inputs does. Prices do not count."""
    hit = cache.get("intrinsic:stamp")
    if hit:
        return hit
    from django.db.models import Count, Max, Sum
    from core_analysis import models as m
    state = [VERSION, cf.VERSION]
    for model, what in ((m.FinancialStatement, (Count("id"), Max("id"))), (m.ProposedDividend, (Count("id"), Sum("cash_percent"), Sum("bonus_percent"))),
                        (m.ListedShares, (Count("pk"), Sum("listed_shares"))), (m.NrbRateValue, (Count("id"), Max("date"))),
                        (m.NrbBfiMonthly, (Count("pk"), Max("pk"))), (m.BankSpread, (Count("pk"), Max("pk")))):
        state += model.objects.aggregate(**{f"v{i}": w for i, w in enumerate(what)}).values()
    out = saved_results.stamp(*state)
    cache.set("intrinsic:stamp", out, 120)
    return out


def inputs():
    want = saved_stamp()
    hit = cache.get(f"intrinsic:{want}")
    if hit:
        return hit
    with _building:                      # two visitors at once: the second waits for the first one's result
        data = cache.get(f"intrinsic:{want}") or saved_results.load(SAVED_KEY, want)
        if data is None:
            data = load_inputs()
            if data["ok"]:
                saved_results.save(SAVED_KEY, want, data)
        if data["ok"]:
            cache.set(f"intrinsic:{want}", data, 3600)
    return data


def priced():
    """The inputs with the latest close of each company laid over them, and the sector medians."""
    data = inputs()
    if not data["ok"]:
        return data
    closes = sg._recent_closes()
    prices, day = sg._latest_prices([x["s"] for x in data["companies"]])
    companies = [{**x, "price": prices.get(x["s"]), "old_price": cf._old(closes[x["s"]][0] if x["s"] in closes else None, day)}
                 for x in data["companies"]]
    return {**data, "companies": companies, "medians": medians(companies), "price_date": day.isoformat() if day else None}


# ------------------------------------------------------------------ what the page shows
def _r(v, d=4):
    return None if v is None else round(v, d)


def listing():
    data = priced()
    if not data["ok"]:
        return data
    rf, rows = data["rf"]["rate"], []
    for x in data["companies"]:
        ms = methods(x, rf, data["medians"])
        b = blend(x, ms)
        r, _, g = rates(x, rf)
        rows.append({"s": x["s"], "name": x["name"], "sector": x["sector"], "price": x["price"], "old_price": x["old_price"],
                     "value": _r(b["value"], 2), "up": _r(b["up"]), "verdict": b["verdict"], "confidence": b["confidence"], "n": b["n"],
                     "low": _r(b["low"], 2), "high": _r(b["high"], 2), "eps": _r(x["eps"]), "bvps": _r(x["bvps"]), "roe": _r(x["roe"], 6),
                     "r": _r(r, 6), "g": _r(g, 6), "driver": b["driver"] and {"name": b["driver"]["name"], "without": _r(b["driver"]["without"], 2)},
                     "mcap": x["price"] and _r(x["shares"] * x["price"] / 1e4, 2), "values": [_r(m["value"], 2) for m in ms]})
    return {"ok": True, "methods": [{"key": k, "name": n, "group": gr} for k, n, gr in METHODS], "rows": rows, "left_out": data["left_out"],
            "price_date": data["price_date"], "rf": data["rf"], "band": BAND}


def nepali_day(iso):
    """'2026-12-29' -> '14 Poush 2083'"""
    from core_analysis.services.market_calendar import bs_label
    return bs_label(date.fromisoformat(iso)) if iso else ""


def company(symbol, r=None, g=None):
    """One company's full working. ``r`` and ``g`` (fractions) replace the sector's return and growth limit."""
    data = priced()
    if not data["ok"]:
        return data
    x = next((c for c in data["companies"] if c["s"] == symbol), None)
    if x is None:
        why = next((o["why"] for o in data["left_out"] if o["symbol"] == symbol), "")
        return {"ok": False, "error": f"{symbol} cannot be valued: {why}." if why else f"No statements held for {symbol}. Pick a company from the list."}
    rf, premium, limit = data["rf"], *SECTORS.get(x["sector"], _OTHER)[:2]
    ms = methods(x, rf["rate"], data["medians"], r, g)
    b = blend(x, ms)
    r_used, own_g, g_used = rates(x, rf["rate"], r, g)
    used = {m["key"] for m in ms if m["weight"] and m["value"] is not None and round(m["value"], 2) > 0}
    fy, last = cf.fy_bs, x["last_year"]
    up, years, paid, due = x["growth"], x["eps_years"], x["last_cash"], re.search(r"\d{4}/\d\d", x["dividend_from"])
    facts = [
        ("EPS, last twelve months", num(x["eps"]), {
            "x4": f"{x['period']} profit × 4 ÷ quarter: last year's reports are missing",
            "part": f"{x['period']} profit + {pct(1 - int(x['period'][-1]) / 4, 0)} of last year's: last year's same quarter is missing",
        }.get(x["eps_basis"]) or f"profit of the 12 months to {x['period']} ÷ {num(x['shares'] / 1e4, 4)} crore shares"),
        ("Forward EPS", "–" if x["forward"] is None else num(x["forward"]), "this year, from our projected P&L"),
        ("Average EPS, three years", "–" if x["eps_avg"] is None else num(x["eps_avg"]),
         ", ".join(f"{fy(k)} {num(v)}" for k, v in years) + ", on today's shares" if years else "no full-year results"),
        ("EPS growth", pct(up[0]) if up else "–", f"a year, {fy(up[2])} to {fy(last)}" + (f"; {pct(up[1])} held to {pct(up[0], 0)}" if abs(up[0] - up[1]) > 1e-9 else "")
         if up else "needs two profitable full years at least three years apart"),
        ("Book value a share", num(x["bvps"]), "shareholders' money ÷ shares, preference capital left out"),
        ("Tangible book a share", num(x["bvps"] - x["intangible"] / x["shares"]), "book value less goodwill and software"),
        ("Sales a share", "–" if x["sales"] is None else num(x["sales"]), "last 12 months"),
        (f"Expected dividend, FY {due.group()}" if due else "Expected dividend", "–" if x["dividend"] is None else num(x["dividend"]), f"Rs a share, cash and bonus at face value; {x['dividend_from']}"),
        (f"Last cash dividend, FY {fy(paid[0])}" if paid else "Last cash dividend", num(paid[1]) if paid else "–",
         "Rs a share, declared" if paid else "no cash dividend in our records"),
        ("Return on equity", "–" if x["roe"] is None else pct(x["roe"]), "12 months' profit ÷ average shareholders' money of the year"),
        ("Cost of equity, r", pct(r_used), "your own figure" if r is not None else
         f"364-day Treasury bill {pct(rf['rate'])} (average of {rf['auctions']} auctions in ten years) + {pct(premium, 1)} for the sector's risk"),
        ("Growth, g", pct(g_used), ("your own limit" if g is not None else f"the sector's limit of {pct(limit, 1)}") +
         ("; its return on equity is lower, so that is used" if own_g is not None and own_g < (limit if g is None else g) else "")),
        ("Payout, 1 − g ÷ ROE", pct(1 - own_g / x["roe"]) if own_g is not None else "–", "the share of profit it can pay out and still grow by g"),
        ("Bond yield, Graham", pct(rf["rate"]), "the same Treasury bill rate, used in the Graham growth formula"),
    ]
    out = {
        "ok": True, "s": x["s"], "name": x["name"], "sector": x["sector"], "period": x["period"], "behind": x["behind"], "price": x["price"],
        "old_price": x["old_price"], "price_date": data["price_date"], "price_bs": nepali_day(data["price_date"]), "note": x["note"], "facts": facts, "r": _r(r_used, 6), "roe": _r(x["roe"], 6),
        "g_limit": _r(limit if g is None else g, 6), "g_used": _r(g_used, 6), "own_rates": r is not None or g is not None, "value": _r(b["value"], 2), "up": _r(b["up"]),
        "verdict": b["verdict"], "confidence": b["confidence"], "n": b["n"], "weight": b["weight"], "low": _r(b["low"], 2), "high": _r(b["high"], 2),
        "under": _r(b["value"] * (1 - BAND), 2) if b["value"] else None, "over": _r(b["value"] * (1 + BAND), 2) if b["value"] else None,
        "driver": b["driver"] and {**b["driver"], "without": _r(b["driver"]["without"], 2)},
        "methods": [{**m, "value": _r(m["value"], 2), "used": m["key"] in used} for m in ms], "test": PAST_TEST,
    }
    base = cash_base(x)
    if x["cash_flows"]:
        growth = cash_growth(x, g_used)
        rows, after = cash_projection(base, growth, r_used, g_used) if base and base > 0 and r_used - g_used >= MIN_GAP else ([], None)
        out["cash"] = {"years": [{"fy": fy(c["year"]), **{k: _r(c[k] / 1e4) for k in ("profit", "depreciation", "spending", "working", "borrowing", "free")},
                                  "share": _r(c["free"] / x["shares"], 2)} for c in x["cash_flows"]],
                       "base": _r(base, 2), "no_debt": not any(c["owes"] for c in x["cash_flows"]), "growth": _r(growth, 6), "payout": _r(x["cash_payout"], 6),
                       "rows": [[t, _r(v, 2), _r(p, 2)] for t, v, p in rows], "after": _r(after, 2), "hydro": x["sector"] == "Hydro Power"}
    if x["roe"] is not None and x["bvps"] > 0:
        out["residual"] = [[t, _r(a, 6), _r(b_, 2), _r(e, 2), _r(v, 2)] for t, a, b_, e, v in residual_income(x["bvps"], x["roe"], r_used, g_used)]
    return out
