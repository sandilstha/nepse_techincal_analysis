"""One company's fundamentals, every company of a sector side by side, and what a share is worth.

The three tabs (Fundamentals -> Company fundamentals, Sector comparison, Intrinsic value) read the same
``sector_table``, so a company's figure and the sector median beside it always come
from one calculation. Everything is worked out from our own statements
(FinancialStatement), NEPSE's listed shares, our closing prices and declared dividends.

Profit is given on two bases:
  * 12 months: this year to date + last year's full year - last year's same quarter.
    The default: in a test over 2018-2025 it came closer to the year's real profit
    than Q1 x 4 in almost every sector.
  * annualised: the year to date x 4 / quarter, as most Nepali reports print EPS.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict

from django.core.cache import cache

from core_analysis.services import sector_grading as sg

CACHE_TTL = 900
VERSION = 5            # 5: right-share money in book value, hotels' full assets

_ASSETS = ("total_assets", "total_uses_of_funds", "assets")
_DEPOSITS = ("deposits",)
_LOANS = ("loans", "loan_and_advances")
_REVENUE = ("total_operating_income", "income_from_sale_of_energy", "sales_less_return",
            "revenue_from_operations", "total_income", "total_income_from_operations")

# key-stat lines (fractions) by the tail of their code, and the Kalash name that fills a gap (percent)
_RATIOS = {
    "npl": (r"npl_to_total_loan$", "NPL to Total Loan"),
    "car": (r"capital_fund_to_rwa$", "Capital Fund to RWA"),
    "cover": (r"total_loan_loss_provision_to_total_npl$", "Loan Loss Prov. to NPL"),
    "cof": (r"cost_of_funds$", "Cost of Funds"),
    "cd": (r"credit_deposit_ratio", "Credit to Deposit Ratio"),
    "base_rate": (r"_base_rate$", "Base Rate"),
    "spread": (r"net_interest_spread$", "Interest Rate Spread"),
}

# (key, label, group, better, format, what it means). better: 1 higher, -1 lower, 0 neither.
_COMMON = [
    ("eps", "EPS", "key", 1, "num", "Profit per share, Rs, on the shares listed today"),
    ("pe", "P/E", "key", -1, "x", "Price ÷ EPS. Blank for a loss"),
    ("bvps", "Book value", "key", 0, "num", "Shareholders' money per share, Rs, preference capital left out"),
    ("pb", "P/B", "key", -1, "x", "Price ÷ book value"),
    ("roe", "ROE", "key", 1, "pct", "Profit ÷ shareholders' equity"),
    ("roa", "ROA", "key", 1, "pct", "Profit ÷ total assets"),
    ("profit_growth", "Profit growth", "key", 1, "pct", "Year-to-date profit against the same months last year"),
    ("div_yield", "Dividend yield", "key", 1, "pct", "Latest declared dividend, cash and bonus, ÷ price"),
    ("mcap", "Market cap", "size", 0, "cr", "Price × ordinary shares, Rs crore"),
    ("profit", "Net profit", "size", 0, "cr", "Year to date, Rs crore"),
]
_BANK = [
    ("npl", "NPL", "own", -1, "pct", "Bad loans ÷ total loans"),
    ("car", "Capital adequacy", "own", 1, "pct", "Capital fund ÷ risk-weighted assets"),
    ("cover", "Loss cover", "own", 1, "pct", "Loan-loss provision ÷ bad loans"),
    ("spread", "Spread", "own", 0, "pct", "Average lending rate less average deposit rate"),
    ("cof", "Cost of funds", "own", -1, "pct", "Average interest paid on deposits and borrowing"),
    ("base_rate", "Base rate", "own", -1, "pct", "The floor the bank prices loans from"),
    ("cd", "CD ratio", "own", 0, "pct", "Loans ÷ deposits, NRB's calculation"),
    ("deposits", "Deposits", "size", 0, "cr", "Rs crore"),
    ("deposit_growth", "Deposit growth", "size", 1, "pct", "Against the same quarter last year"),
    ("loans", "Loans", "size", 0, "cr", "Rs crore"),
    ("loan_growth", "Loan growth", "size", 1, "pct", "Against the same quarter last year"),
]
_INSURER = [
    ("premium", "Net premium", "own", 0, "cr", "Net earned premium, year to date, Rs crore"),
    ("premium_growth", "Premium growth", "own", 1, "pct", "Against the same months last year"),
    ("claims_ratio", "Claims ratio", "own", 0, "pct", "Net claims and benefits ÷ net premium"),
    ("assets", "Total assets", "size", 0, "cr", "Rs crore"),
]
_COMPANY = [
    ("net_margin", "Net margin", "own", 1, "pct", "Net profit ÷ sales, year to date"),
    ("revenue_growth", "Sales growth", "own", 1, "pct", "Against the same months last year"),
    ("debt_equity", "Debt / equity", "own", -1, "x", "Loans ÷ shareholders' equity"),
    ("revenue", "Sales", "size", 0, "cr", "Year to date, Rs crore"),
    ("assets", "Total assets", "size", 0, "cr", "Rs crore"),
]


HIDDEN = {"Investment": ("debt_equity",)}     # CIT holds deposits, HIDCL lends: "debt" means nothing here
OLD_PRICE_DAYS = 14


def family(sector):
    if sector in ("Life Insurance", "Non Life Insurance"):
        return "insurer"
    return "bank" if sg.SECTOR_CONFIG.get(sector, {}).get("kind") == "bfi" else "company"


def metrics(sector):
    extra = {"bank": _BANK, "insurer": _INSURER, "company": _COMPANY}[family(sector)]
    own = {"bank": "Banking ratios", "insurer": "Insurance ratios", "company": "Operating ratios"}[family(sector)]
    names = {"key": "Key figures", "own": own, "size": "Size and growth"}
    rows = _COMMON + [m for m in extra if m[0] not in HIDDEN.get(sector, ())]
    return {"groups": [{"key": g, "label": names[g]} for g in ("key", "own", "size")],
            "metrics": [{"key": k, "label": l, "group": g, "better": b, "fmt": f, "help": h}
                        for g0 in ("key", "own", "size") for k, l, g, b, f, h in rows if g == g0]}


def fy_bs(fy):
    """'2026/27' -> '2083/84'."""
    a = int(str(fy)[:4]) + 57
    return f"{a}/{str(a + 1)[-2:]}"


def balance_reserves(items):
    """Put right, from the report's own lines, two that some hydros and hotels file wrongly.

    A hydro's reserves are its sources of funds less capital and long-term debt: the filed line
    sometimes leaves out "other equity"; the total never does.
    """
    sg.settle_hotel(items)
    get = lambda n: items.get(n)
    total, paid = get("hp_bs_140_total_sources_of_funds"), get("hp_bs_100_paid_up_capital")
    debt = get("hp_bs_130_long_term_liabilities")
    if total and paid and debt is not None:
        items["hp_bs_120_reserves"] = total - paid - debt - (get("hp_bs_110_share_premium") or 0)
    return items


def equity_of(items, kind):
    """Total equity, Rs '000 (None when the balance sheet has no capital line)."""
    paid = sg._pick(items, sg._ROLE_PATTERNS["paidup"])
    if not paid or paid <= 0:
        return None
    if kind == "bfi":
        return paid + (sg._pick(items, sg._ROLE_PATTERNS["reserves"]) or 0.0)
    total = sg._pick(items, sg._ROLE_PATTERNS["equity"])
    return total or paid + sum(a for c, a in items.items() if a is not None and sg._EQUITY_PART_RE.search(c))


