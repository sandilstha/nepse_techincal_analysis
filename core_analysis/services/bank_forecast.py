"""Forecast of the commercial banks' next quarter, and the accuracy test behind it.

Walk-forward over every quarter NRB's monthly file covers. Each forecast uses only
what was known at one of three moments (``STAGES``) and is scored against the
published quarterly statement, for that quarter alone (not fiscal-year-to-date).

    Net interest income   loans x the bank's own recent margin, averaged with
                          (1 month in) or completed by (2 months in) NRB's months
    Other income - costs  half last 4 quarters' average, half same quarter last year
    Provisions            average of the last 8 quarters
    Net profit            0.65 x (the three above); 0.65 is net / pre-tax profit

Results are kept apart for FY 2081/82 ("early") and the quarters since ("late"), and
two plain guesses run beside each forecast: last quarter again, and the last 4
quarters' average. The verdict needs the gain in both periods. The methods were
settled with both periods in view, so new quarters may miss by a little more.

``next_quarter`` forecasts the first quarter most banks have not published. Net profit
is given only as a range (``profit_ranges``), sized by each bank's own past misses.

``statement`` spreads one bank's forecast over the published profit and loss lines. Every
line uses the same rules, so the lines add up to the totals above.

Quarters are numbered t = BS year x 4 + quarter. Amounts are Rs million.
"""
from __future__ import annotations

import statistics as st
from collections import defaultdict

from core_analysis.models import BankSpread, FinancialStatement, NrbBfiMonthly, NrbInstitution, NrbKfi
from core_analysis.services.expected_dividend import BANKS

STAGES = (0, 1, 2)                    # NRB months of the quarter already published
AFTER_TAX = 0.65
FIRST = (2081, 1)                     # a year of NRB months is needed first
EARLY_END = (2081, 4)                 # last quarter of the "early" period
GAIN = 0.9                            # must cut the best plain guess's miss by a tenth
RANGE = (0.1, 0.9)                    # 8 in 10 past results fell inside
POOL_WEIGHT = 4                       # a bank's own misses count against this many average ones
LINES = ("nii", "other", "ppop", "provision", "profit")

# The published statement, in order: (key, item code, label, kind). "total" lines are sums;
# "after" lines come after net profit and are shown as published only.
STATEMENT = (
    ("ii", "cb_is_401_interest_income", "Interest income", "line"),
    ("ie", "cb_is_402_interest_expense", "Interest expense", "line"),
    ("nii", "cb_is_403_net_interest_income", "Net interest income", "total"),
    ("fee_in", "cb_is_404_fees_and_commission_income", "Fee and commission income", "line"),
    ("fee_out", "cb_is_405_fees_and_commission_expense", "Fee and commission expense", "line"),
    ("trading", "cb_is_408_net_trading_income", "Net trading income", "line"),
    ("other_in", "cb_is_409_other_operating_income", "Other operating income", "line"),
    ("income", "cb_is_410_total_operating_income", "Total operating income", "total"),
    ("staff", "cb_is_420_1_staff_expenses", "Staff expenses", "line"),
    ("office", "cb_is_420_2_other_operating_expenses", "Other operating expenses", "line"),
    ("depreciation", "cb_is_420_3_depreciation_and_amortization", "Depreciation and amortisation", "line"),
    ("ppop", None, "Profit before provisions", "total"),
    ("provision", "cb_is_411_impairment_charge", "Impairment (loan-loss provisions)", "line"),
    ("op", "cb_is_430_operating_profit", "Operating profit", "total"),
    ("nonop_in", "cb_is_431_non_operating_income", "Non-operating income", "line"),
    ("nonop_out", "cb_is_432_non_operating_expense", "Non-operating expense", "line"),
    ("pbt", "cb_is_440_profit_before_tax", "Profit before tax", "total"),
    ("tax", None, "Income tax", "line"),
    ("profit", "cb_is_450_profit_loss_for_the_period", "Net profit", "total"),
    ("statutory", "cb_is_462_profit_required_to_be_appropriated_to_statutory_reserve", "To statutory reserve", "after"),
    ("regulatory", "cb_is_463_profit_required_to_be_transferred_to_regulatory_reserve", "To regulatory reserve", "after"),
    ("distributable", "cb_is_470_distributable_profit", "Distributable profit", "after"),
)
_PUB = {code: key for key, code, _, _ in STATEMENT if code}
_PUB["cb_bs_310_paid_up_capital"] = "paid_up"          # a balance, not a flow: never take quarters from it
_PUB["cb_ks_509_eps_annualized"] = "eps"              # thousand Rs a share, as every amount is divided by 1000
_PUB["cb_ks_541_outstanding_shares"] = "shares"       # ordinary shares, million; paid-up also holds preference shares
_NRB = {"Income / Interest Income": "ii", "Expenses / Interest Expense": "ie",
        "Assets / LOANS & ADVANCES (Including Bills Purchased)": "loans",
        "Liabilities / DEPOSITS": "deposits",
        "Expenses / Net Profit": "np", "Income / Net Loss": "nl",
        "Income / Commission and Discount": "commission", "Expenses / Commission Expense": "commission_out",
        "Income / Exchange Flactuation Income / Due to Foreign Currency Transaction": "fx_deal",
        "Income / Exchange Flactuation Income / Due to Change in Exchange Rate": "fx_rate",
        "Expenses / Foreign Exchange Loss": "fx_loss",
        "Income / Other Operating Income": "other_op", "Income / Non Operating Income": "non_op",
        "Expenses / Staff Expense": "staff", "Expenses / Provision for Staff Bonus": "bonus",
        "Expenses / Office Operating Expenses": "office",
        "Expenses / Provision for Risk": "risk", "Income / Write Back from Provisions for loss": "write_back",
        "Income / Recovery of written-off Loan": "recovery", "Income / Income from Extra Ordinary transactions": "extra",
        "Expenses / Loan Written Off": "written_off", "Expenses / Non Operating Expense": "non_op_out",
        "Expenses / Others": "others", "Expenses / Provision for Income Tax": "tax"}
