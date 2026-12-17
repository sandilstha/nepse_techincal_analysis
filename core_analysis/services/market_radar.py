"""Market Radar — alerts for unusual trading, rebuilt from the day's floorsheet.

Every alert is found by replaying the day's trades in time order against each stock's
own normal behaviour, so the radar needs no scheduler and no extra NEPSE calls: it reads
the trades the live collector already stores (or the official floorsheet for past days),
and the alert times are the moments the condition first became true.

Baselines (per stock, from the 20 sessions before the day, nepse_daily_stock_prices):
  avg_vol   average daily volume
  avg_move  average absolute daily change, %
  hi20/lo20 highest high / lowest low
  hi52/lo52 52-week high / low as NEPSE reports it
Time-of-day shape (market-wide, from the official floorsheet of the last 10 sessions):
  curve[m]  the share of a day's volume normally traded by minute m of the session.
  A stock's normal volume "by now" = avg_vol x curve[now].

Alerts (each fires once per stock and direction, volume once per level):
  volume    traded so far >= 3x / 5x / 10x its normal volume by this time of day
  move      change >= 2x its average daily move (and at least 3%)
  breakout  price 0.5% above the 20-day high while trading at least its normal volume
            for the time of day; breakdown 0.5% below the 20-day low likewise
  level52   price 0.5% above the 52-week high / below the 52-week low
  burst     >= 2% move inside 5 minutes on >= 3x the normal 5-minute volume (30-min cool-down)
  circuit   at the +-10% daily limit
Volume, move and burst alerts need Rs 20 lakh traded in the stock first, so a few
odd-lot trades in an illiquid stock cannot raise them.

Bonus / right adjustments: NEPSE lowers the previous close on a book-close day. During the
session the adjusted previous close comes from our NEPSE-API (/PriceVolume) when it is
reachable (this PC); after the close from the synced daily prices. Where it differs from our
last close the 20-day / 52-week levels are unadjusted too, so that stock gets no level alerts.
Without either source (e.g. the Docker site during trading), a trade beyond the +-10% circuit
of our previous close proves it is stale, and that stock's change, move, level and circuit
alerts are skipped for the day.
"""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import date, timedelta

from django.core.cache import cache
from django.db import DatabaseError

PAYLOAD_VERSION = 2
CACHE_LIVE, CACHE_PAST = 30, 3600
LOOKBACK = 20            # sessions for the per-stock baselines
MIN_SESSIONS = 10        # fewer than this (new listing): no 20-day alerts
PROFILE_DAYS = 10        # sessions for the time-of-day curve
SESSION_START = 10 * 60 + 45   # 10:45, minutes since midnight
SESSION_END = 15 * 60          # 15:00
MIN_TURNOVER = 2_000_000       # Rs 20 lakh
VOL_LEVELS = (3, 5, 10)
MOVE_MULT, MOVE_MIN_PCT = 2.0, 3.0
BURST_SECS, BURST_PCT, BURST_VOL_MULT, BURST_COOLDOWN = 300, 2.0, 3.0, 1800
BURST_MIN_TURNOVER = 1_000_000  # Rs 10 lakh inside the 5-minute window
CIRCUIT_PCT = 9.8
STALE_PCT = 10.5         # a trade beyond the +-10% circuit means our previous close is unadjusted
CURVE_FLOOR = 0.03       # never expect less than 3% of a day's volume (opening minutes)
TYPES = ("volume", "move", "breakout", "level52", "burst", "circuit")
LEVEL_CROSS_PCT = 0.5    # a level counts once the price is this far past it


def _secs(t):
    """'HH:MM:SS' -> seconds since midnight (None if missing)."""
    if not t:
        return None
    try:
        h, m, s = (int(x) for x in t.split(":"))
    except ValueError:
        return None
    return h * 3600 + m * 60 + s