def assets_of(items):
    if any(c.startswith("ht_bs_") for c in items):          # a hotel's own total is after current liabilities
        parts = [sg._pick(items, (n,)) for n in ("total_non_current_assets", "total_current_assets")]
        if all(parts):
            return sum(parts)
    for name in _ASSETS:                 # one at a time: "assets" is often an empty heading
        v = sg._pick(items, (name,))
        if v:
            return v
    net, short = sg._pick(items, ("application_of_funds",)), sg._pick(items, ("total_short_term_liabilities",))
    return net + (short or 0.0) if net else None      # the hydro layout nets current liabilities off


def twelve_months(now, quarter, last_year, last_same):
    """Trailing twelve months of a year-to-date figure, or None when a piece is missing."""
    if now is None:
        return None
    if quarter == 4:
        return now
    return None if last_year is None or last_same is None else now + last_year - last_same


def growth(now, before):
    return now / before - 1 if now is not None and before and before > 0 else None


def ratio(a, b):
    return a / b if a is not None and b and b > 0 else None


def preference_dividends(sector, chosen):
    """{symbol: preference dividend of a year, Rs '000}, read from the EPS a bank itself reports."""
    if sector != "Commercial Banks":
        return {}
    from core_analysis.services import expected_dividend as ed
    model = ed.Model(ed.load_figures(), {})
    return {t: model.preference(t, int(fy[:4]) + 57, q) for t, (fy, q) in chosen.items()}