# Statement line = NRB lines (added, taken away). Together they use every NRB income and expense
# line once, so the month's statement always ends at NRB's own net profit.
_FROM_NRB = {
    "ii": (("ii",), ()), "ie": (("ie",), ()), "fee_in": (("commission",), ()), "fee_out": (("commission_out",), ()),
    "trading": (("fx_deal",), ()), "other_in": (("other_op", "fx_rate", "non_op"), ("fx_loss",)),
    "staff": (("staff", "bonus"), ()), "office": (("office",), ()),       # NRB counts depreciation in office costs
    "provision": (("risk",), ("write_back",)), "nonop_in": (("recovery", "extra"), ()),
    "nonop_out": (("written_off", "non_op_out", "others"), ()), "tax": (("tax",), ()),
}
SAME = 0.05                           # NRB's line is "the same" as the published one within this
_MONTHS = {1: (4, 5, 6), 2: (7, 8, 9), 3: (10, 11, 12), 4: (1, 2, 3)}


def quarter_no(year, q):
    return year * 4 + q


def split(t):
    y, q = divmod(t - 1, 4)
    return y, q + 1


def label(t):
    y, q = split(t)
    return f"{y}/{(y + 1) % 100:02d} Q{q}"


def months(t):
    y, q = split(t)
    return [f"{y + (q == 4)}-{m:02d}" for m in _MONTHS[q]]


def _before(period):
    y, m = int(period[:4]), int(period[5:])
    return f"{y - (m == 1)}-{(m - 2) % 12 + 1:02d}"


def load():
    """(published YTD, NRB months, monthly spreads, quarter-end spreads)."""
    pub, nrb = defaultdict(dict), defaultdict(dict)
    for sym, fy, q, code, v in (FinancialStatement.objects
                                .filter(ticker__in=BANKS, item_code__in=_PUB, quarter__gte=1)
                                .values_list("ticker", "fiscal_year_ad", "quarter", "item_code", "amount")):
        if v is not None:
            pub[(sym, quarter_no(int(fy[:4]) + 57, q))][_PUB[code]] = float(v) / 1000
    codes = dict(NrbInstitution.objects.filter(symbol__in=BANKS).values_list("nrb_code", "symbol"))
    for code, p, item, v in (NrbBfiMonthly.objects
                             .filter(nrb_code__in=codes, sheet__in=("PL", "BS"), item__in=_NRB)
                             .values_list("nrb_code", "period", "item", "value")):
        nrb[(codes[code], p)][_NRB[item]] = float(v or 0)
    spreads = {(s, p): float(v) for s, p, v in BankSpread.objects
               .filter(symbol__in=BANKS, spread__isnull=False).values_list("symbol", "period", "spread")}
    kfi = {(codes[c], p): float(v) for c, p, v in NrbKfi.objects
           .filter(nrb_code__in=codes, metric="spread", value__isnull=False)
           .values_list("nrb_code", "period", "value")}
    return dict(pub), dict(nrb), spreads, kfi


