"""Broker Grip (concentrated buy & sell) — which stocks had one or two brokers doing most of
the NET buying (or net selling) over a window.

Replaces the old "Broker Exposure Monitor", which ranked brokers by GROSS
volume. Gross volume has two blind spots this module fixes:

* a broker that bought 90% and also sold 80% looked like a 90% buyer — here
  every broker is netted first (bought − sold), so churn cancels out;
* a matched block (one buyer, one seller, e.g. a promoter transfer) looked like
  "100% concentrated" on both sides — those are dropped, and non-equity
  listings (promoter shares, debentures, mutual funds, preference shares) are
  excluded with the same tests the A/D Radar uses.

For each stock in the window:

    net_b      = shares broker b bought − shares it sold
    gross      = total shares traded
    net pool   = Σ net_b over brokers with net_b > 0   (= the net-selling pool)
    transfer % = net pool / gross — how much of the volume actually changed hands
                 between brokers rather than churning inside them
    top-2 %    = the two largest net buyers' share of the net pool
    grip %     = the two largest net buyers' net / gross  (ranking key)

A stock is flagged "concentrated buying" when top-2 % ≥ 60, transfer % ≥ 15
and grip % ≥ 10, after a turnover floor (Rs 50 lakh a session on average and
Rs 1 crore over the window — below that a few thousand shares make any stock
look "concentrated"). Selling is the mirror image. For
every flagged stock the leading broker's persistence is counted: on how many of
the window's sessions it was a net buyer (seller) of that stock.

TWO-SIDED stocks — where the opposite side is ALSO ≥ 60% in its top 2, i.e. a
few brokers passing shares to each other — go to a separate ``transfers`` list
instead of appearing in both the buying and the selling list. They showed no
predictive value in the backtest.

Backtested and audited 2026-12-11 (see EVIDENCE): next-day entry, against both
the average and the typical (median) stock. The plain one-sided SELLING list
lags the AVERAGE stock (≈ −0.5% to −0.8% over 20 sessions) mainly because its
stocks are rarely among the big winners — against the TYPICAL stock it is flat.
The WARNING rule (one-sided selling over a month-like window of 15–25 sessions
while the price fell) is
the one signal that survives every check: −1.27% vs the average, −0.64% vs the
typical stock, negative in all four years. Concentrated BUYING has no edge.
Concentration is not evidence of anything improper.
"""
from __future__ import annotations

import logging

from django.core.cache import cache

from core_analysis.services import accumulation as acc
from core_analysis.services import broker_analytics as ba

logger = logging.getLogger(__name__)

PAYLOAD_VERSION = 5
TOP_N = 2                      # brokers that count as "the concentrated few"
MIN_TOP_SHARE = 60.0           # % of the net pool held by the top-2
MIN_TRANSFER = 15.0            # % of gross volume that was real net transfer
MIN_GRIP = 10.0                # top-2 net as % of gross volume
BLOCK_SHARE = 90.0             # one buyer AND one seller each ≥ this % → matched block
MIN_TURNOVER_PER_SESSION = 5_000_000.0   # Rs 50 lakh average per session
MIN_TURNOVER_WINDOW = 10_000_000.0       # and at least Rs 1 crore over the window
ROW_LIMIT = 60