def company_row(items, prior, prior_year, quarter, price, shares, pref, face, dps, ratios, kind, fam, pref_dividend=0.0, raised=0.0):
    """Every figure of one company for one quarter. Pure: no database.

    ``pref_dividend`` belongs to preference shareholders, so EPS and ROE are worked out after it.
    ``raised`` was paid in for right shares after the report: in book value, not in the equity profit was earned on."""
    profit = sg._pick(items, sg._ROLE_PATTERNS["net_profit"])
    equity = equity_of(items, kind)
    if profit is None or equity is None:
        return None
    paid = sg._pick(items, sg._ROLE_PATTERNS["paidup"])
    pref = min(max(pref or 0.0, 0.0), paid * 0.6)
    shares = shares or (paid - pref) / face
    equity -= pref
    assets = assets_of(items)
    bvps = (equity + raised) / shares
    np_role = sg._ROLE_PATTERNS["net_profit"]
    year = {"ttm": twelve_months(profit, quarter, sg._pick(prior_year, np_role), sg._pick(prior, np_role)),
            "ann": profit * 4.0 / quarter}
    row = {"bvps": bvps, "pb": ratio(price, bvps), "profit": profit / 1e4,
           "profit_growth": growth(profit, sg._pick(prior, np_role)),
           "div_yield": dps * face / price / 100 if price and dps is not None else (0.0 if price else None),
           "mcap": shares * price / 1e4 if price else None}
    for basis, np in year.items():
        own = None if np is None else np - pref_dividend
        eps = None if own is None else own / shares
        row[basis] = {"eps": eps, "pe": ratio(price, eps) if eps and eps > 0 else None,
                      "roe": ratio(own, equity), "roa": ratio(np, assets)}
    if fam == "bank":
        dep, loan = sg._pick(items, _DEPOSITS), sg._pick(items, _LOANS)
        row.update(ratios, deposits=dep and dep / 1e4, loans=loan and loan / 1e4,
                   deposit_growth=growth(dep, sg._pick(prior, _DEPOSITS)),
                   loan_growth=growth(loan, sg._pick(prior, _LOANS)))
    elif fam == "insurer":
        prem = sg._pick(items, sg._ROLE_PATTERNS["net_premium"])
        row.update(premium=prem and prem / 1e4, assets=assets and assets / 1e4,
                   premium_growth=growth(prem, sg._pick(prior, sg._ROLE_PATTERNS["net_premium"])),
                   claims_ratio=ratio(sg._pick(items, sg._ROLE_PATTERNS["net_claims"]), prem))
    else:
        rev, borrow = sg._pick(items, _REVENUE), sg._borrowings(items)
        row.update(net_margin=ratio(profit, rev), revenue=rev and rev / 1e4, assets=assets and assets / 1e4,
                   revenue_growth=growth(rev, sg._pick(prior, _REVENUE)),
                   debt_equity=ratio(borrow, equity))
    return row


def bank_ratios(sector, chosen):
    """{ticker: {npl, car, ...}} for each company's own latest quarter; 0 means not reported."""
    from core_analysis.models import FinancialStatement, KalashStatement

    out = defaultdict(dict)
    fys = {p[0] for p in chosen.values()}
    for t, fy, q, code, amt in FinancialStatement.objects.filter(
            sector=sector, fs_type="KS", ticker__in=list(chosen), fiscal_year_ad__in=fys).values_list(
            "ticker", "fiscal_year_ad", "quarter", "item_code", "amount"):
        if amt and chosen[t] == (fy, q):
            for key, (rx, _) in _RATIOS.items():
                if re.search(rx, code):
                    out[t][key] = float(amt)
    short = [t for t in chosen if len(out[t]) < len(_RATIOS)]
    for t, fy, q, items in KalashStatement.objects.filter(
            ticker__in=short, fs_type="KF", fiscal_year_ad__in=fys).values_list(
            "ticker", "fiscal_year_ad", "quarter", "items"):
        if chosen[t] != (fy, q):
            continue
        lines = {i["name"]: i["value"] for i in (json.loads(items) if isinstance(items, str) else items)}
        for key, (_, name) in _RATIOS.items():
            if lines.get(name) and key not in out[t]:
                out[t][key] = float(lines[name]) / 100
    return {t: {k: out[t].get(k) for k in _RATIOS} for t in chosen}