class Forecaster:
    """Every method returns None when something it needs is missing."""

    def __init__(self, pub, nrb, spreads=None, kfi=None):
        self.pub, self.nrb, self.spreads, self.kfi = pub, nrb, spreads or {}, kfi or {}

    # ---- what was published
    def actual(self, s, t, line):
        if line == "tax":
            a, b = self._own(s, t, "pbt"), self._own(s, t, "profit")
            return None if a is None or b is None else a - b
        if line == "ppop":
            a, b = self._own(s, t, "op"), self._own(s, t, "provision")
            return None if a is None or b is None else a + b
        if line == "other":
            a, b = self.actual(s, t, "ppop"), self._own(s, t, "nii")
            return None if a is None or b is None else a - b
        return self._own(s, t, line)

    def _own(self, s, t, line):
        """The quarter alone: statements are fiscal-year-to-date."""
        a = self.pub.get((s, t), {}).get(line)
        if a is None or split(t)[1] == 1:
            return a
        b = self.pub.get((s, t - 1), {}).get(line)
        return None if b is None else a - b

    def mean(self, s, t, line, n, need=None):
        v = [x for x in (self.actual(s, u, line) for u in range(t - n, t)) if x is not None]
        return st.mean(v) if len(v) >= (need or n) else None

    # ---- NRB months
    def _months_sum(self, s, t, n, line):
        value = (lambda m: m["ii"] - m["ie"]) if line == "nii" else (lambda m: m[line])
        total = 0.0
        for p in months(t)[:n]:
            m = self.nrb.get((s, p))
            prev = {"ii": 0, "ie": 0} if p.endswith("-04") else self.nrb.get((s, _before(p)))
            if not m or prev is None:
                return None
            total += value(m) - value(prev)
        return total

    def nrb_profit(self, s, t):
        """Net profit of the quarter from NRB's own quarter-end month."""
        m, prev = self.nrb.get((s, months(t)[2])), self.nrb.get((s, _before(months(t)[0])))
        if not m or (split(t)[1] > 1 and not prev):
            return None
        net = lambda x: x["np"] - x.get("nl", 0)
        return net(m) - (net(prev) if split(t)[1] > 1 else 0)

    def loans(self, s, t, n):
        """Average loans over the quarter; months not yet known grow at the bank's own 12-month pace."""
        ps = [_before(months(t)[0])] + months(t)[:n]
        v = [self.nrb.get((s, p), {}).get("loans") for p in ps]
        if None in v or not v:
            return None
        g = self.loan_growth(s, ps[-1])
        pace = 1.0 if g is None else (1 + g) ** (1 / 12)
        return st.mean(v + [v[-1] * pace ** k for k in range(1, 5 - len(v))])

    def loan_growth(self, s, period):
        """Loans at ``period`` against 12 months earlier, as a fraction."""
        a = self.nrb.get((s, period), {}).get("loans")
        b = self.nrb.get((s, f"{int(period[:4]) - 1}{period[4:]}"), {}).get("loans")
        return a / b - 1 if a and b else None

    def _margin(self, s, t, line="nii"):
        r = []
        for u in range(t - 3, t):
            amount, loans = self.actual(s, u, line), self.loans(s, u, 3)
            if amount is None or not loans:
                return None
            r.append(amount / loans)
        return st.mean(r)

    def spread_move(self, s, t, n):
        """Spread now / its average over the last 3 quarters. Spreads run one month ahead of NRB."""
        def avg(u, k):
            v = [self.spreads[(s, p)] for p in months(u)[:k] if (s, p) in self.spreads]
            return st.mean(v) if v else (self.kfi.get((s, months(u)[2])) if k == 3 else None)
        now, old = avg(t, min(3, n + 1)), [avg(u, 3) for u in range(t - 3, t)]
        return None if now is None or None in old or not st.mean(old) else now / st.mean(old)

    # ---- forecasts
    def nii(self, s, t, n, move=1.0, line="nii"):
        """Net interest income, or its two halves (line "ii" / "ie") by the same rule."""
        margin, loans = self._margin(s, t, line), self.loans(s, t, n)
        if margin is None or loans is None or move is None:
            return None
        base = margin * loans * move
        if n == 0:
            return base
        seen = self._months_sum(s, t, n, line)
        if seen is None or n >= 3:
            return seen
        return 0.5 * (3 * seen) + 0.5 * base if n == 1 else seen + base / 3

    def usual(self, s, t, line):
        """Half the last 4 quarters' average, half the same quarter last year."""
        avg, last_year = self.mean(s, t, line, 4), self.actual(s, t - 4, line)
        return None if avg is None or last_year is None else 0.5 * avg + 0.5 * last_year

    def forecast(self, s, t, n):
        nii, other = self.nii(s, t, n), self.usual(s, t, "other")
        prov = self.mean(s, t, "provision", 8, need=4)
        if None in (nii, other, prov):
            return None
        return {"nii": nii, "other": other, "ppop": nii + other, "provision": prov,
                "profit": AFTER_TAX * (nii + other - prov)}

    def full(self, s, t, n):
        """``forecast`` spread over the statement's lines; None for a line that cannot be made."""
        f = self.forecast(s, t, n)
        if not f:
            return None
        exact = self.nrb_profit(s, t) if n == 3 else None
        if exact is not None:                  # NRB's own profit: the provision is what fits it
            f.update(profit=exact, provision=f["ppop"] - exact / AFTER_TAX)
        out = {k: self.usual(s, t, k) for k in ("fee_in", "fee_out", "trading", "other_in", "staff", "office",
                                                "depreciation", "nonop_in", "nonop_out")}
        out.update({k: self.nii(s, t, n, line=k) for k in ("ii", "ie")})
        out.update({k: f[k] for k in ("nii", "ppop", "provision", "profit")})
        out["op"] = f["ppop"] - f["provision"]
        add = lambda *v: None if None in v else sum(v)
        neg = lambda v: None if v is None else -v
        out["income"] = add(f["nii"], out["fee_in"], neg(out["fee_out"]), out["trading"], out["other_in"])
        out["pbt"] = add(out["op"], out["nonop_in"], neg(out["nonop_out"]))
        out["tax"] = add(out["pbt"], -f["profit"])
        return out


