"""Month-over-month change in mutual-fund equity holdings.

The desk already answers "who holds stock X this month" (mutual_fund_desk.
company_holdings). This module answers the *flow* question the user asked for:
how each fund's holding of each company CHANGES from one month to the next, and
which stocks funds are collectively accumulating or distributing.

Three views, all built on the same delta engine:

  * ``company_flows``       — per company, net share flow across ALL funds
                              (the market-wide accumulation/distribution signal).
  * ``fund_activity``       — per fund, every company it added / trimmed / entered
                              / exited, month by month.
  * ``fund_company_trail``  — one fund + one company, the full share-count trail
                              with month-on-month change.

METHODOLOGY (settled after confirming data coverage — 12 consecutive months,
kitta 100% populated, each fund-month a complete snapshot):

  * The tracked quantity is ``kitta`` (share count), NOT market value. Share
    count moves only when a fund actually buys or sells; market value also moves
    with price, which would masquerade as trading.

  * A delta is computed ONLY between two calendar-adjacent months (Nepali month
    index differs by exactly 1). The dataset has a 12-month gap before the 2081
    pair; comparing across it would read a year's drift as one month's trade.

  * A company absent from a fund's list counts as ZERO shares ONLY for a month
    the fund actually filed. If the fund filed nothing that month, the change is
    "no data", never a sale. This mirrors mutual_fund_desk.company_holdings.
"""
from collections import defaultdict
from decimal import Decimal

from core_analysis.models import (MutualFundHolding, MutualFundPortfolio,
                                   MutualFundProfile)
from core_analysis.services.mutual_fund_portfolio import (available_periods,
                                                          month_index)

ZERO = Decimal("0")
DEFAULT_MONTHS = 12
MAX_MONTHS = 24


def _f(value):
    """Decimal/None -> float/None for JSON."""
    return None if value is None else float(value)


def _adjacent(prev_period, period):
    """True when `period` is the calendar month immediately after `prev_period`."""
    (py, pm), (cy, cm) = month_index(prev_period), month_index(period)
    return (cy * 12 + cm) - (py * 12 + pm) == 1


def _window(limit):
    """The newest `limit` periods, returned OLDEST first, each paired with its
    calendar-adjacent predecessor (or None when there is a gap / it is first)."""
    newest_first = available_periods()[:limit]
    chain = list(reversed(newest_first))          # oldest -> newest
    out = []
    for i, period in enumerate(chain):
        prev = chain[i - 1] if i > 0 else None
        out.append((period, prev if (prev and _adjacent(prev, period)) else None))
    return out


def _load(periods):
    """(filed, held) for the window.

    filed[symbol]  = set of periods that fund actually reported.
    held[symbol][script][period] = kitta (Decimal).  Absent key = not in the
    fund's list that month (which means 0 only if the fund filed that month).
    """
    filed = defaultdict(set)
    for symbol, period in (MutualFundPortfolio.objects
                           .filter(period__in=periods)
                           .values_list("symbol", "period")):
        filed[symbol].add(period)

    held = defaultdict(lambda: defaultdict(dict))
    names = {}
    for symbol, script, period, kitta, company in (
            MutualFundHolding.objects
            .filter(portfolio__period__in=periods)
            .values_list("portfolio__symbol", "script", "portfolio__period",
                         "kitta", "company_name")):
        held[symbol][script][period] = kitta or ZERO
        if company and script not in names:
            names[script] = company
    return filed, held, names


def _qty(held_sym, filed_sym, script, period):
    """Shares a fund held of a script in a month: the reported number, 0 if the
    fund filed that month but did not list the script, or None if it did not file."""
    by_period = held_sym.get(script, {})
    if period in by_period:
        return by_period[period]
    return ZERO if period in filed_sym else None


def _classify(prev, cur):
    """(action, delta) for one month step. prev/cur are Decimal or None.

    None means the fund did not file that month -> 'nodata' (no delta). This is
    the guard that stops a missing report from looking like a full sale."""
    if prev is None or cur is None:
        return "nodata", None
    delta = cur - prev
    if prev == 0 and cur > 0:
        return "new", delta
    if prev > 0 and cur == 0:
        return "exit", delta
    if delta > 0:
        return "add", delta
    if delta < 0:
        return "trim", delta
    return "hold", delta


def _profiles():
    return {p.symbol: (p.fund_name or "")
            for p in MutualFundProfile.objects.all()}


