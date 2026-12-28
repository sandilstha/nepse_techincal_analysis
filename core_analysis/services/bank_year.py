"""Projected full-year profit and loss of the listed commercial banks.

Laid out like the user's reference (OMEGA Research "Projected P&L"): what is booked so
far, plus the rest of the year line by line.

* Booked: the latest quarterly report. Interest, fees, staff and other costs are carried
  on to NRB's newest month at the pace of the bank's own NRB lines.
* Interest: average of (a) the booked run-rate moved by loan / deposit growth and by the
  spread / base rate, and (b) average loans x lending yield less average deposits x cost
  of deposits, both moved by the newest rates.
* Fees and costs: the share of the year usually booked by now, and last year's remaining
  months at this year's pace.
* Provisions: last year's remaining charge grown with loans, and the usual credit cost of
  the remaining months, cut by a third because past patterns overstate the next year.
* Tax: the rate booked so far when it is a usual one (``TAX_BAND``), else last year's, else 30%.
* EPS: after the preference dividend, on the shares listed now when a bonus or rights issue
  has been listed since the report.
* Best estimate of net profit: the lines blended with last year's profit (``LINE_WEIGHT``).

``track_record`` runs the same thing on past years with only what was out at the time.
Amounts are Rs million; a year is its BS start year.
"""
from __future__ import annotations

import statistics as st

from core_analysis.models import BankSpread, ListedShares, NrbInstitution, NrbKfi
from core_analysis.services import bank_forecast as bf
from core_analysis.services.expected_dividend import BANKS, ordinary_capital, preference_dividend

PACE = (0.75, 1.35)                   # this year's booked / last year's same months, held to this
RATE_BAND = (0.85, 1.15)
VOLUME_BAND = (0.95, 1.20)
CHARGE_BAND = (0.90, 1.30)
TAX_BAND = (0.20, 0.40)               # a booked rate outside this says little about the year
HALF = 0.5                            # share of a rate or volume change that reaches income
CHARGE_CUT = 0.67
DEFAULT_TAX = 0.30
LINE_WEIGHT = {1: 0.5, 2: 0.5, 3: 0.75}
TEST_YEARS = 3
MONTHLY = ("ii", "ie", "fee_in", "fee_out", "staff", "office")
PACED = ("trading", "other_in", "depreciation")


def clip(v, band):
    return min(max(v, band[0]), band[1])


def step(period, n):
    y, m = int(period[:4]), int(period[5:])
    i = y * 12 + m - 1 + n
    return f"{i // 12}-{i % 12 + 1:02d}"


def month_of(year, k):
    """BS period of the k-th month of a fiscal year (1 = Shrawan)."""
    return step(f"{year}-04", k - 1)


def load_rates():
    """{(symbol, period): (spread, base rate)}: monthly, NRB's quarter-end figure where there is none."""
    out = {}
    codes = dict(NrbInstitution.objects.filter(symbol__in=BANKS).values_list("nrb_code", "symbol"))
    for code, p, metric, v in (NrbKfi.objects.filter(nrb_code__in=codes, metric__in=("spread", "base_rate"),
                                                     value__isnull=False)
                               .values_list("nrb_code", "period", "metric", "value")):
        out.setdefault((codes[code], p), {})[metric] = float(v)
    for s, p, a, b in BankSpread.objects.filter(symbol__in=BANKS).values_list("symbol", "period", "spread", "base_rate"):
        row = out.setdefault((s, p), {})
        if a is not None:
            row["spread"] = float(a)
        if b is not None:
            row["base_rate"] = float(b)
    return out