def score(pairs):
    """pairs = [(forecast, actual)]. ``miss`` = all misses / all actuals, so a small bank's
    near-zero quarter cannot blow it up; ``typical`` = the middle miss."""
    pairs = [(f, a) for f, a in pairs if f is not None and a is not None]
    size = sum(abs(a) for _, a in pairs)
    if not size:
        return None
    each = [abs(f - a) / abs(a) * 100 for f, a in pairs if a]
    return {"n": len(pairs), "miss": sum(abs(f - a) for f, a in pairs) / size * 100,
            "typical": st.median(each),
            "in10": sum(x <= 10 for x in each) / len(each) * 100,
            "in25": sum(x <= 25 for x in each) / len(each) * 100}


def _gains(line):
    """Does the forecast cut the better plain guess's miss by at least a tenth?"""
    best = min((line[k]["miss"] for k in ("last", "avg4") if line[k]), default=None)
    return bool(line["own"] and best is not None and line["own"]["miss"] <= GAIN * best)


def _quantile(values, p):
    v = sorted(values)
    i = p * (len(v) - 1)
    k = int(i)
    return v[k] + (v[min(k + 1, len(v) - 1)] - v[k]) * (i - k)


def profit_misses(fc, n, before):
    """[(bank, t, (published - forecast) / forecast profit before provisions)] for quarters < before.

    Measured against profit before provisions because net profit itself can be near zero."""
    out = []
    for t in range(quarter_no(*FIRST), before):
        for s in BANKS:
            f, a = fc.forecast(s, t, n), fc.actual(s, t, "profit")
            if f and a is not None and f["ppop"] > 0:
                out.append((s, t, (a - f["profit"]) / f["ppop"]))
    return out


