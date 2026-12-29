"""Projected full-year profit and loss, and expected dividends, for every sector.

Fundamentals -> Banks (NRB) -> "P&L, all sectors" and "Dividends, all sectors". Works only from
our own quarterly statements, prices, listed shares and declared dividends.

Profit and loss. For every line of the income statement:

    full year = booked so far + last year's remaining months x pace

``pace`` is one number per company: halfway between 1 and this year's sales against the same months
last year (that ratio held to 0.75-1.35). Because every line moves by the same number, the totals of
the projected statement still add up. Tested on 2018/19-2025/26 it missed by less than Q1 x 4 and
less than repeating last year's profit; ``track`` repeats that test on every load.

Dividend, % of paid-up capital: half last year's dividend + half projected EPS x the company's own
usual payout (middle of its last three profitable years); nil on a loss or when equity is below
paid-up capital.

The commercial banks have better models of their own (bank_year, expected_dividend); their dividends
come from there, so one bank never shows two different figures. Years are AD start years: 2026 is
FY 2083/84. Statement amounts are Rs '000.
"""
from __future__ import annotations

import re
import statistics as st
from collections import defaultdict

from core_analysis.services import company_fundamentals as cf, sector_grading as sg

BANKS = "Commercial Banks"
PACE = (0.75, 1.35)
FIRST_TEST = 2018
FIRST_DIVIDEND_TEST = 2020
OWN_TESTS = 3               # past years a company needs before its own record counts
SHOWN_TESTS = 5
MAX_PAYOUT = 1.2
MIN_RANGE = 20              # past cases needed for a likely range
NP, SALES = sg._ROLE_PATTERNS["net_profit"], sg._ROLE_PATTERNS["revenue"]


def fy_label(year):
    return cf.fy_bs(f"{year}/")


# ------------------------------------------------------------------ pure arithmetic
def pace(now, same):
    """How this year's sales move last year's remaining months."""
    a, b = sg._pick(now, SALES), sg._pick(same, SALES)
    if not a or not b or a <= 0 or b <= 0:
        return 1.0
    return (1 + min(max(a / b, PACE[0]), PACE[1])) / 2


def project(rep, t, year, q):
    """{lines, profit, last, pace} for one company from its report of quarter q, or None."""
    now, same, last = rep.get((t, year, q)), rep.get((t, year - 1, q)), rep.get((t, year - 1, 4))
    if not now or not same or not last or None in (sg._pick(now, NP), sg._pick(same, NP), sg._pick(last, NP)):
        return None
    p = pace(now, same)
    lines = {}
    for code, v in now.items():
        a, b = last.get(code), same.get(code)
        rest = None if v is None or a is None or b is None else (a - b) * p
        lines[code] = (v, rest, None if rest is None else v + rest, a)
    n, s, l = sg._pick(now, NP), sg._pick(same, NP), sg._pick(last, NP)
    return {"lines": lines, "pace": p, "booked": n, "last": l, "best": n + (l - s) * p,
            "sales": sg._pick(last, SALES)}


def miss(estimate, actual):
    return (estimate - actual) / abs(actual) * 100 if actual else None


def past(rep, tickers, q, upto):
    """[{t, year, best, last, actual, scale}]: the same projection from the same point of earlier years."""
    out = []
    for t in tickers:
        for year in range(FIRST_TEST, upto):
            end = rep.get((t, year, 4))
            p = project(rep, t, year, q) if end else None
            actual = sg._pick(end, NP) if end else None
            if p and actual:
                out.append({"t": t, "year": year, "best": p["best"], "last": p["last"], "actual": actual,
                            "straight": p["booked"] * 4 / q,
                            "e": (actual - p["best"]) / p["sales"] if p["sales"] and p["sales"] > 0 else None})
    return out


def band(errors):
    """(low, high) holding the middle 80% of past errors, as shares of last year's sales."""
    v = sorted(e for e in errors if e is not None)
    return (v[int(0.1 * len(v))], v[int(0.9 * len(v))]) if len(v) >= MIN_RANGE else None


def held(cases):
    """[held, cases]: each year's results against a range made only from the other years."""
    n = ok = 0
    for y in {c["year"] for c in cases}:
        b = band(c["e"] for c in cases if c["year"] != y)
        for c in cases:
            if b and c["year"] == y and c["e"] is not None:
                n += 1
                ok += b[0] <= c["e"] <= b[1]
    return [ok, n]


def score(cases):
    """Typical miss, %, of the projection, of last year's profit again and of the straight year."""
    if not cases:
        return None
    return {"n": len(cases), **{k: st.median(abs(miss(c[k], c["actual"])) for c in cases)
                               for k in ("best", "last", "straight")}}


def sureness(typical):
    return None if typical is None else "fair" if typical <= 25 else "rough" if typical <= 50 else "weak"