class Year:
    def __init__(self, fc, rates):
        self.fc, self.rates = fc, rates

    def report(self, s, y, q):
        """Fiscal-year-to-date figures of a quarterly report, with the derived lines."""
        f = self.fc.pub.get((s, bf.quarter_no(y, q)))
        if not f or f.get("profit") is None or f.get("pbt") is None:
            return None
        return {**f, "tax": f["pbt"] - f["profit"]}

    def _pace_of_nrb(self, s, y, q, n, key):
        """NRB's line to month n / to the quarter-end; None when it cannot carry the report on."""
        if n == 3 * q:
            return 1.0
        a, b = self.fc.nrb.get((s, month_of(y, 3 * q))), self.fc.nrb.get((s, month_of(y, n)))
        if not a or not b:
            return None
        a, b = bf._nrb_lines(a)[key], bf._nrb_lines(b)[key]
        if a <= 0:
            return None
        r = b / a
        return r if 1 <= r <= 1 + 2.5 * (n - 3 * q) / (3 * q) else None

    def _rate(self, s, kind, y, n):
        """(latest, average of the booked months, latest period). Rates run a month ahead of NRB."""
        booked = [self.rates.get((s, month_of(y, k)), {}).get(kind) for k in range(1, n + 1)]
        booked = [v for v in booked if v]
        for k in range(n + 1, 0, -1):
            v = self.rates.get((s, month_of(y, k)), {}).get(kind)
            if v:
                return (v, st.mean(booked) if booked else v, month_of(y, k))
        return (None, None, None)

    def _volume(self, s, kind, y, n):
        """Balance now, monthly growth (12 months, or as many as there are), averages and factor."""
        get = lambda p: self.fc.nrb.get((s, p), {}).get(kind)
        at = next((p for p in (month_of(y, k) for k in range(n, 0, -1)) if get(p)), None)   # a report can beat NRB
        now = get(at) if at else None
        booked = [v for v in (get(month_of(y, k)) for k in range(1, n + 1)) if v]
        if not now or not booked:
            return None
        g, yoy = 0.0, None
        for back in range(12, 0, -1):
            old = get(step(at, -back))
            if old:
                g = (now / old) ** (1 / back) - 1
                yoy = now / old if back == 12 else None
                break
        rest = st.mean(now * (1 + g) ** k for k in range(1, 13 - n))
        avg = st.mean(booked)
        return {"now": now, "growth": g, "yoy": yoy, "booked": avg, "rest": rest,
                "factor": clip(rest / avg, VOLUME_BAND), "period": at}

    def project(self, s, y, q, n):
        """One bank's year from report q and n NRB months, or None when history is missing."""
        now, ly, lyq = self.report(s, y, q), self.report(s, y - 1, 4), self.report(s, y - 1, q)
        ly2, ly2q = self.report(s, y - 2, 4), self.report(s, y - 2, q)
        if not now or not ly or not lyq:
            return None
        rest = 12 - n
        booked, same, used, total, why = {}, {}, {}, {}, {}
        for k in MONTHLY + PACED + ("provision", "nonop_in", "nonop_out"):
            if None in (now.get(k), ly.get(k), lyq.get(k)):
                return None
            a = b = None
            if k in MONTHLY:
                a, b = self._pace_of_nrb(s, y, q, n, k), self._pace_of_nrb(s, y - 1, q, n, k)
            ok = a is not None and b is not None
            booked[k], same[k] = now[k] * (a if ok else 1), lyq[k] * (b if ok else 1)
            used[k] = n if ok else 3 * q
        if used["ii"] != used["ie"]:           # the two halves of one line must cover the same months
            for k in ("ii", "ie"):
                booked[k], same[k], used[k] = now[k], lyq[k], 3 * q

        def pace(k, band=PACE):
            return clip(booked[k] / same[k], band) if same[k] > 0 and booked[k] > 0 else None

        # ---- interest
        ni, m = booked["ii"] - booked["ie"], used["ii"]
        left = 12 - m
        loans, dep = self._volume(s, "loans", y, n), self._volume(s, "deposits", y, n)
        if not loans or not dep:
            return None
        sp, sp_avg, sp_at = self._rate(s, "spread", y, n)
        br, br_avg, br_at = self._rate(s, "base_rate", y, n)
        sf = clip(sp / sp_avg, RATE_BAND) if sp else 1.0
        rf = clip(br / br_avg, RATE_BAND) if br else 1.0
        half = lambda f: 1 + HALF * (f - 1)
        nii_a = ni + ni / m * left * half(loans["factor"]) * half(sf)
        ie_a = booked["ie"] + booked["ie"] / m * left * half(dep["factor"]) * half(rf)
        # yield and cost over the newest 3 NRB months
        first, last = self.fc.nrb.get((s, month_of(y, n - 3))) if n > 3 else {"ii": 0, "ie": 0}, self.fc.nrb.get((s, month_of(y, n)))
        window = [self.fc.nrb.get((s, month_of(y, k)), {}) for k in range(n - 2, n + 1)]
        drivers = {"loans": loans, "deposits": dep, "spread": sp, "spread_avg": sp_avg, "spread_at": sp_at,
                   "base": br, "base_avg": br_avg, "base_at": br_at}
        if first is None or last is None or not all(w.get("loans") and w.get("deposits") for w in window):
            nii_b, ie_b = nii_a, ie_a
        else:
            y_now = (last["ii"] - first["ii"]) * 4 / st.mean(w["loans"] for w in window)
            c_now = (last["ie"] - first["ie"]) * 4 / st.mean(w["deposits"] for w in window)
            d_base, d_spread = ((br - br_avg) / 100 if br else 0.0), ((sp - sp_avg) / 100 if sp else 0.0)
            y_next, c_next = y_now + d_base + d_spread, max(c_now + d_base, 0.0)
            ie_rest = dep["rest"] * c_next * left / 12
            nii_b, ie_b = ni + loans["rest"] * y_next * left / 12 - ie_rest, booked["ie"] + ie_rest
            drivers.update({"yield": y_now * 100, "cost": c_now * 100, "yield_next": y_next * 100, "cost_next": c_next * 100})
        total["nii"], total["ie"] = (nii_a + nii_b) / 2, (ie_a + ie_b) / 2
        total["ii"] = total["nii"] + total["ie"]
        cr = lambda v: f"{v / 10:,.1f}"
        why["ie"] = f"average of booked pace × deposit growth × base rate ({cr(ie_a)}) and deposits × deposit cost ({cr(ie_b)})"
        why["nii"] = f"average of booked pace × loan growth × spread ({cr(nii_a)}) and loans × yield − deposits × cost ({cr(nii_b)})"
        why["ii"] = "interest expense + net interest income"

        # ---- fees and costs
        for k in ("fee_in", "fee_out", "staff", "office") + PACED:
            ways, text = [], []
            if k not in PACED:
                shares = [a[k] / b[k] for a, b in ((lyq, ly), (ly2q, ly2)) if a and b and a.get(k) and b.get(k) and 0.02 < a[k] / b[k] < 0.98]
                if shares:
                    ways.append(now[k] / st.median(shares))
                    text.append(f"Q{q} ÷ {st.median(shares) * 100:.1f}% usually booked by then ({cr(ways[-1])})")
            if k != "staff" or not ways:
                p, over = pace(k), ly[k] - same[k]
                ways.append(booked[k] + over * (p if p is not None else 1.0))
                text.append(f"booked + last year's remaining {cr(over)} × pace {p if p is not None else 1:.2f}"
                            + (f" ({cr(ways[-1])})" if len(ways) > 1 else ""))
            total[k] = max(st.mean(ways), booked[k]) if booked[k] > 0 else st.mean(ways)
            why[k] = ("average of " if len(ways) > 1 else "") + " and ".join(text)
        for k in ("nonop_in", "nonop_out"):    # lumpy: never above last year's pace
            p = clip(booked[k] / same[k], (0, 1)) if same[k] > 0 else 1.0
            total[k] = booked[k] + max(ly[k] - same[k], 0) * p
            why[k] = f"booked + last year's remaining {cr(max(ly[k] - same[k], 0))} × {p:.2f} (lumpy, never above last year)"

        # ---- provisions
        grown = clip(loans["yoy"] or 1.0, CHARGE_BAND)
        way_a = (ly["provision"] - lyq["provision"]) * grown
        costs = []
        for yy, a, b in ((y - 1, lyq, ly), (y - 2, ly2q, ly2)):
            base = self.fc.nrb.get((s, month_of(yy, 12)), {}).get("loans")
            if a and b and base:
                costs.append((b["provision"] - a["provision"]) / base)
        way_b = loans["now"] * st.mean(costs) if costs else way_a
        total["provision"] = booked["provision"] + (way_a + way_b) / 2 * CHARGE_CUT
        why["provision"] = (f"booked + {CHARGE_CUT:.0%} of the average of last year's remaining charge × loan growth ({cr(way_a)}) "
                            f"and loans × usual credit cost ({cr(way_b)})")

        # ---- totals
        def sums(v):
            v["nii"] = v["ii"] - v["ie"]
            v["income"] = v["nii"] + v["fee_in"] - v["fee_out"] + v["trading"] + v["other_in"]
            v["ppop"] = v["income"] - v["staff"] - v["office"] - v["depreciation"]
            v["op"] = v["ppop"] - v["provision"]
            v["pbt"] = v["op"] + v["nonop_in"] - v["nonop_out"]
            return v
        sums(total)
        tax, tax_from = tax_rate(now, ly)
        total["tax"], total["profit"] = total["pbt"] * tax, total["pbt"] * (1 - tax)
        why.update(income="net interest + net fees + trading + other income", ppop="income − staff − other costs − depreciation",
                   op="profit before provisions − provisions", pbt="operating profit + non-operating income − expense",
                   tax=f"{tax:.1%} of profit before tax, {tax_from}",
                   profit="profit before tax − tax")
        w = 1.0 if ly["profit"] <= 0 else LINE_WEIGHT.get(q, 1.0)
        return {"booked": booked, "same": same, "months": used, "report": now, "last_report": lyq, "last": ly,
                "total": total, "why": why, "drivers": drivers, "weight": w, "q": q, "n": n,
                "best": w * total["profit"] + (1 - w) * ly["profit"], "straight": now["profit"] * 4 / q}