def profit_ranges(misses):
    """{bank: (low, high)} to add to the forecast, as a share of profit before provisions."""
    if not misses:
        return {}
    pool = st.mean(abs(e) for _, _, e in misses)
    own = defaultdict(list)
    for s, _, e in misses:
        own[s].append(abs(e))
    size = {s: (sum(own[s]) + POOL_WEIGHT * pool) / (len(own[s]) + POOL_WEIGHT) for s in BANKS}
    if not pool:
        return {s: (0.0, 0.0) for s in BANKS}
    scaled = [e / size[s] for s, _, e in misses]
    low, high = (_quantile(scaled, p) for p in RANGE)
    return {s: (low * size[s], high * size[s]) for s in BANKS}


def range_check(fc, n, before):
    """[held, cases]: ranges made from earlier quarters only, against what was then published."""
    held = cases = 0
    misses = profit_misses(fc, n, before)
    for t in range(quarter_no(FIRST[0] + 1, FIRST[1]), before):
        ranges = profit_ranges([m for m in misses if m[1] < t])
        for s, u, e in misses:
            if u == t and s in ranges:
                cases += 1
                held += ranges[s][0] - 1e-9 <= e <= ranges[s][1] + 1e-9
    return [held, cases]


def _nrb_lines(m):
    """One NRB month (or a sum of them) laid out as the published statement; no depreciation line."""
    v = {k: sum(m.get(x, 0) for x in plus) - sum(m.get(x, 0) for x in minus) for k, (plus, minus) in _FROM_NRB.items()}
    v["nii"] = v["ii"] - v["ie"]
    v["income"] = v["nii"] + v["fee_in"] - v["fee_out"] + v["trading"] + v["other_in"]
    v["ppop"] = v["income"] - v["staff"] - v["office"]
    v["op"] = v["ppop"] - v["provision"]
    v["pbt"] = v["op"] + v["nonop_in"] - v["nonop_out"]
    v["profit"] = v["pbt"] - v["tax"]
    return v


def latest_month(fc, sym):
    """{period, lines, rough} of the bank's newest NRB month, that month alone.

    ``rough`` lists the lines this bank files differently with NRB: in its last published
    quarter-end, NRB's figure was more than SAME away from the published one."""
    mine = [p for s, p in fc.nrb if s == sym]
    if not mine:
        return None
    period = max(mine)
    m, prev = fc.nrb[(sym, period)], fc.nrb.get((sym, _before(period)))
    if period.endswith("-04"):
        prev = {}
    if prev is None or "ii" not in m:
        return None
    lines = _nrb_lines({k: v - prev.get(k, 0) for k, v in m.items()})
    rough = []
    checks = [t for s, t in fc.pub if s == sym and (sym, months(t)[2]) in fc.nrb and "profit" in fc.pub[(s, t)]]
    if checks:
        t = max(checks)
        pub, nrb = dict(fc.pub[(sym, t)]), _nrb_lines(fc.nrb[(sym, months(t)[2])])
        if "pbt" in pub:
            pub["tax"] = pub["pbt"] - pub["profit"]
        if "op" in pub and "provision" in pub:
            pub["ppop"] = pub["op"] + pub["provision"]
        if "office" in pub:
            pub["office"] += pub.get("depreciation", 0)
        rough = [k for k in nrb if k in pub and abs(nrb[k] - pub[k]) > max(5, SAME * abs(pub[k]))]
    return {"period": period, "lines": lines, "rough": rough}


def industry_growth(period):
    """Loans of every commercial bank, development bank and finance company in NRB's file against
    a year earlier (the same institutions at both ends), as a fraction."""
    item = next(k for k, v in _NRB.items() if v == "loans")
    ends = {period: {}, f"{int(period[:4]) - 1}{period[4:]}": {}}
    known = set(NrbInstitution.objects.values_list("nrb_code", flat=True))
    for code, p, v in (NrbBfiMonthly.objects.filter(sheet="BS", item=item, period__in=ends)
                       .values_list("nrb_code", "period", "value")):
        if v and code in known:
            ends[p][code] = float(v)
    now, before = ends.values()
    both = set(now) & set(before)
    return sum(now[c] for c in both) / sum(before[c] for c in both) - 1 if both else None