# Backtest, audited 2026-12-11: the live rules replayed on every session
# 2023-01-01 → 2026-12-10 (900 sessions), ENTERING THE DAY AFTER the signal (the
# floorsheet is only known after the close). "vs average" = forward return minus
# the equal-weight average of every stock that passed the same filters that day;
# "vs typical" = minus their median. t-stats are Newey-West on the per-date
# mean. Threshold sweep (top-2 50–80%, grip 5–30%) kept every selling result
# negative and every buying result near zero. Attrition ≈ 0.1–0.2%. Scratch
# scripts, not shipped — rerun before changing any threshold.
# "Selling while the price fell" was tested on 20-session windows only, so the
# tag is limited to month-like windows — on 3-month / 1-year ranges it is untested.
WARNING_MIN_SESSIONS = 15
WARNING_MAX_SESSIONS = 25
EVIDENCE = {
    "tested": ("2023-01-01 → 2026-12-10 · 900 sessions · entry the day after the signal · "
               "one-sided lists (two-sided stocks tested separately)"),
    "warning": {
        "label": "Monthly one-sided selling while the price fell",
        "ret_20": -1.27, "ret_20_typical": -0.64, "beat_typical": 44.0, "t_20": -5.17,
        "ret_60": -2.34,
        "by_year_20": {"2023": -1.35, "2024": -1.32, "2025": -1.07, "2026": -1.38},
    },
    "sell": {
        "verdict": "lags the average stock, not the typical one",
        "rows": [
            {"window": "Daily", "ret_20": -0.54, "ret_20_typical": 0.17, "beat_typical": 50.4, "ret_60": -0.74, "t_20": -3.04},
            {"window": "Weekly", "ret_20": -0.81, "ret_20_typical": -0.04, "beat_typical": 48.5, "ret_60": -1.41, "t_20": -3.32},
            {"window": "Monthly", "ret_20": -0.78, "ret_20_typical": -0.02, "beat_typical": 46.8, "ret_60": -1.72, "t_20": -3.39},
        ],
    },
    "buy": {
        "verdict": "no edge",
        "rows": [
            {"window": "Daily", "ret_20": -0.19, "ret_20_typical": 0.68, "beat_typical": 49.7, "ret_60": -0.55, "t_20": -0.95},
            {"window": "Weekly", "ret_20": -0.16, "ret_20_typical": 0.67, "beat_typical": 48.3, "ret_60": -0.73, "t_20": -1.34},
            {"window": "Monthly", "ret_20": 0.08, "ret_20_typical": 0.87, "beat_typical": 49.0, "ret_60": -1.11, "t_20": -0.13},
        ],
    },
    "two_sided": {
        "verdict": "no signal",
        "rows": [
            {"window": "Daily", "ret_20": 0.30, "ret_20_typical": 0.92, "beat_typical": 52.7, "ret_60": 0.87, "t_20": 1.35},
            {"window": "Weekly", "ret_20": 0.65, "ret_20_typical": 1.28, "beat_typical": 51.4, "ret_60": 0.81, "t_20": 0.93},
            {"window": "Monthly", "ret_20": -0.37, "ret_20_typical": -0.21, "beat_typical": 53.8, "ret_60": -0.84, "t_20": -1.27},
        ],
    },
    "note": ("NEPSE returns are lopsided — a few big winners lift the average, so most "
             "stocks lag it. The plain selling list lags the AVERAGE stock because its "
             "stocks are rarely the big winners; against the TYPICAL stock it is flat. "
             "Only the warning rows also lag the typical stock, and did so in every year. "
             "Buying and two-sided transfers show nothing. Round trip ≈ 0.6%."),
}

RULES = {
    "top_n": TOP_N,
    "min_top_share": MIN_TOP_SHARE,
    "min_transfer": MIN_TRANSFER,
    "min_grip": MIN_GRIP,
    "block_share": BLOCK_SHARE,
    "min_turnover_per_session": MIN_TURNOVER_PER_SESSION,
    "min_turnover_window": MIN_TURNOVER_WINDOW,
}


def _nets(buy_cells, sell_cells):
    """{broker: [net_qty, bought_qty, sold_qty, net_amount]} for one stock."""
    out = {}
    for b, cell in (buy_cells or {}).items():
        r = out.setdefault(b, [0.0, 0.0, 0.0, 0.0])
        r[0] += cell[0]; r[1] += cell[0]; r[3] += cell[1]
    for b, cell in (sell_cells or {}).items():
        r = out.setdefault(b, [0.0, 0.0, 0.0, 0.0])
        r[0] -= cell[0]; r[2] += cell[0]; r[3] -= cell[1]
    return out