def _listed(sector=None):
    """{symbol: (name, sector)}: NEPSE's ordinary shares, and active companies missing from its list.

    NLO, SFCL and WNLB have statements and past prices but are not in the exchange's
    current list, so the company profile fills them in. Suspended companies stay out.
    """
    from core_analysis.models import CompanyProfile, ListedShares
    every = {s: (n, sec) for s, n, sec in ListedShares.objects.filter(instrument="EQ")
             .values_list("symbol", "security_name", "sector")}
    known = set(ListedShares.objects.values_list("symbol", flat=True))
    for s, n, sec in CompanyProfile.objects.filter(
            status__iexact="Active", sector_name__in=list(sg.SECTOR_CONFIG)).values_list(
            "symbol", "security_name", "sector_name"):
        if s not in known and not _promoter(s, every):
            every[s] = (n or s, sec)
    return {s: v for s, v in every.items() if sector is None or v[1] == sector}


def _round(v):
    if isinstance(v, dict):
        return {k: _round(x) for k, x in v.items()}
    return round(v, 6) if isinstance(v, float) else v


def _table_key(sector):
    return f"company_fund_v{VERSION}_" + re.sub(r"\W+", "_", sector)


def forget():
    """Drop the short-lived copies of the sector tables and what they are built from."""
    cache.delete_many([_table_key(s) for s in sg.SECTOR_CONFIG] + ["expdiv:figures:v3"] +
                      ["sector_grading_fys_" + re.sub(r"\W+", "_", s) for s in sg.SECTOR_CONFIG])


def sector_table(sector):
    """Every listed company of a sector on its latest quarter."""
    if sector not in sg.SECTOR_CONFIG:
        return {"ok": False, "error": "Pick a sector from the list."}
    key = _table_key(sector)
    hit = cache.get(key)
    if hit is not None:
        return hit
    listed = _listed(sector)
    data, types = sg._load_statements(sector)
    kind, fam = sg.SECTOR_CONFIG[sector]["kind"], family(sector)
    chosen = {}
    for t in listed:
        full = [p for p in data.get(t, {}) if types[(t, *p)] >= {"BS", "IS"}]
        if full:
            chosen[t] = max(full, key=lambda p: sg._qindex(*p))
    if not chosen:
        return {"ok": False, "error": f"No statements for {sector}."}
    newest = max(chosen.values(), key=lambda p: sg._qindex(*p))
    for t in chosen:
        for items in data[t].values():
            balance_reserves(items)
    prices, price_date = sg._latest_prices(list(chosen))
    dividends = sg._latest_dividends(list(chosen))
    dates = {t: d for t, (d, _) in sg._recent_closes().items()}
    basis = sg._share_basis(sector, chosen, data)
    ratios = bank_ratios(sector, chosen) if fam == "bank" else {}
    pref_dividend = preference_dividends(sector, chosen)
    rows, left_out = [], []
    for t, (fy, q) in sorted(chosen.items()):
        if sg._qindex(*newest) - sg._qindex(fy, q) > sg.MAX_QUARTERS_BEHIND:
            left_out.append({"symbol": t, "why": f"last report {fy_bs(fy)} Q{q}"})
            continue
        shares, pref, face, note, raised = basis.get(t, (None, 0.0, 100.0, "", 0.0))
        last = sg._prev_fy(fy)
        dps, dps_fy = dividends.get(t, (None, None))
        row = company_row(data[t][(fy, q)], data[t].get((last, q), {}), data[t].get((last, 4), {}), q,
                          prices.get(t), shares, pref, face, dps, ratios.get(t, {}), kind, fam, pref_dividend.get(t, 0.0), raised)
        if row is None:
            left_out.append({"symbol": t, "why": "no capital or profit line"})
            continue
        if pref_dividend.get(t):
            note = "; ".join(filter(None, (note, f"EPS is after a preference dividend of Rs {pref_dividend[t] / 1e4:,.1f} crore a year")))
        rows.append(dict(_round(row), shares=shares, face=face, pref=pref, raised=raised, pref_dividend=pref_dividend.get(t, 0.0), symbol=t, name=listed[t][0], price=prices.get(t), period=f"{fy_bs(fy)} Q{q}",
                         behind=(fy, q) != newest, old_price=_old(dates.get(t), price_date), dps=dps, dps_fy=dps_fy, share_note=note))
    left_out += [{"symbol": t, "why": "no recent statements"} for t in sorted(set(listed) - set(chosen))
                 if not (_promoter(t, listed) or t.endswith("PO") or "promoter" in listed[t][0].lower())]
    out = {"ok": True, "sector": sector, "family": fam, **metrics(sector), "rows": rows, "left_out": left_out,
           "period": f"{fy_bs(newest[0])} Q{newest[1]}", "period_ad": f"{newest[0]} Q{newest[1]}",
           "price_date": price_date.isoformat() if price_date else None}
    cache.set(key, out, CACHE_TTL)
    return out