def target(fc):
    """(t, NRB months in) of the first quarter that fewer than half the banks have published."""
    count = defaultdict(int)
    for (s, t), f in fc.pub.items():
        count[t] += "profit" in f
    done = [t for t, c in count.items() if c >= max(count.values()) / 2]
    if not done:
        return None
    t = max(done) + 1
    n = 0
    for p in months(t):                       # NRB months of the quarter already loaded
        if not any((s, p) in fc.nrb for s in BANKS):
            break
        n += 1
    return t, n


def next_quarter(fc):
    """Every bank's forecast for that quarter."""
    aim = target(fc)
    if not aim:
        return None
    t, n = aim
    model = min(n, 2)
    newest = max(p for _, p in fc.nrb)
    ranges = profit_ranges(profit_misses(fc, model, t))
    rows = []
    for s in BANKS:
        row = {"s": s, "last_nii": fc.actual(s, t - 4, "nii"), "last_profit": fc.actual(s, t - 4, "profit"),
               "last_ppop": fc.actual(s, t - 4, "ppop"), "published": fc.actual(s, t, "profit") is not None,
               "loan_growth": fc.loan_growth(s, newest)}
        f = fc.forecast(s, t, n)
        if row["published"]:
            row.update({k: fc.actual(s, t, k) for k in ("nii", "ppop")})
            row["low"] = row["high"] = fc.actual(s, t, "profit")
        elif f:
            row.update(nii=f["nii"], ppop=f["ppop"])
            exact = fc.nrb_profit(s, t) if n == 3 else None
            if exact is not None:
                row["low"] = row["high"] = exact
            elif s in ranges:
                row["low"], row["high"] = (f["profit"] + f["ppop"] * x for x in ranges[s])
        else:
            continue
        to_date = 0.0 if split(t)[1] == 1 else fc.pub.get((s, t - 1), {}).get("profit")
        if to_date is not None and row.get("low") is not None:
            row["ytd_low"], row["ytd_high"] = to_date + row["low"], to_date + row["high"]
        rows.append(row)
    if not rows:
        return None
    return {"label": label(t), "last_label": label(t - 4), "quarter": split(t)[1], "months_in": n,
            "months": months(t), "loan_month": newest, "rows": rows, "held": range_check(fc, model, t)}


def statement(sym, data=None):
    """One bank's profit and loss for the next quarter, line by line, beside what was published."""
    fc = Forecaster(*(load() if data is None else data))
    aim = target(fc)
    if sym not in BANKS or not aim:
        return {"ok": False, "error": f"No quarter forecast for {sym}."}
    t, n = aim
    q = split(t)[1]
    published = fc.actual(sym, t, "profit") is not None
    made = {k: fc.actual(sym, t, k) for k, *_ in STATEMENT} if published else fc.full(sym, t, n)
    if not made:
        return {"ok": False, "error": f"Not enough published quarters to forecast {sym}."}
    model = min(n, 2)
    past = [(f, s, u) for u in range(quarter_no(*FIRST), t) for s in BANKS if (f := fc.full(s, u, model))]

    def to_date(u, key):
        """Fiscal year to date, from the quarters alone."""
        v = [fc.actual(sym, x, key) for x in range(u - split(u)[1] + 1, u + 1)]
        return None if None in v else sum(v)

    month = latest_month(fc, sym)
    rows = []
    for key, _, name, kind in STATEMENT:
        after = kind == "after" and not published
        value = None if after else made.get(key)
        before = 0.0 if q == 1 else to_date(t - 1, key)
        miss = None if after or published else score([(f.get(key), fc.actual(s, u, key)) for f, s, u in past])
        rows.append({"key": key, "name": name, "kind": kind, "value": value,
                     "last_year": fc.actual(sym, t - 4, key), "previous": fc.actual(sym, t - 1, key),
                     "ytd": None if value is None or before is None else before + value,
                     "ytd_last_year": to_date(t - 4, key),
                     "typical": miss["typical"] if miss else None,
                     "month": month["lines"].get(key) if month else None,
                     "month_rough": bool(month) and key in month["rough"]})
    out = {"ok": True, "symbol": sym, "label": label(t), "last_label": label(t - 4), "previous_label": label(t - 1),
           "quarter": q, "months_in": n, "month": month["period"] if month else None, "published": published, "rows": rows}
    if not published and n < 3:
        r = profit_ranges(profit_misses(fc, model, t)).get(sym)
        if r:
            out["range"] = [made["profit"] + made["ppop"] * x for x in r]
    return out