def payout(eps_of, dividend_of, year):
    """Usual share of profit paid out: the middle of up to three earlier profitable years (None: no history)."""
    v = [min(MAX_PAYOUT, dividend_of(y) / eps_of(y)) for y in range(year - 1, year - 4, -1) if (eps_of(y) or 0) > 0]
    return st.median(v) if v else None


def dividend(last, eps, usual, short_of_capital):
    """Expected dividend, % of paid-up capital."""
    if eps is None:
        return None
    if eps <= 0 or short_of_capital:
        return 0.0
    v = 0.5 * last + 0.5 * eps * (usual or 0.0)
    return v if v >= 0.5 else 0.0


def dividend_score(cases):
    """How often paying or not was right, and the middle miss in points when a dividend was paid."""
    if not cases:
        return None
    paid = [(e, l, a) for e, l, a in cases if a > 0]
    right = lambda i: 100 * st.mean((c[i] > 0) == (c[2] > 0) for c in cases)
    typical = lambda i: st.median(abs(c[i] - c[2]) for c in paid) if paid else None
    return {"n": len(cases), "right": right(0), "right_last": right(1), "miss": typical(0), "miss_last": typical(1)}


# ------------------------------------------------------------------ our data
def load_reports(sector, tickers):
    """({(symbol, year, quarter): {code: amount}}, {code: (order, name)} of the income statement)."""
    from core_analysis.fundamental_views import _sort_code_key
    from core_analysis.models import FinancialStatement as F

    base = F.objects.filter(sector=sector, quarter__in=(1, 2, 3, 4))
    roles = [n for r in ("paidup", "reserves", "equity") for n in sg._ROLE_PATTERNS[r]]
    bs = [c for c in base.filter(fs_type="BS").order_by().values_list("item_code", flat=True).distinct()
          if c.startswith("hp_bs_1") or sg._EQUITY_PART_RE.search(c) or any(sg._tail_re(n).search(c) for n in roles)]
    rep, names = defaultdict(dict), {}
    for fs, extra in (("IS", {}), ("BS", {"item_code__in": bs})):
        for t, fy, q, code, amt, name, order in base.filter(fs_type=fs, ticker__in=tickers, **extra).values_list(
                "ticker", "fiscal_year_ad", "quarter", "item_code", "amount", "item_name", "sorting_code"):
            y = sg._fy_start(fy)
            if not y or y < FIRST_TEST - 4:
                continue
            rep[(t, y, q)][code] = None if amt is None else float(amt)
            if fs == "IS":
                names[code] = ((_sort_code_key(order), code), name or code)
    for items in rep.values():
        cf.balance_reserves(items)
    return dict(rep), names


def load_dividends(tickers):
    """{(symbol, AD start year): (bonus %, cash %)}"""
    from core_analysis.models import ProposedDividend
    return {(s, int(fy[:4]) - 57): (float(b or 0), float(c or 0)) for s, fy, b, c in ProposedDividend.objects.filter(
        symbol__in=tickers).values_list("symbol", "fiscal_year", "bonus_percent", "cash_percent") if fy[:4].isdigit()}


class Payer:
    """Dividend estimates of one sector."""

    def __init__(self, rep, divs, kind):
        self.rep, self.divs, self.kind = rep, divs, kind

    def paid(self, t, y):
        return sum(self.divs.get((t, y), (0.0, 0.0)))

    def eps(self, t, y, q=4, profit=None):
        """Profit as % of paid-up capital."""
        items = self.rep.get((t, y, q)) or {}
        cap = sg._pick(items, sg._ROLE_PATTERNS["paidup"])
        profit = sg._pick(items, NP) if profit is None else profit
        return 100 * profit / cap if cap and cap > 0 and profit is not None else None

    def short(self, t, y, q):
        items = self.rep.get((t, y, q)) or {}
        cap, eq = sg._pick(items, sg._ROLE_PATTERNS["paidup"]), cf.equity_of(items, self.kind)
        return bool(cap and eq is not None and eq < cap)

    def usual(self, t, y):
        return payout(lambda k: self.eps(t, k), lambda k: self.paid(t, k), y)

    def estimate(self, t, y, q, last=None, eps=None):
        if eps is None:
            if q == 4:
                eps = self.eps(t, y)
            else:
                p = project(self.rep, t, y, q)
                eps = self.eps(t, y, q, p["best"]) if p else None
        return dividend(self.paid(t, y - 1) if last is None else last, eps, self.usual(t, y), self.short(t, y, q))

    def cases(self, tickers, q, upto):
        """{symbol: [(estimate, last year's dividend, actual)]}. The newest year counts only once declared."""
        out = defaultdict(list)
        for t in tickers:
            for y in range(FIRST_DIVIDEND_TEST, upto + 1):
                if (t, y, q) not in self.rep or y == upto and (t, y) not in self.divs:
                    continue
                e = self.estimate(t, y, q)
                if e is not None:
                    out[t].append((e, self.paid(t, y - 1), self.paid(t, y)))
        return out