def symbol_concentration(buy_cells, sell_cells):
    """Net-concentration metrics for one stock's window cells (pure, testable).

    Returns None when nothing traded. ``buy`` / ``sell`` hold the per-side
    summary; ``block`` is True for a matched one-buyer/one-seller trade.
    """
    gross = sum(c[0] for c in (buy_cells or {}).values())
    gross = max(gross, sum(c[0] for c in (sell_cells or {}).values()))
    turnover = max(sum(c[1] for c in (buy_cells or {}).values()),
                   sum(c[1] for c in (sell_cells or {}).values()))
    if gross <= 0:
        return None
    nets = _nets(buy_cells, sell_cells)
    pool = sum(v[0] for v in nets.values() if v[0] > 0)

    top_buy_gross = max((c[0] for c in (buy_cells or {}).values()), default=0)
    top_sell_gross = max((c[0] for c in (sell_cells or {}).values()), default=0)
    block = (100.0 * top_buy_gross / gross >= BLOCK_SHARE
             and 100.0 * top_sell_gross / gross >= BLOCK_SHARE)

    def side(sign):
        ranked = sorted(((b, v) for b, v in nets.items() if sign * v[0] > 0),
                        key=lambda kv: -sign * kv[1][0])
        top = ranked[:TOP_N]
        top_net = sum(abs(v[0]) for _b, v in top)
        brokers = [
            {
                "broker": b,
                "net": round(abs(v[0])),
                "bought": round(v[1]),
                "sold": round(v[2]),
                "avg_price": round(abs(v[3]) / abs(v[0]), 2) if v[0] else 0.0,
                "pct_pool": round(100.0 * abs(v[0]) / pool, 1) if pool else 0.0,
                "pct_gross": round(100.0 * abs(v[0]) / gross, 1),
                "value": round(abs(v[3]), 2),
            }
            for b, v in top
        ]
        return {
            "brokers": brokers,
            "n_brokers": len(ranked),
            "top_share": round(100.0 * top_net / pool, 1) if pool else 0.0,
            "grip": round(100.0 * top_net / gross, 1),
        }

    return {
        "gross": round(gross),
        "turnover": round(turnover, 2),
        "transfer": round(100.0 * pool / gross, 1),
        "block": block,
        "buy": side(+1),
        "sell": side(-1),
    }


def _is_flagged(side, transfer):
    return (side["top_share"] >= MIN_TOP_SHARE
            and transfer >= MIN_TRANSFER
            and side["grip"] >= MIN_GRIP)


def _persistence(dates, wanted):
    """{(sym, broker, sign): sessions on which that broker was net that way}.

    ``wanted`` is the small set of (sym, broker, sign) triples to check, so the
    cost is one cached day aggregate per session, not a full recompute.
    """
    out = {k: 0 for k in wanted}
    traded = {}
    if not wanted:
        return out, traded
    syms = {k[0] for k in wanted}
    for ds in dates:
        day = ba.get_day_aggregate(ds)
        if not day:
            continue
        for sym in syms:
            if sym in day["buy"] or sym in day["sell"]:
                traded[sym] = traded.get(sym, 0) + 1
        for sym, broker, sign in wanted:
            bq = (day["buy"].get(sym, {}).get(broker) or (0, 0))[0]
            sq = (day["sell"].get(sym, {}).get(broker) or (0, 0))[0]
            if sign * (bq - sq) > 0:
                out[(sym, broker, sign)] += 1
    return out, traded


def _single_session_changes(symbols, date_str):
    """% change vs previous close for a one-session window."""
    try:
        from core_analysis.models import NepseDailyStockPrice

        rows = NepseDailyStockPrice.objects.filter(
            business_date=date_str, symbol__in=list(symbols)
        ).values_list("symbol", "close_price", "previous_close")
        return {s: round(100.0 * (float(c) / float(p) - 1), 2)
                for s, c, p in rows if c and p}
    except Exception:  # pragma: no cover - price overlay is best-effort
        logger.exception("single-session price change failed")
        return {}