# ─────────────────────────────────────────────────────────────────────────────
# View 1 — per company: net flow across ALL funds
# ─────────────────────────────────────────────────────────────────────────────
def company_flows(limit=DEFAULT_MONTHS):
    """Which stocks funds are collectively accumulating vs distributing.

    For every company, sum each fund's share delta across the whole window, and
    describe the LATEST month's move (how many funds added / trimmed / entered /
    exited). Ranked by net shares accumulated.
    """
    window = _window(limit)
    periods = [p for p, _ in window]
    if len(periods) < 2:
        return {"ok": False, "error": "Need at least two consecutive months.",
                "periods": periods}

    filed, held, names = _load(periods)
    latest_period, latest_prev = window[-1]

    agg = {}   # script -> counters
    for symbol, by_script in held.items():
        filed_sym = filed.get(symbol, set())
        for script in by_script:
            a = agg.setdefault(script, {
                "net_kitta": ZERO, "window_added": ZERO, "window_trimmed": ZERO,
                "funds_added": 0, "funds_trimmed": 0, "funds_new": 0,
                "funds_exited": 0, "latest_net": ZERO, "holders_latest": 0,
                "shares_latest": ZERO})
            # Full-window net flow (sum of every adjacent-month delta).
            for period, prev_period in window:
                if prev_period is None:
                    continue
                cur = _qty(held[symbol], filed_sym, script, period)
                prev = _qty(held[symbol], filed_sym, script, prev_period)
                action, delta = _classify(prev, cur)
                if delta is None:
                    continue
                a["net_kitta"] += delta
                if delta > 0:
                    a["window_added"] += delta
                elif delta < 0:
                    a["window_trimmed"] += delta
            # Latest-month snapshot + move.
            cur = _qty(held[symbol], filed_sym, script, latest_period)
            if cur is not None and cur > 0:
                a["holders_latest"] += 1
                a["shares_latest"] += cur
            if latest_prev is not None:
                prev = _qty(held[symbol], filed_sym, script, latest_prev)
                action, delta = _classify(prev, cur)
                if delta is not None:
                    a["latest_net"] += delta
                    if action == "add":
                        a["funds_added"] += 1
                    elif action == "trim":
                        a["funds_trimmed"] += 1
                    elif action == "new":
                        a["funds_new"] += 1
                        a["funds_added"] += 1
                    elif action == "exit":
                        a["funds_exited"] += 1
                        a["funds_trimmed"] += 1

    rows = []
    for script, a in agg.items():
        rows.append({
            "script": script,
            "company_name": names.get(script, ""),
            "net_kitta": _f(a["net_kitta"]),
            "window_added": _f(a["window_added"]),
            "window_trimmed": _f(a["window_trimmed"]),
            "latest_net": _f(a["latest_net"]),
            "funds_added": a["funds_added"],
            "funds_trimmed": a["funds_trimmed"],
            "funds_new": a["funds_new"],
            "funds_exited": a["funds_exited"],
            "holders_latest": a["holders_latest"],
            "shares_latest": _f(a["shares_latest"]),
        })
    rows.sort(key=lambda r: r["net_kitta"] or 0, reverse=True)

    return {"ok": True, "periods": periods,
            "latest_period": latest_period, "prev_period": latest_prev,
            "rows": rows, "company_count": len(rows)}