def _cr(v):
    return None if v is None else round(v / 1e4, 4)


def _r(v, n=3):
    return None if v is None else round(v, n)


def _history(divs, t, year):
    return [{"fy": fy_label(y), "bonus": _r(divs[(t, y)][0], 2) if (t, y) in divs else None,
             "cash": _r(divs[(t, y)][1], 2) if (t, y) in divs else None} for y in range(year, year - 4, -1)]


def outlook(sector):
    """Everything both sub-tabs show for one sector."""
    table = cf.sector_table(sector)
    if not table["ok"]:
        return table
    year, q = int(table["period_ad"][:4]), int(table["period_ad"][-1])
    head = {"ok": True, "sector": sector, "q": q, "price_date": table["price_date"], "left_out": table["left_out"],
            "sales": "Net premium" if table["family"] == "insurer" else "Sales"}
    if sector == BANKS:
        return {**head, "profit": None, "dividend": _banks(table)}
    rows = table["rows"]
    listed = [r["symbol"] for r in rows]
    rep, names = load_reports(sector, listed)
    divs = load_dividends(listed)
    out = {**head, "profit": _profit(rows, rep, names, year, q) if q < 4 else None}
    if q == 4:
        out["complete"] = fy_label(year)
    out["dividend"] = _dividends(rows, rep, divs, sg.SECTOR_CONFIG[sector]["kind"], year, q)
    return out


def _own(row, year):
    """(quarter) of a company's own latest report when it belongs to this fiscal year, else None."""
    fy, q = row["period"].split(" Q")
    return int(q) if fy == fy_label(year) else None


def _profit(rows, rep, names, year, q):
    listed = [r["symbol"] for r in rows]
    tests = {k: past(rep, listed, k, year) for k in {_own(r, year) for r in rows} if k and k < 4}
    main = tests.get(q, [])
    sector_miss = score(main)
    out, skipped = [], []
    for r in rows:
        t, k = r["symbol"], _own(r, year)
        p = project(rep, t, year, k) if k and k < 4 else None
        if not p:
            skipped.append({"symbol": t, "why": "last report " + r["period"] if not k or k == 4 else
                            f"no {fy_label(year - 1)} report to compare with"})
            continue
        own = sorted((c for c in tests[k] if c["t"] == t), key=lambda c: -c["year"])
        misses = [abs(miss(c["best"], c["actual"])) for c in own[:SHOWN_TESTS]]
        typical = st.median(misses) if len(misses) >= OWN_TESTS else None
        all_k = score(tests[k])
        b = band(c["e"] for c in tests[k])
        scale = p["sales"] if p["sales"] and p["sales"] > 0 else None
        shares = r["shares"]
        eps = p["best"] / shares if shares else None
        note = ""
        a, s = sg._pick(rep[(t, year - 1, 4)], SALES), sg._pick(rep[(t, year - 1, k)], SALES)
        if a and s and s >= a * 0.999:
            note = f"Last year's Q{k} sales are not below its full-year sales, so last year's reports look wrong."
        lines = []
        profit_line = next((c for n in NP for c, v in p["lines"].items() if v[0] is not None and sg._tail_re(n).search(c)), "")
        if profit_line:           # a new report layout has new line codes; the profit is matched by its name
            p["lines"][profit_line] = (p["booked"], p["best"] - p["booked"], p["best"], p["last"])
        for code, (v, rest, total, last) in sorted(p["lines"].items(), key=lambda x: names[x[0]][0] if x[0] in names else ((), "")):
            if code in names and any((v, total, last)):
                lines.append([re.sub(r"\s*\(Rs\.? ?'?000\)", "", names[code][1]), _cr(v), _cr(rest), _cr(total), _cr(last),
                              int(code == profit_line)])
        out.append({"s": t, "name": r["name"], "price": r["price"], "old_price": r["old_price"], "q": k,
                    "booked": _cr(p["booked"]), "best": _cr(p["best"]), "last": _cr(p["last"]), "pace": _r(p["pace"]),
                    "low": _cr(p["best"] + b[0] * scale) if b and scale else None,
                    "high": _cr(p["best"] + b[1] * scale) if b and scale else None,
                    "eps": _r(eps), "eps_last": _r(p["last"] / shares) if shares else None,
                    "pe": _r(r["price"] / eps) if r["price"] and eps and eps > 0 else None,
                    "miss": _r(typical, 1), "tests": len(misses),
                    "sure": sureness(typical if typical is not None else all_k and all_k["best"]),
                    "note": note, "lines": lines,
                    "track": [{"fy": fy_label(c["year"]), "best": _cr(c["best"]), "actual": _cr(c["actual"]),
                               "miss": _r(miss(c["best"], c["actual"]), 1)} for c in own[:SHOWN_TESTS]]})
    return {"fy": fy_label(year), "last_fy": fy_label(year - 1), "rows": out, "skipped": skipped, "test": sector_miss,
            "sure": sureness(sector_miss and sector_miss["best"]), "held": held(main),
            "first": fy_label(FIRST_TEST), "until": fy_label(year - 1)}


