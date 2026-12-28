"""Expected dividend of the commercial banks, from distributable profit.

A bank can only pay out of what is left after the statutory and regulatory
transfers, and only while retained earnings are positive. Dividends are declared on
ordinary shares, so in % of ordinary capital (= % of par):

    capacity = max(0, (min(distributable profit, retained earnings) - preference dividend)
                      / ordinary capital)

Paid-up capital also holds preference shares at six banks (``ordinary_capital``). The
statements do not give their fixed dividend, but a bank that takes it off its reported EPS
shows it (``preference_dividend``): only ADBL does, Rs 32.6 crore a year. Distributable
profit is before it.

* Full year (Q4 filed):  0.75 x capacity + 0.25 x last year's dividend.
* Early year (Q1-Q3):    half annualised capacity + half last year's dividend.
* Capacity under 1% in the full-year figures: nil.

The weights were picked on the same years ``backtest`` scores (FY 2078/79 to
2082/83), so its error is a little flattering. The page prints that error next to
"last year's dividend again", the naive guess it has to beat.

Years are BS start years here: 2082 is FY 2082/83, the statements' "2025/26".
"""
from __future__ import annotations

import statistics as st
from collections import defaultdict

from django.core.cache import cache

from core_analysis.models import FinancialStatement, NrbInstitution, NrbKfi, ProposedDividend

BANKS = ("ADBL CZBIL EBL GBIME HBL KBL LSL MBL NABIL NBL NICA NIMB NMB PCBL PRVU "
         "SANIMA SBI SBL SCB").split()
CODES = {
    "cb_is_450_profit_loss_for_the_period": "profit",
    "cb_is_462_profit_required_to_be_appropriated_to_statutory_reserve": "statutory",
    "cb_is_463_profit_required_to_be_transferred_to_regulatory_reserve": "regulatory",
    "cb_is_470_distributable_profit": "distributable",
    "cb_bs_320_2_retained_earnings": "retained",
    "cb_bs_310_paid_up_capital": "paid_up",
    "cb_ks_509_eps_annualized": "eps",                 # rupees
    "cb_ks_541_outstanding_shares": "shares",          # thousand; ordinary only, when filed properly
}
# Merged banks: figures before this year belong to a different company.
MERGED_FROM = {"NIMB": 2079, "LSL": 2079}
FIRST_TEST_YEAR = 2078
MIN_CAR = 11.0              # NRB minimum, conservation buffer included
NIL_BELOW = 1.0             # % of ordinary capital


def ordinary_capital(filings):
    """{(bank, paid-up): ordinary capital} from (bank, paid-up, ordinary shares at Rs 100).

    Some reports leave the share count out or count preference shares too, while another
    report with the same paid-up capital has it right: the smallest count wins."""
    out = {}
    for sym, paid_up, ordinary in filings:
        if paid_up and ordinary and 0.5 * paid_up <= ordinary <= paid_up * 1.005:
            key = (sym, round(paid_up))
            out[key] = min(out.get(key, paid_up), ordinary)
    return out


def preference_dividend(newest, before):
    """A year's preference dividend, from the EPS the bank itself reports.

    Each report is (profit for a year, reported EPS, ordinary shares), all in the same scale.
    The dividend is the profit missing from the EPS. It only counts when both reports agree on
    it: some banks now and then divide by preference shares too, which leaves a gap as well."""
    if not all(eps and shares for _, eps, shares in (newest, before)):
        return 0.0
    a, b = (profit - eps * shares for profit, eps, shares in (newest, before))
    return (a + b) / 2 if min(a, b) > 0.05 * newest[2] and abs(a - b) <= 0.05 * max(a, b) else 0.0


def load_figures():
    """{(symbol, year, quarter): {name: Rs '000}} from the filed statements."""
    figs = cache.get("expdiv:figures:v3")
    if figs is None:
        figs = defaultdict(dict)
        for sym, fy, q, code, amount in (FinancialStatement.objects
                                         .filter(item_code__in=CODES, ticker__in=BANKS, quarter__gte=1)
                                         .values_list("ticker", "fiscal_year_ad", "quarter", "item_code", "amount")):
            if amount is not None:
                figs[(sym, int(fy[:4]) + 57, q)][CODES[code]] = float(amount)
        figs = dict(figs)
        cache.set("expdiv:figures:v3", figs, 1800)
    return figs