def _old(day, newest):
    """'30 Sep 2026' when a company last traded well before the others, else ''."""
    if newest is None or day and (newest - day).days <= OLD_PRICE_DAYS:
        return ""
    return f"{day.day} {day:%b %Y}" if day else "over 4 months ago"


def _promoter(symbol, listed):
    """HBLPO, CZBILP ...: a promoter share listed beside the ordinary one."""
    stem = symbol[:-2] if symbol.endswith("PO") else symbol[:-1] if symbol.endswith("P") else ""
    return bool(stem) and any(s != symbol and s.startswith(stem) for s in listed)


def companies():
    """Listed ordinary shares with statements, for the search box."""
    from core_analysis.models import FinancialStatement
    key = f"company_fund_list_v{VERSION}"
    hit = cache.get(key)
    if hit is None:
        have = set(FinancialStatement.objects.order_by().values_list("ticker", flat=True).distinct())
        hit = [{"symbol": s, "name": n, "sector": sec} for s, (n, sec) in sorted(_listed().items()) if s in have]
        cache.set(key, hit, CACHE_TTL)
    return hit


STATEMENTS = (("KS", "Key stats"), ("IS", "Income statement"), ("BS", "Balance sheet"))


def company(symbol):
    """Statements of every quarter we hold, newest first, and the figures the charts draw."""
    from core_analysis.fundamental_views import _fmt_for, _sort_code_key
    from core_analysis.models import FinancialStatement

    who = _listed().get(symbol)
    rows = list(FinancialStatement.objects.filter(ticker=symbol, quarter__in=(1, 2, 3, 4)).values_list(
        "fiscal_year_ad", "quarter", "fs_type", "item_code", "item_name", "sorting_code", "unit", "amount", "sector"))
    if not rows or not who:
        return {"ok": False, "error": f"No statements held for {symbol}."}
    sector = who[1]
    data, lines = defaultdict(dict), defaultdict(dict)
    for fy, q, fs, code, name, order, unit, amt, _ in rows:
        if not sg._fy_start(fy):
            continue
        data[(fy, q)][code] = None if amt is None else float(amt)
        lines[fs].setdefault(code, {"name": name or code, "order": order, "fmt": _fmt_for(unit)})
    for items in data.values():
        balance_reserves(items)
    periods = sorted(data, key=lambda p: sg._qindex(*p), reverse=True)
    statements = {}
    for fs, label in STATEMENTS:
        table = []
        for code, ln in sorted(lines.get(fs, {}).items(), key=lambda kv: (_sort_code_key(kv[1]["order"]), kv[0])):
            values = [data[p].get(code) for p in periods]
            if any(values):
                table.append({"name": ln["name"], "fmt": ln["fmt"], "total": ln["name"].isupper(), "values": values})
        statements[fs] = {"label": label, "rows": table}

    kind = sg.SECTOR_CONFIG.get(sector, {}).get("kind", "general")
    np_role = sg._ROLE_PATTERNS["net_profit"]
    dated = [p for p in periods if equity_of(data[p], kind) is not None]
    basis = sg._share_basis(sector, {symbol: dated[0]}, {symbol: data}).get(symbol) if dated else None
    shares, pref = (basis[0], basis[1]) if basis else (None, 0.0)
    pref_dividend = preference_dividends(sector, {symbol: dated[0]}).get(symbol, 0.0) if dated else 0.0
    series = []
    for fy, q in periods:
        items, last = data[(fy, q)], sg._prev_fy(fy)
        np = sg._pick(items, np_role)
        before = sg._pick(data.get((fy, q - 1), {}), np_role) if q > 1 else 0.0
        year = twelve_months(np, q, sg._pick(data.get((last, 4), {}), np_role), sg._pick(data.get((last, q), {}), np_role))
        eq = equity_of(items, kind)
        series.append({"profit": np, "alone": None if np is None or before is None else np - before, "ttm": year,
                       "eps": (year - pref_dividend) / shares if year is not None and shares else None,
                       "roe": ratio(None if year is None else year - pref_dividend, eq - pref) if eq else None})
    return {"ok": True, "symbol": symbol, "name": who[0], "sector": sector,
            "periods": [{"fy": fy_bs(fy), "ad": fy, "q": q} for fy, q in periods],
            "statements": statements, "series": _round_rows(series)}


def _round_rows(rows):
    return [_round(r) for r in rows]