def tax_rate(now, last):
    """(rate, where it comes from): this year's booked rate, last year's, or the usual 30%."""
    for f, name in ((now, "the rate booked so far"), (last, "last year's rate, as the rate booked so far is unusual")):
        if f["pbt"] > 0 and TAX_BAND[0] <= f["tax"] / f["pbt"] <= TAX_BAND[1]:
            return f["tax"] / f["pbt"], name
    return DEFAULT_TAX, "the usual rate for banks, as neither this year's nor last year's is usable"


def _miss(p, actual):
    return None if not actual else (p - actual) / abs(actual) * 100


def track_record(yr, year, q, n):
    """{bank: [past year, newest first]}: the same projection from the same point of earlier years."""
    out = {}
    for s in BANKS:
        rows = []
        for y in range(year - 1, year - 1 - TEST_YEARS, -1):
            p, end = yr.project(s, y, q, n), yr.report(s, y, 4)
            if p and end:
                a = end["profit"]
                rows.append({"year": y, "fy": f"{y}/{(y + 1) % 100:02d}", "actual": a, "best": p["best"],
                             "line": p["total"]["profit"], "last": p["last"]["profit"], "straight": p["straight"],
                             "miss": _miss(p["best"], a), "e": (a - p["best"]) / p["total"]["ppop"] if p["total"]["ppop"] > 0 else None})
        out[s] = rows
    return out