def load_dividends():
    """{(symbol, year): (bonus %, cash %)}"""
    return {(s, int(fy[:4])): (float(b or 0), float(c or 0))
            for s, fy, b, c in ProposedDividend.objects.filter(symbol__in=BANKS)
            .values_list("symbol", "fiscal_year", "bonus_percent", "cash_percent")}


def load_car():
    """{symbol: (CAR %, period)} newest NRB figure."""
    codes = dict(NrbInstitution.objects.filter(symbol__in=BANKS).values_list("nrb_code", "symbol"))
    out = {}
    for code, period, value in (NrbKfi.objects.filter(nrb_code__in=codes, metric="car", value__isnull=False)
                                .order_by("period").values_list("nrb_code", "period", "value")):
        out[codes[code]] = (float(value), period)
    return out


def copied_lines(figs):
    """Filings whose reserve transfers equal another bank's in the same quarter.

    Two banks never transfer the same two amounts to the rupee: the data feed put one
    bank's lines on the others (eight banks in 2081/82 Q4), which also spoils
    their distributable profit. Those filings use retained earnings alone.
    """
    seen = defaultdict(list)
    for key, f in figs.items():
        if f.get("statutory") and f.get("regulatory"):
            seen[(key[1], key[2], f["statutory"], f["regulatory"])].append(key)
    return {k for keys in seen.values() if len(keys) > 1 for k in keys}


class Model:
    def __init__(self, figs, dividends):
        self.figs, self.dividends = figs, dividends
        self.copied = copied_lines(figs)
        self.ordinary = ordinary_capital((k[0], f.get("paid_up"), f["shares"] * 100)
                                         for k, f in figs.items() if f.get("shares"))

    def capital(self, sym, f):
        """Ordinary capital, or all paid-up capital when no share count was ever filed for it."""
        paid_up = f.get("paid_up")
        return self.ordinary.get((sym, round(paid_up)), paid_up) if paid_up else None

    def preference(self, sym, year, q=4):
        """Preference dividend of a year, Rs '000, as seen in this report and the last full year's."""
        reports = []
        for y, k in ((year, q), (year - 1, 4)):
            f = self.figs.get((sym, y, k)) or {}
            if not f.get("paid_up") or f.get("profit") is None:
                return 0.0
            reports.append((f["profit"] * 4 / k, f.get("eps"), self.capital(sym, f) / 100))
        return preference_dividend(*reports)

    def paid(self, sym, year):
        return sum(self.dividends.get((sym, year), (0.0, 0.0)))

    def capacity(self, sym, year, q=4):
        """% of ordinary capital that could be paid; Q1-Q3 profit is annualised."""
        f = self.figs.get((sym, year, q)) or {}
        if not f.get("paid_up") or f.get("retained") is None:
            return None
        dist = None if (sym, year, q) in self.copied else f.get("distributable")
        base = f["retained"] if dist is None else min(dist * 4 / q, f["retained"])
        return max(0.0, (base - self.preference(sym, year, q)) / self.capital(sym, f) * 100)

    def estimate(self, sym, year, q=4, last=None):
        cap = self.capacity(sym, year, q)
        if cap is None:
            return None
        last = self.paid(sym, year - 1) if last is None else last
        if q < 4:
            return 0.5 * cap + 0.5 * last
        return 0.0 if cap < NIL_BELOW else 0.75 * cap + 0.25 * last

    def backtest(self, q, last_year):
        """Misses of the estimate and of 'last year again' over the finished years."""
        miss, naive, right, nil_right, nil = [], [], 0, 0, 0
        for year in range(FIRST_TEST_YEAR, last_year + 1):
            for sym in BANKS:
                if year - 1 < MERGED_FROM.get(sym, 0):
                    continue
                if year == last_year and (sym, year) not in self.dividends:
                    continue            # may still declare; earlier silence means nil
                est = self.estimate(sym, year, q)
                if est is None:
                    continue
                act = self.paid(sym, year)
                miss.append(abs(est - act))
                naive.append(abs(self.paid(sym, year - 1) - act))
                right += (est > NIL_BELOW) == (act > 0)
                if est <= NIL_BELOW:
                    nil += 1
                    nil_right += act == 0
        if not miss:
            return None
        return {"n": len(miss), "mean": st.mean(miss), "median": st.median(miss),
                "p80": sorted(miss)[min(len(miss) - 1, int(0.8 * len(miss)))],
                "naive_mean": st.mean(naive), "naive_median": st.median(naive),
                "right": right / len(miss) * 100, "nil": nil, "nil_right": nil_right,
                "first": fy_label(FIRST_TEST_YEAR), "last": fy_label(last_year)}