def accuracy_test(data=None):
    fc = Forecaster(*(load() if data is None else data))
    start, early_end = quarter_no(*FIRST), quarter_no(*EARLY_END)
    quarters = sorted({t for (_, t) in fc.pub if t >= start})
    banks = sorted({s for (s, _) in fc.pub})
    if not quarters:
        return {"ok": False, "error": "No published quarters to test against yet."}
    cases = [(s, t) for t in quarters for s in banks if fc.actual(s, t, "profit") is not None]
    sets = {"all": cases, "early": [c for c in cases if c[1] <= early_end],
            "late": [c for c in cases if c[1] > early_end]}

    out = {}
    for n in STAGES:
        made = {c: f for c in cases if (f := fc.forecast(*c, n))}
        stage = {"rows": [{"s": s, "t": t, **{k: [round(f[k], 1), round(fc.actual(s, t, k), 1)] for k in LINES
                                             if fc.actual(s, t, k) is not None}}
                          for (s, t), f in made.items()]}
        for name, group in sets.items():
            used = [c for c in group if c in made]
            act = lambda c, k: fc.actual(*c, k)
            lines = {}
            for k in LINES:
                lines[k] = {"own": score([(made[c][k], act(c, k)) for c in used]), "last": score([(fc.actual(c[0], c[1] - 1, k), act(c, k)) for c in used]),
                            "avg4": score([(fc.mean(*c, k, 4), act(c, k)) for c in used])}
            # Does the published interest spread add anything? Same cases for all three.
            moves = {c: fc.spread_move(*c, n) for c in used}
            cov = [c for c in used if moves[c] is not None]
            only = {c: (fc._margin(*c) or 0) * (fc.loans(*c, n) or 0) * moves[c] for c in cov}
            stage[name] = {
                "lines": lines,
                "known_provision": score([(AFTER_TAX * (made[c]["ppop"] - act(c, "provision")), act(c, "profit"))
                                          for c in used if act(c, "provision") is not None]),
                "spread": {"without": score([(made[c]["nii"], act(c, "nii")) for c in cov]),
                           "with": score([(fc.nii(*c, n, moves[c]), act(c, "nii")) for c in cov]),
                           "only": score([(only[c], act(c, "nii")) for c in cov])},
                "banks": {s: {k: score([(made[c][k], act(c, k)) for c in used if c[0] == s]) for k in ("nii", "ppop", "profit")}
                          for s in banks if any(c[0] == s for c in used)},
            }
        early, late = stage["early"]["lines"], stage["late"]["lines"]
        stage["verdicts"] = {k: ("no", "early", "late", "yes")[_gains(early[k]) + 2 * _gains(late[k])] for k in LINES}
        out[str(n)] = stage

    # NRB's quarter-end month against the published report: is it the same number?
    same = total = 0
    for (s, t), f in fc.pub.items():
        m = fc.nrb.get((s, months(t)[2]))
        if m and "np" in m and "profit" in f:
            total += 1
            same += abs(m["np"] - m.get("nl", 0) - f["profit"]) <= max(5, 0.01 * abs(f["profit"]))
    span = lambda ts: [label(min(ts)), label(max(ts))] if ts else None
    ahead = next_quarter(fc)
    if ahead and data is None:
        ahead["bfi_growth"] = industry_growth(ahead["loan_month"])
    return {"ok": True, "next": ahead, "stages": out, "banks": len(banks), "labels": {t: label(t) for t in quarters},
            "early": span([t for t in quarters if t <= early_end]), "late": span([t for t in quarters if t > early_end]),
            "nrb_match": [same, total]}