def _minute(secs):
    """Minute index into the session curve (0 = 10:45)."""
    return min(max(secs // 60 - SESSION_START, 0), SESSION_END - SESSION_START)


# ── Baselines ────────────────────────────────────────────────────────────────

def baselines(day):
    """{symbol: {...}} from the LOOKBACK sessions before ``day`` (fixed for the day: cached)."""
    ck = f"radar_base_v{PAYLOAD_VERSION}_{day}"
    hit = cache.get(ck)
    if hit is not None:
        return hit
    out = _baselines(day)
    # Only cache once the previous session's prices are in (else they may arrive later today).
    if out:
        cache.set(ck, out, 6 * 3600)
    return out


def _baselines(day):
    from core_analysis.models import NepseDailyStockPrice

    rows = (NepseDailyStockPrice.objects
            .filter(business_date__lt=day, business_date__gte=day - timedelta(days=LOOKBACK * 3))
            .order_by("business_date")
            .values_list("symbol", "high_price", "low_price", "close_price", "previous_close",
                         "total_traded_quantity", "fifty_two_week_high", "fifty_two_week_low"))
    per = defaultdict(list)
    for r in rows:
        per[r[0]].append(r)
    out = {}
    for sym, rs in per.items():
        rs = rs[-LOOKBACK:]
        moves = [abs(float(c) / float(p) - 1) * 100 for _s, _h, _l, c, p, _q, _a, _b in rs if c and p]
        last = rs[-1]
        out[sym] = {
            "sessions": len(rs),
            "avg_vol": sum(int(r[5] or 0) for r in rs) / len(rs),
            "avg_move": (sum(moves) / len(moves)) if moves else None,
            "hi20": max(float(r[1]) for r in rs if r[1]) if any(r[1] for r in rs) else None,
            "lo20": min(float(r[2]) for r in rs if r[2]) if any(r[2] for r in rs) else None,
            "hi52": float(last[6]) if last[6] else None,
            "lo52": float(last[7]) if last[7] else None,
            "prev": float(last[3]) if last[3] else None,
        }
    return out


def _official_prev(day):
    """NEPSE's own (corporate-action adjusted) previous close for ``day``, once synced."""
    from core_analysis.models import NepseDailyStockPrice

    return {s: float(p) for s, p in NepseDailyStockPrice.objects.filter(business_date=day)
            .values_list("symbol", "previous_close") if p}


def _api_prev(timeout=4):
    """NEPSE's adjusted previous close for today's traded stocks, from our NEPSE-API ({} if down).
    Cached 10 minutes when found (it does not change during the day), 60 s when the API is down."""
    from django.utils import timezone as djtz

    ck = f"radar_api_prev_{djtz.localdate()}"
    hit = cache.get(ck)
    if hit is not None:
        return hit
    out = _fetch_api_prev(timeout)
    cache.set(ck, out, 600 if out else 60)
    return out


def _fetch_api_prev(timeout):
    import requests

    from core_analysis.services.live_floorsheet import API

    try:
        rows = requests.get(f"{API}/PriceVolume", timeout=timeout).json()
        return {r["symbol"]: float(r["previousClose"]) for r in rows
                if r.get("symbol") and r.get("previousClose")}
    except Exception:                  # API down / unreachable (Docker): fall back to the guard
        return {}


def _linear_curve():
    n = SESSION_END - SESSION_START
    return [(m + 1) / (n + 1) for m in range(n + 1)]


def volume_curve(day):
    """(curve, sessions used): cumulative share of the day's volume by session minute,
    averaged over the last PROFILE_DAYS official floorsheets before ``day``."""
    ck = f"radar_curve_v{PAYLOAD_VERSION}_{day}"
    hit = cache.get(ck)
    if hit is not None:
        return hit
    from django.db.models import Sum
    from django.db.models.functions import ExtractHour, ExtractMinute

    from core_analysis.models import NepseFloorsheet

    n = SESSION_END - SESSION_START
    try:
        days = list(NepseFloorsheet.objects.filter(business_date__lt=day).values_list("business_date", flat=True)
                    .distinct().order_by("-business_date")[:PROFILE_DAYS])
        rows = list(NepseFloorsheet.objects.filter(business_date__in=days)
                    .values("business_date", h=ExtractHour("trade_time"), m=ExtractMinute("trade_time"))
                    .annotate(q=Sum("quantity")))
    except DatabaseError:              # table owned outside Django (absent in tests)
        days, rows = [], []
    per = defaultdict(lambda: [0] * (n + 1))
    for r in rows:
        if r["h"] is None or not r["q"]:
            continue
        per[r["business_date"]][_minute((r["h"] * 60 + r["m"]) * 60)] += int(r["q"])
    curves = []
    for buckets in per.values():
        total = sum(buckets)
        if not total:
            continue
        run, c = 0, []
        for q in buckets:
            run += q
            c.append(run / total)
        curves.append(c)
    if curves:
        curve = [sum(c[m] for c in curves) / len(curves) for m in range(n + 1)]
    else:
        curve = _linear_curve()
    out = (curve, len(curves))
    cache.set(ck, out, 12 * 3600)
    return out


# ── Replay ───────────────────────────────────────────────────────────────────

def scan(trades, base, curve, prev_override=None, non_equity=()):
    """Replay trades and return (alerts oldest-first, per-stock state).

    ``trades``: iterable of (symbol, qty, rate, 'HH:MM:SS'); replayed in time order.
    """
    prev_override = prev_override or {}
    rows = sorted(((s, q, r, t, _secs(t)) for s, q, r, t in trades if _secs(t) is not None and s not in non_equity),
                  key=lambda x: x[4])
    stale = set()
    for sym, _q, px, _t, _x in rows:
        b = base.get(sym)
        prev = b and (prev_override.get(sym) or b["prev"])
        if prev and abs(px / prev - 1) * 100 > STALE_PCT:
            stale.add(sym)
    state, alerts = {}, []

    def expected(b, secs):
        return b["avg_vol"] * max(curve[_minute(secs)], CURVE_FLOOR)

    for sym, qty, px, t, secs in rows:
        b = base.get(sym)
        if not b:
            continue
        official = prev_override.get(sym)
        # Levels (20-day / 52-week) are in unadjusted prices when NEPSE adjusted the previous close.
        adjusted = sym in stale or bool(official and b["prev"] and abs(official / b["prev"] - 1) > 0.01)
        prev = None if sym in stale else (official or b["prev"])
        st = state.get(sym)
        if st is None:
            st = state[sym] = {"vol": 0, "turnover": 0.0, "fired": set(), "win": deque(), "burst_at": {},
                               "first": px, "high": px, "low": px}
        st["vol"] += qty
        st["turnover"] += qty * px
        st["px"], st["time"] = px, t
        st["high"], st["low"] = max(st["high"], px), min(st["low"], px)
        chg = (px / prev - 1) * 100 if prev else None
        st["chg"] = chg
        liquid = st["turnover"] >= MIN_TURNOVER
        fired = st["fired"]

        def fire(key, kind, direction, strength, text):
            if key in fired:
                return
            fired.add(key)
            alerts.append({"time": t, "symbol": sym, "type": kind, "dir": direction,
                           "strength": round(strength, 1), "text": text, "price": px,
                           "change": round(chg, 2) if chg is not None else None})

        # Volume against the normal volume by this time of day.
        mult = st["vol"] / expected(b, secs) if b["avg_vol"] > 0 else 0
        if liquid and mult:
            top = max((lvl for lvl in VOL_LEVELS if mult >= lvl), default=None)
            if top and ("volume", top) not in fired:
                fired.update(("volume", lvl) for lvl in VOL_LEVELS if lvl < top)   # one alert per jump
                fire(("volume", top), "volume", "up" if (chg or 0) >= 0 else "down", mult,
                     f"{top}x its normal volume for {t[:5]}")
        # Move against the stock's usual daily move.
        if liquid and chg is not None and b["avg_move"] and b["sessions"] >= MIN_SESSIONS:
            need = max(MOVE_MULT * b["avg_move"], MOVE_MIN_PCT)
            if abs(chg) >= need:
                d = "up" if chg > 0 else "down"
                fire(("move", d), "move", d, abs(chg) / b["avg_move"],
                     f"{chg:+.1f}%, {abs(chg) / b['avg_move']:.1f}x its usual daily move")
        # Levels, crossed by at least LEVEL_CROSS_PCT (a trade a paisa past the level is noise):
        # 52-week high/low always; 20-day high/low only on normal volume or more.
        if b["sessions"] >= MIN_SESSIONS and not adjusted:
            on_volume = liquid and mult >= 1
            k = 1 + LEVEL_CROSS_PCT / 100
            if b["hi52"] and px >= b["hi52"] * k:
                fire(("level52", "up"), "level52", "up", (px / b["hi52"] - 1) * 100,
                     f"New 52-week high, {(px / b['hi52'] - 1) * 100:.1f}% above {b['hi52']:,.1f}")
            elif on_volume and b["hi20"] and px >= b["hi20"] * k:
                fire(("breakout", "up"), "breakout", "up", (px / b["hi20"] - 1) * 100,
                     f"Above its 20-day high {b['hi20']:,.1f} on {mult:.1f}x volume")
            if b["lo52"] and px <= b["lo52"] / k:
                fire(("level52", "down"), "level52", "down", (1 - px / b["lo52"]) * 100,
                     f"New 52-week low, {(1 - px / b['lo52']) * 100:.1f}% below {b['lo52']:,.1f}")
            elif on_volume and b["lo20"] and px <= b["lo20"] / k:
                fire(("breakout", "down"), "breakout", "down", (1 - px / b["lo20"]) * 100,
                     f"Below its 20-day low {b['lo20']:,.1f} on {mult:.1f}x volume")
        # 5-minute burst.
        win = st["win"]
        win.append((secs, px, qty))
        while win and win[0][0] < secs - BURST_SECS:
            win.popleft()
        if liquid and len(win) > 1 and b["avg_vol"] > 0:
            p0 = win[0][1]
            pct = (px / p0 - 1) * 100
            wq = sum(x[2] for x in win)
            wamt = sum(x[1] * x[2] for x in win)
            m = _minute(secs)
            exp5 = b["avg_vol"] * max(curve[m] - curve[max(m - 5, 0)], 0.005)
            d = "up" if pct > 0 else "down"
            if abs(pct) >= BURST_PCT and wq >= BURST_VOL_MULT * exp5 and wamt >= BURST_MIN_TURNOVER \
                    and secs - st["burst_at"].get(d, -10 ** 6) >= BURST_COOLDOWN:
                st["burst_at"][d] = secs
                alerts.append({"time": t, "symbol": sym, "type": "burst", "dir": d,
                               "strength": round(wq / exp5, 1), "price": px,
                               "change": round(chg, 2) if chg is not None else None,
                               "text": f"{pct:+.1f}% in 5 min on {wq:,} kitta ({wq / exp5:.0f}x normal)"})
        # Circuit.
        if chg is not None and abs(chg) >= CIRCUIT_PCT:
            d = "up" if chg > 0 else "down"
            fire(("circuit", d), "circuit", d, abs(chg), f"{'Upper' if d == 'up' else 'Lower'} circuit ({chg:+.1f}%)")

    # Final per-stock picture.
    stocks = {}
    for sym, st in state.items():
        b = base[sym]
        exp_now = expected(b, _secs(st["time"])) if b["avg_vol"] else None
        stocks[sym] = {"symbol": sym, "price": st["px"], "change": round(st["chg"], 2) if st["chg"] is not None else None,
                       "volume": st["vol"], "turnover": round(st["turnover"], 2),
                       "vol_x": round(st["vol"] / exp_now, 1) if exp_now else None,
                       "move_x": round(abs(st["chg"]) / b["avg_move"], 1) if st["chg"] is not None and b["avg_move"] else None,
                       "high": st["high"], "low": st["low"], "time": st["time"],
                       "adjusted": sym in stale or bool(prev_override.get(sym) and b["prev"]
                                                        and abs(prev_override[sym] / b["prev"] - 1) > 0.01)}
    return alerts, stocks


# ── Payload ──────────────────────────────────────────────────────────────────

def _day_payload(day):
    from django.utils import timezone as djtz

    from core_analysis.services import accumulation as acc
    from core_analysis.services import broker_analytics as ba
    from core_analysis.services import bulk_orders as bo

    trades, source, _brokers = bo.load_trades(day)
    ck = f"radar_v{PAYLOAD_VERSION}_{day}_{source}_{len(trades)}"
    hit = cache.get(ck)
    if hit is not None:
        return hit
    base = baselines(day)
    curve, curve_days = volume_curve(day)
    non_eq = acc._non_equity_symbols()
    prev = _official_prev(day)
    if not prev and trades and source == "live" and day == djtz.localdate():
        prev = _api_prev()
    alerts, stocks = scan(((s, q, r, t) for _c, s, _b, _x, q, r, t in trades), base, curve,
                          prev_override=prev, non_equity=non_eq)
    names = ba._company_names()
    per = defaultdict(list)
    for a in alerts:
        a["name"] = names.get(a["symbol"]) or a["symbol"]
        per[a["symbol"]].append(a["type"])
    hot = []
    for sym, kinds in per.items():
        s = dict(stocks.get(sym) or {"symbol": sym}, name=names.get(sym) or sym,
                 alerts=len(kinds), types=sorted(set(kinds), key=TYPES.index))
        hot.append(s)
    hot.sort(key=lambda s: (-len(s["types"]), -(s.get("vol_x") or 0)))
    counts = {k: 0 for k in TYPES}
    for a in alerts:
        counts[a["type"]] += 1
    payload = {"date": day.isoformat(), "source": source, "contracts": len(trades),
               "last_time": max((s["time"] for s in stocks.values()), default=None),
               "alerts": alerts[::-1], "hot": hot, "counts": counts,
               "curve_days": curve_days, "stocks_scanned": len(stocks), "adjusted_prev": bool(prev)}
    cache.set(ck, payload, CACHE_LIVE if source == "live" else CACHE_PAST)
    return payload


def radar(day=None, held=()):
    """The radar for ``day`` (default: today from 10:45 on a trading day, else the last session)."""
    from django.utils import timezone as djtz

    from core_analysis.services import bulk_orders as bo
    from core_analysis.services import live_floorsheet as lf

    day = day or bo.session_day()
    if not day:
        return {"ok": False, "reason": "No floorsheet captured yet."}
    if isinstance(day, str):
        day = date.fromisoformat(day)
    p = _day_payload(day)
    held = {s.upper() for s in held}
    alerts = [dict(a, held=a["symbol"] in held) for a in p["alerts"]]
    hot = [dict(s, held=s["symbol"] in held) for s in p["hot"]]
    return dict(p, ok=True, alerts=alerts, hot=hot,
                live=day == djtz.localdate() and lf.market_open())