def fy_label(year):
    return f"{year}/{(year + 1) % 100:02d}"


def _band(est, bt):
    return (max(0.0, est - bt["p80"]), est + bt["p80"]) if est is not None and bt else None


def report(figs=None, dividends=None, car=None, closes=None):
    """Everything the page shows, or None when no full-year filing is stored."""
    figs = load_figures() if figs is None else figs
    dividends = load_dividends() if dividends is None else dividends
    car = load_car() if car is None else car
    closes = closes or {}
    full = [y for (_, y, q) in figs if q == 4]
    if not full:
        return None
    year = max(full)
    later = [q for (_, y, q) in figs if y == year + 1 and q < 4]
    next_q = max(later) if later else None
    m = Model(figs, dividends)
    # Only years most banks have declared can be scored.
    scored = max((y for y in range(FIRST_TEST_YEAR, year + 1)
                  if sum((s, y) in dividends for s in BANKS) >= len(BANKS) / 2), default=year - 1)
    bt = m.backtest(4, scored)
    bt_next = m.backtest(next_q, scored) if next_q else None

    rows = []
    for sym in BANKS:
        f = figs.get((sym, year, 4)) or {}
        est = m.estimate(sym, year)
        dec = dividends.get((sym, year))
        paid_years = [y for (s, y), v in dividends.items() if s == sym and sum(v) > 0]
        last_paid = max(paid_years) if paid_years else None
        this_year = sum(dec) if dec else est
        nxt = (m.estimate(sym, year + 1, next_q, last=this_year)
               if next_q and this_year is not None else None)
        price = closes.get(sym)
        ratio, ratio_period = car.get(sym, (None, None))
        notes = []
        if (sym, year, 4) in m.copied:
            notes.append("Reserve lines copied from another bank in the data feed; retained earnings used alone.")
        if not dec and est and (last_paid is None or last_paid < year - 2):
            notes.append("Has paid nothing since " + (fy_label(last_paid) if last_paid else "the records begin")
                         + ", so the estimate is probably too high.")
        if ratio is not None and ratio < MIN_CAR:
            notes.append(f"Capital ratio {ratio:.2f}% is under NRB's {MIN_CAR:g}% minimum, which blocks a dividend.")
        cr = {k: (f[k] / 1e4 if f.get(k) is not None else None)
              for k in ("profit", "statutory", "regulatory", "distributable", "retained", "paid_up")}
        ordinary = m.capital(sym, f)
        if ordinary and f["paid_up"] - ordinary > 0.005 * f["paid_up"]:
            cr["preference"] = (f["paid_up"] - ordinary) / 1e4
        cr["preference_dividend"] = m.preference(sym, year) / 1e4
        cr["ordinary"] = ordinary / 1e4 if ordinary else None
        rows.append({
            "symbol": sym, **cr, "capacity": m.capacity(sym, year), "estimate": est,
            "band": _band(est, bt), "nil": est == 0,
            "declared": sum(dec) if dec else None,
            "bonus": dec[0] if dec else None, "cash": dec[1] if dec else None,
            "gap": sum(dec) - est if dec and est is not None else None,
            "last": m.paid(sym, year - 1),
            "next": nxt, "next_band": _band(nxt, bt_next),
            "price": price, "next_yield": nxt / price * 100 if nxt is not None and price else None,
            "car": ratio, "car_period": ratio_period, "notes": notes,
        })
    rows.sort(key=lambda r: (r["next"] is None, -(r["next"] or 0), r["symbol"]))
    return {"rows": rows, "fy": fy_label(year), "prev_fy": fy_label(year - 1), "next_fy": fy_label(year + 1),
            "next_q": next_q, "bt": bt, "bt_next": bt_next,
            "undeclared": sum(r["declared"] is None for r in rows)}