# ─────────────────────────────────────────────────────────────────────────────
# View 2 — per fund: everything it added / trimmed / entered / exited
# ─────────────────────────────────────────────────────────────────────────────
def fund_activity(symbol, limit=DEFAULT_MONTHS):
    """One fund's month-by-month activity across every company it touched."""
    symbol = (symbol or "").strip().upper()
    window = _window(limit)
    periods = [p for p, _ in window]
    if not symbol:
        return {"ok": False, "error": "No fund selected.", "periods": periods}
    if len(periods) < 2:
        return {"ok": False, "error": "Need at least two consecutive months.",
                "periods": periods}

    filed, held, names = _load(periods)
    if symbol not in held and symbol not in filed:
        return {"ok": False, "error": "No holdings on record for %s." % symbol,
                "periods": periods}

    filed_sym = filed.get(symbol, set())
    by_script = held.get(symbol, {})
    latest_period, latest_prev = window[-1]

    rows = []
    tally = {"added": 0, "trimmed": 0, "new": 0, "exited": 0, "held": 0}
    for script in by_script:
        cells = []
        for period, prev_period in window:
            cur = _qty(by_script, filed_sym, script, period)
            action, delta = ("nodata", None)
            if prev_period is not None:
                prev = _qty(by_script, filed_sym, script, prev_period)
                action, delta = _classify(prev, cur)
            cells.append({"period": period, "kitta": _f(cur),
                          "action": action, "delta": _f(delta)})
        latest = cells[-1]
        # Count the latest month's move for the summary. Action verbs map to the
        # past-tense tally keys ("exit" -> "exited"); "nodata" maps to nothing.
        key = {"add": "added", "trim": "trimmed", "new": "new",
               "exit": "exited", "hold": "held"}.get(latest["action"])
        if key:
            tally[key] += 1
        rows.append({
            "script": script, "company_name": names.get(script, ""),
            "cells": cells,
            "latest_kitta": latest["kitta"],
            "latest_action": latest["action"],
            "latest_delta": latest["delta"],
        })

    # Resolve each holding's sector from OUR register (one answer for "what
    # sector is NABIL"), so the sector filter matches the rest of the desk.
    # Fund-of-fund schemes that our register does not carry (e.g. PRVU MFS,
    # PSIS) would otherwise land in "Uncategorised"; the feed's security name
    # tells us they are mutual funds, so classify them alongside the rest.
    from core_analysis.services.mutual_fund_desk import (_register_sectors,
                                                         is_mutual_fund_name)
    sectors = _register_sectors([r["script"] for r in rows])
    for r in rows:
        sec = sectors.get(r["script"])
        if (not sec or sec == "Uncategorised") and is_mutual_fund_name(r["company_name"]):
            sec = "Mutual Fund"
        r["sector"] = sec or "Uncategorised"

    # Sort: biggest latest-month moves first (adds then trims), then holders.
    def sort_key(r):
        d = r["latest_delta"] or 0
        return (-abs(d), -(r["latest_kitta"] or 0))
    rows.sort(key=sort_key)

    sector_list = sorted({r["sector"] for r in rows})

    return {"ok": True, "symbol": symbol,
            "fund_name": _profiles().get(symbol, ""),
            "periods": periods, "latest_period": latest_period,
            "prev_period": latest_prev, "rows": rows, "summary": tally,
            "sectors": sector_list, "position_count": len(rows)}


# ─────────────────────────────────────────────────────────────────────────────
# View 3 — one fund + one company: the full share-count trail
# ─────────────────────────────────────────────────────────────────────────────
def fund_company_trail(symbol, script, limit=DEFAULT_MONTHS):
    """The detailed month-by-month trail of ONE fund's holding of ONE company:
    shares, month-on-month change (absolute and %), plus market value and the
    fund's own published weight for context."""
    symbol = (symbol or "").strip().upper()
    script = (script or "").strip().upper()
    window = _window(limit)
    periods = [p for p, _ in window]
    if not symbol or not script:
        return {"ok": False, "error": "Pick a fund and a company.",
                "periods": periods}
    if len(periods) < 2:
        return {"ok": False, "error": "Need at least two consecutive months.",
                "periods": periods}

    filed = set(MutualFundPortfolio.objects
                .filter(symbol=symbol, period__in=periods)
                .values_list("period", flat=True))
    detail = {}
    company_name = ""
    for period, kitta, mv, weight, company in (
            MutualFundHolding.objects
            .filter(portfolio__symbol=symbol, script=script,
                    portfolio__period__in=periods)
            .values_list("portfolio__period", "kitta", "market_value",
                         "weight_percent", "company_name")):
        detail[period] = {"kitta": kitta or ZERO, "market_value": mv,
                          "weight": weight}
        company_name = company_name or (company or "")

    def qty(period):
        if period in detail:
            return detail[period]["kitta"]
        return ZERO if period in filed else None

    steps = []
    for period, prev_period in window:
        cur = qty(period)
        action, delta, pct = "nodata", None, None
        if prev_period is not None:
            prev = qty(prev_period)
            action, delta = _classify(prev, cur)
            if delta is not None and prev and prev > 0:
                pct = round(float(delta) / float(prev) * 100.0, 2)
        d = detail.get(period, {})
        steps.append({
            "period": period,
            "kitta": _f(cur),
            "action": action,
            "delta": _f(delta),
            "change_pct": pct,
            "market_value": _f(d.get("market_value")),
            "weight_percent": _f(d.get("weight")),
            "filed": period in filed,
        })

    return {"ok": True, "symbol": symbol, "script": script,
            "fund_name": _profiles().get(symbol, ""),
            "company_name": company_name,
            "periods": periods, "steps": steps}