def _live_session_changes(symbols, date_str):
    """% change of the last live trade vs the previous close (today, before NEPSE's prices sync)."""
    try:
        from core_analysis.models import LiveFloorsheetTrade, NepseDailyStockPrice

        prev = {}
        for s, c in (NepseDailyStockPrice.objects.filter(business_date__lt=date_str, symbol__in=list(symbols),
                                                         business_date__gte=_days_before(date_str, 20))
                     .order_by("business_date").values_list("symbol", "close_price")):
            if c:
                prev[s] = float(c)
        out = {}
        for s in symbols:
            last = (LiveFloorsheetTrade.objects.filter(business_date=date_str, symbol=s)
                    .order_by("-trade_time", "-contract_id").values_list("rate", flat=True).first())
            if last and prev.get(s):
                out[s] = round(100.0 * (float(last) / prev[s] - 1), 2)
        return out
    except Exception:  # pragma: no cover - price overlay is best-effort
        logger.exception("live price change failed")
        return {}


def _days_before(date_str, n):
    from datetime import date, timedelta

    return date.fromisoformat(date_str) - timedelta(days=n)


def _today_notice(end):
    """While today's session runs (or before its brokers are in), say which day is shown and why."""
    from django.utils import timezone as djtz

    from core_analysis.services import bulk_orders as bo

    today = djtz.localdate()
    try:
        if not end or end >= today.isoformat() or bo.session_day() != today:
            return None
    except Exception:  # pragma: no cover - the notice is best-effort
        return None
    return (f"Showing {end}, the last session with broker numbers. NEPSE publishes today's broker numbers "
            f"after the 3 pm close; Broker Grip switches to today automatically at about 15:05.")


def _previous_session(date_str):
    """The last trading date before ``date_str`` (None if unknown)."""
    try:
        from django.db.models import Max
        from core_analysis.models import NepseDailyStockPrice

        d = NepseDailyStockPrice.objects.filter(business_date__lt=date_str).aggregate(
            m=Max("business_date"))["m"]
        return d.strftime("%Y-%m-%d") if d else None
    except Exception:  # pragma: no cover - best-effort
        logger.exception("previous session lookup failed")
        return None