def _held(track):
    """[held, cases]: each past year's range, made from the other years, against its actual profit."""
    misses = [(s, r["year"], r["e"]) for s, rows in track.items() for r in rows if r["e"] is not None]
    held = 0
    for y in {m[1] for m in misses}:
        ranges = bf.profit_ranges([m for m in misses if m[1] != y])
        held += sum(ranges[s][0] <= e <= ranges[s][1] for s, u, e in misses if u == y and s in ranges)
    return [held, len(misses)]


def full_year(closes=None, data=None, rates=None, listed=None):
    """Every bank's projected year with its statement, drivers and past record."""
    fc = bf.Forecaster(*(bf.load() if data is None else data))
    yr = Year(fc, load_rates() if rates is None else rates)
    closes = closes or {}
    if listed is None:
        listed = dict(ListedShares.objects.filter(symbol__in=BANKS).values_list("symbol", "listed_shares"))
    aim = bf.target(fc)
    if not aim:
        return {"ok": False, "error": "No published quarters to project from yet."}
    year, q = bf.split(aim[0] - 1)
    if q == 4:
        return {"ok": False, "error": f"FY {year}/{(year + 1) % 100:02d} is complete. The next projection starts with the first Q1 reports."}
    months = [k for k in range(1, 12) if any((s, month_of(year, k)) in fc.nrb for s in BANKS)]
    n = max([3 * q] + months)
    track = track_record(yr, year, q, n)
    ranges = bf.profit_ranges([(s, r["year"], r["e"]) for s, rows in track.items() for r in rows if r["e"] is not None])

    ordinary = ordinary_capital((k[0], f.get("paid_up"), f["shares"] * 100) for k, f in fc.pub.items() if f.get("shares"))
    banks = []
    for s in BANKS:
        p = yr.project(s, year, q, n)
        if not p:
            continue
        total, ly = p["total"], p["last"]
        derive = lambda f: {**f, "ppop": f["op"] + f["provision"]}
        report, last_same, last = derive(p["report"]), derive(p["last_report"]), derive(ly)
        lines = []
        for key, _, name, kind in bf.STATEMENT:
            if kind == "after":
                continue
            if key == "nii":
                b, same, m = p["booked"]["ii"] - p["booked"]["ie"], p["same"]["ii"] - p["same"]["ie"], p["months"]["ii"]
            elif key in p["booked"]:
                b, same, m = p["booked"][key], p["same"][key], p["months"][key]
            else:
                b, same, m = report[key], last_same[key], 3 * q
            lines.append({"key": key, "name": name, "kind": kind, "months": m, "same": same, "booked": b,
                          "rest": total[key] - b, "total": total[key], "last": last[key], "why": p["why"][key]})
        count = lambda f: ordinary.get((s, round(f["paid_up"])), f["paid_up"]) / 100 if f.get("paid_up") else None
        shares, old = count(p["report"]), count(ly)
        pref = preference_dividend(*((f["profit"] * times, f.get("eps", 0) * 1000, n) for f, times, n in
                                     ((p["report"], 4 / q, shares), (ly, 1, old))))
        since = (listed.get(s) or 0) / 1e6
        issued = bool(shares and since > shares * 1.001)      # a bonus or rights issue listed after the report
        shares = since if issued else shares
        eps = lambda v: (v - pref) / shares if shares else None
        low, high = (p["best"] + total["ppop"] * x for x in ranges[s]) if s in ranges and total["ppop"] > 0 else (None, None)
        price = closes.get(s)
        e = eps(p["best"])
        banks.append({
            "s": s, "booked": p["report"]["profit"], "line": total["profit"], "weight": p["weight"], "best": p["best"],
            "low": low, "high": high, "last": ly["profit"], "straight": p["straight"], "eps": e,
            "eps_low": eps(low) if low is not None else None, "eps_high": eps(high) if high is not None else None,
            "eps_last": (ly["profit"] - pref) / old if old else None,
            "pref": pref, "shares": shares, "issued": issued,
            "price": price, "pe": price / e if price and e and e > 0 else None,
            "drivers": p["drivers"], "lines": lines,
            "track": [{k: v for k, v in r.items() if k != "e"} for r in track[s]],
        })
    if not banks:
        return {"ok": False, "error": "Not enough history to project the year."}
    test = {k: bf.score([(r[k], r["actual"]) for rows in track.values() for r in rows]) for k in ("best", "line", "last", "straight")}
    return {"ok": True, "fy": f"{year}/{(year + 1) % 100:02d}", "last_fy": f"{year - 1}/{year % 100:02d}", "q": q, "months": n,
            "month": month_of(year, n), "banks": banks, "test": test, "held": _held(track), "weight": LINE_WEIGHT.get(q)}