def _dividends(rows, rep, divs, kind, year, q):
    """Last finished year (declared, or estimated from its Q4) and the running year."""
    listed = [r["symbol"] for r in rows]
    done = year if q == 4 else year - 1
    m = Payer(rep, divs, kind)
    full = m.cases(listed, 4, done)
    early = m.cases(listed, q, done) if q < 4 else {}
    out = []
    for r in rows:
        t = r["symbol"]
        declared = divs.get((t, done))
        est = m.estimate(t, done, 4) if (t, done, 4) in rep else None
        this = sum(declared) if declared else est
        k, nxt, why = _own(r, year), None, ""
        if q < 4 and k and k < 4:
            p = project(rep, t, year, k)
            if p and r["shares"]:
                eps = 100 * p["best"] / (r["shares"] * r["face"])     # on today's shares, bonus listed since included
                nxt = m.estimate(t, year, k, last=this or 0.0, eps=eps)
                if nxt == 0:
                    why = ("a loss is projected" if eps <= 0 else "equity is below paid-up capital" if m.short(t, year, k)
                           else "no recent dividends")
        record = (early if q < 4 else full).get(t, [])
        out.append({"s": t, "name": r["name"], "price": r["price"], "face": r["face"], "history": _history(divs, t, done),
                    "bonus": _r(declared[0], 2) if declared else None, "cash": _r(declared[1], 2) if declared else None,
                    "declared": _r(sum(declared), 2) if declared else None, "estimate": _r(est, 2), "next": _r(nxt, 2), "why": why,
                    "usual": _r(m.usual(t, year if q < 4 else done)),
                    "yield": _r(nxt * r["face"] / r["price"]) if nxt is not None and r["price"] else None,
                    "right": [sum((e > 0) == (a > 0) for e, _, a in record), len(record)]})
    flat = lambda d: dividend_score([c for v in d.values() for c in v])
    return {"done": fy_label(done), "next": fy_label(year) if q < 4 else None, "rows": out, "test_done": flat(full), "test_next": flat(early),
            "undeclared": sum(x["declared"] is None for x in out), "first": fy_label(FIRST_DIVIDEND_TEST), "model": "sector"}


def _banks(table):
    """The commercial banks' own dividend model, in the shape of ``_dividends``."""
    from core_analysis.services import expected_dividend as ed
    prices = {r["symbol"]: r["price"] for r in table["rows"]}
    names = {r["symbol"]: r["name"] for r in table["rows"]}
    figs, divs = ed.load_figures(), ed.load_dividends()
    d = ed.report(figs=figs, dividends=divs, closes=prices)
    if not d:
        return None
    m, done = ed.Model(figs, divs), int(d["fy"][:4])

    def cases(q):
        out = defaultdict(list)
        for s in ed.BANKS:
            for y in range(ed.FIRST_TEST_YEAR, done + 1):
                e = None if y - 1 < ed.MERGED_FROM.get(s, 0) or y == done and (s, y) not in divs else m.estimate(s, y, q)
                if e is not None:
                    out[s].append((0.0 if e <= ed.NIL_BELOW else e, m.paid(s, y - 1), m.paid(s, y)))
        return out
    full, early = cases(4), cases(d["next_q"]) if d["next_q"] else {}
    ad = {(s, y - 57): v for (s, y), v in divs.items()}
    rows = []
    for r in d["rows"]:
        s, rec = r["symbol"], (early or full).get(r["symbol"], [])
        rows.append({"s": s, "name": names.get(s, ""), "price": r["price"], "face": 100.0, "history": _history(ad, s, done - 57),
                     "bonus": _r(r["bonus"], 2), "cash": _r(r["cash"], 2), "declared": _r(r["declared"], 2), "estimate": _r(r["estimate"], 2),
                     "next": _r(r["next"], 2), "why": " ".join(r["notes"]), "usual": None,
                     "yield": _r(r["next_yield"]), "right": [sum((e > 0) == (a > 0) for e, _, a in rec), len(rec)]})
    flat = lambda x: dividend_score([c for v in x.values() for c in v])
    return {"done": d["fy"], "next": d["next_fy"] if d["next_q"] else None, "rows": rows, "test_done": flat(full), "test_next": flat(early),
            "undeclared": d["undeclared"], "first": ed.fy_label(ed.FIRST_TEST_YEAR), "model": "banks"}