def concentrated_flow(range_key="today", sector="All", start=None, end=None):
    """Stocks with concentrated net buying / net selling over a window."""
    ck = (f"concflow_v{PAYLOAD_VERSION}_{range_key}_{start}_{end}_{sector}"
          f"_{ba.get_latest_trading_date()}_{ba._range_generation()}")
    cached = cache.get(ck)
    if cached is not None:
        return cached

    agg = ba._window_aggregate(range_key, start, end)
    if not agg:
        return {"ok": False, "reason": "Floorsheet aggregate unavailable.",
                "buy": [], "sell": [], "transfers": []}
    dates = sorted(agg.get("dates") or [])
    sessions = max(1, len(dates))
    buy, sell, secmap = agg["buy"], agg["sell"], agg["sector"]
    traded = set(buy) | set(sell)

    non_equity = acc._non_equity_symbols()
    listed = set(ba._company_names()) or traded
    min_turnover = max(MIN_TURNOVER_WINDOW, MIN_TURNOVER_PER_SESSION * sessions)
    skipped = {"instrument": 0, "turnover": 0, "block": 0}
    scanned = 0
    flagged = {"buy": [], "sell": []}
    transfers = []

    for sym in traded:
        sec = secmap.get(sym) or ""
        if sector and sector != "All" and sec != sector:
            continue
        if (sec.strip().lower() in acc.EXCLUDED_SECTORS or sym in non_equity
                or acc._is_promoter_share(sym, listed)):
            skipped["instrument"] += 1
            continue
        m = symbol_concentration(buy.get(sym), sell.get(sym))
        if not m:
            continue
        if m["turnover"] < min_turnover:
            skipped["turnover"] += 1
            continue
        if m["block"]:
            skipped["block"] += 1
            continue
        scanned += 1
        hit = {k: _is_flagged(m[k], m["transfer"]) for k in ("buy", "sell")}
        two_sided = ((hit["buy"] or hit["sell"])
                     and m["buy"]["top_share"] >= MIN_TOP_SHARE
                     and m["sell"]["top_share"] >= MIN_TOP_SHARE)
        if two_sided:
            # A few brokers passing shares to each other: one row in its own
            # list, not the same stock in both the buying and selling lists.
            transfers.append({
                "symbol": sym,
                "sector": sec,
                "gross": m["gross"],
                "turnover": m["turnover"],
                "transfer": m["transfer"],
                "grip": max(m["buy"]["grip"], m["sell"]["grip"]),
                "buy": {k: m["buy"][k] for k in ("top_share", "grip", "brokers", "n_brokers")},
                "sell": {k: m["sell"][k] for k in ("top_share", "grip", "brokers", "n_brokers")},
            })
            continue
        for key, other in (("buy", "sell"), ("sell", "buy")):
            if hit[key]:
                flagged[key].append({
                    "symbol": sym,
                    "sector": sec,
                    "gross": m["gross"],
                    "turnover": m["turnover"],
                    "transfer": m["transfer"],
                    "top_share": m[key]["top_share"],
                    "grip": m[key]["grip"],
                    "n_brokers": m[key]["n_brokers"],
                    "brokers": m[key]["brokers"],
                    "other_top_share": m[other]["top_share"],
                    "other_n_brokers": m[other]["n_brokers"],
                })

    for key in flagged:
        flagged[key].sort(key=lambda r: -r["grip"])
        flagged[key] = flagged[key][:ROW_LIMIT]
    transfers.sort(key=lambda r: -r["grip"])
    transfers = transfers[:ROW_LIMIT]

    # Persistence of the lead broker, and price change over the window.
    wanted = set()
    for key, sign in (("buy", 1), ("sell", -1)):
        for r in flagged[key]:
            if r["brokers"]:
                wanted.add((r["symbol"], r["brokers"][0]["broker"], sign))
    persist, traded_days = (_persistence(dates, wanted) if sessions > 1
                            else ({k: 1 for k in wanted}, {}))
    shown = {r["symbol"] for k in flagged for r in flagged[k]} | {r["symbol"] for r in transfers}
    if sessions > 1:
        # From the close BEFORE the window, so the first session's move counts
        # (as in the backtest); falls back to the first close in the window.
        prev = _previous_session(dates[0])
        changes = ba._window_close_changes(shown, ([prev] if prev else []) + dates)
    else:
        changes = _single_session_changes(shown, dates[0]) if dates else {}
        if dates and not changes and ba.day_source(dates[0]) == "live":
            changes = _live_session_changes(shown, dates[0])

    for key, sign in (("buy", 1), ("sell", -1)):
        for r in flagged[key]:
            lead = r["brokers"][0]["broker"] if r["brokers"] else None
            r["lead_days"] = persist.get((r["symbol"], lead, sign), 0)
            r["traded_days"] = traded_days.get(r["symbol"], 1 if sessions == 1 else 0)
            chg = changes.get(r["symbol"])
            r["price_chg"] = round(chg, 2) if chg is not None else None
            # The backtest's strongest case: one-sided concentrated selling over a
            # month-like window while the price was already falling.
            r["warning"] = bool(key == "sell"
                                and WARNING_MIN_SESSIONS <= sessions <= WARNING_MAX_SESSIONS
                                and r["price_chg"] is not None and r["price_chg"] < 0)
    for r in transfers:
        chg = changes.get(r["symbol"])
        r["price_chg"] = round(chg, 2) if chg is not None else None

    payload = {
        "ok": True,
        "sessions": sessions,
        "start": dates[0] if dates else None,
        "end": dates[-1] if dates else None,
        "scanned": scanned,
        "skipped": skipped,
        "rules": RULES,
        "evidence": EVIDENCE,
        "warning_min_sessions": WARNING_MIN_SESSIONS,
        "warning_max_sessions": WARNING_MAX_SESSIONS,
        "buy": flagged["buy"],
        "sell": flagged["sell"],
        "transfers": transfers,
        "source": ba.day_source(dates[-1]) if dates else None,
        "notice": _today_notice(dates[-1] if dates else None),
    }
    cache.set(ck, payload, ba.RANGE_TTL)
    return payload
