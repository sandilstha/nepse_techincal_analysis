"""Order Flow board: which stocks are building up, rebuilt from the day's floorsheet.

Everything comes from the trades the live collector stores (or the official floorsheet
for past days), plus the 20-session baselines and time-of-day volume curve Market Radar
already keeps. No extra NEPSE calls except the headline index during the session.

NEPSE has no futures, so there is no open interest. Volume stands in for it:
  Long build-up    price up   on at least its normal volume for this time of day
  Short build-up   price down on at least its normal volume
  Low-volume rise  price up   on less than normal volume
  Low-volume fall  price down on less than normal volume
"Normal volume by now" = 20-day average daily volume x share of a day's volume usually
traded by this minute (market_radar.volume_curve).

Score (0-100) for the stock's direction:
  move     30  |change| against its own average daily move (3x = full marks)
  volume   25  volume against normal by now (5x = full marks)
  close    20  where the last price sits in the day's range (at the high = full, for a rise)
  trend    15  share of the chosen-timeframe bars closing in that direction
  vwap     10  last price on the right side of the day's VWAP
Checks (the five dots): on the right side of VWAP; in the top / bottom 30% of the day's
range; volume >= 1.5x normal; past the 20-day high / low; a break of structure that way.

Setup (per stock, chosen timeframe, previous session + today), smart-money style:
  swing high/low  a bar whose high (low) tops (undercuts) the 2 bars either side
  BOS             a close beyond the last swing in the trend's direction
  CHoCH           the first close beyond the last swing against the trend (a turn)
  OB              order block: the last opposite candle before the move that broke structure
  SWEEP           a bar that pokes past the last swing and closes back inside (stops taken)
  RETEST          price has come back into the order block since and held it
Levels: support and resistance from the daily chart's turning points over about six months
(``support_resistance``). One session's floor pivots were used before: tested on 19,644 past
stock-days their S1-R1 gap was 2.5% and only 16% held the next five closes, against 9.2% and
76% here. (A wider gap holds more by itself: prices turned at these levels no more often
than at random ones as far away, so read them as a map, not as a signal.)
Zone = the order block if there is one, else the day's VWAP to the last price. Stop just
beyond the zone; targets R1 and R2 (S1, S2 in a fall); reward-to-risk is to the first.
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, timedelta

from django.core.cache import cache

PAYLOAD_VERSION = 3
CACHE_LIVE, CACHE_PAST = 30, 3600
TIMEFRAMES = (5, 15, 30, 45)
DAY_START = 11 * 60            # continuous session; pre-open trades (10:45-11:00) join the first bar
DAY_END = 15 * 60
PATH_STEP = 5                  # minutes between points of the session paths
MIN_TURNOVER = 1_000_000       # Rs 10 lakh traded before a stock is ranked
LIST_SIZE = 20
SWING = 2
PROFILE_BINS = 18
LEVEL_DAYS, MIN_LEVEL_DAYS = 120, 10     # sessions behind support and resistance
LEVEL_SWING = 3                # a turning point tops (undercuts) this many sessions either side

_memo = {}                     # day -> (n trades, per-stock rows, source, trades); newest few days


def _hm(t):
    h, m, s = (int(x) for x in t.split(":"))
    return h * 60 + m


def _stocks(day):
    """{symbol: {"trades": [(minute, qty, rate)], ...}} for one day (memoised in process).
    A past session's floorsheet is final, so it is loaded once; today's is re-read so new
    trades show up (and re-grouped only when the trade count changes)."""
    from django.utils import timezone as djtz

    from core_analysis.services import bulk_orders as bo

    got = _memo.get(day)
    if got is not None and day < djtz.localdate():
        return got[1], got[2], got[3]
    trades, source, _ = bo.load_trades(day)
    if got is not None and got[0] == len(trades) and got[2] == source:
        return got[1], source, trades
    per = defaultdict(list)
    for _cid, sym, _b, _s, q, r, t in trades:
        try:
            per[sym].append((_hm(t), q, r))
        except (ValueError, AttributeError):
            continue
    _memo.pop(day, None)
    while len(_memo) > 4:
        _memo.pop(next(iter(_memo)))
    if trades:
        _memo[day] = (len(trades), per, source, trades)
    return per, source, trades


def bars(rows, tf, start=DAY_START):
    """OHLCV bars of ``tf`` minutes from (minute, qty, rate) rows in time order."""
    out = {}
    for m, q, r in rows:
        i = max(0, (m - start) // tf)
        b = out.get(i)
        if b is None:
            out[i] = [i, r, r, r, r, q]
        else:
            b[2] = max(b[2], r)
            b[3] = min(b[3], r)
            b[4] = r
            b[5] += q
    return [out[i] for i in sorted(out)]


def profile(rows, lo, hi, n=PROFILE_BINS):
    """Shares traded at each price level: n bins from the day's low (first) to high (last)."""
    out = [0] * n
    span = hi - lo
    for _m, q, r in rows:
        k = min(n - 1, int((r - lo) / span * n)) if span else n // 2
        out[k] += q
    return out


def _swings(bs):
    hi, lo = [], []
    # Higher than the bars before it and at least as high as the ones after: the next
    # bar often opens at this close, so an exact tie on the right still marks the top.
    for i in range(SWING, len(bs) - SWING):
        left, right = bs[i - SWING:i], bs[i + 1:i + SWING + 1]
        if bs[i][2] > max(b[2] for b in left) and bs[i][2] >= max(b[2] for b in right):
            hi.append(i)
        if bs[i][3] < min(b[3] for b in left) and bs[i][3] <= min(b[3] for b in right):
            lo.append(i)
    return hi, lo


def structure(bs):
    """Smart-money events on bars [idx, o, h, l, c, v] (oldest first).

    Returns {"events": [{"i", "kind", "dir", "level"}], "trend", "ob": {...} | None,
    "sweep", "retest", "bos", "choch"} where the last four are the direction (+1/-1) of the
    newest such event, or 0.
    """
    hi, lo = _swings(bs)
    hi_set, lo_set = set(hi), set(lo)
    events, trend = [], 0
    last_hi = last_lo = None           # (index, level) of the newest confirmed swing
    used_hi = used_lo = None
    ob = None
    for i, b in enumerate(bs):
        # A swing at j is only known SWING bars later.
        j = i - SWING
        if j in hi_set:
            last_hi = (j, bs[j][2])
        if j in lo_set:
            last_lo = (j, bs[j][3])
        c = b[4]
        if last_hi and last_hi[0] != used_hi and c > last_hi[1]:
            kind = "CHoCH" if trend == -1 else "BOS"
            events.append({"i": i, "kind": kind, "dir": 1, "level": last_hi[1]})
            used_hi, trend = last_hi[0], 1
            src = last_lo[0] if last_lo else max(0, i - 6)
            down = [k for k in range(src, i) if bs[k][4] < bs[k][1]]
            if down:
                k = down[-1]
                ob = {"dir": 1, "i": k, "lo": bs[k][3], "hi": max(bs[k][1], bs[k][4]), "from": i}
        elif last_lo and last_lo[0] != used_lo and c < last_lo[1]:
            kind = "CHoCH" if trend == 1 else "BOS"
            events.append({"i": i, "kind": kind, "dir": -1, "level": last_lo[1]})
            used_lo, trend = last_lo[0], -1
            src = last_hi[0] if last_hi else max(0, i - 6)
            up = [k for k in range(src, i) if bs[k][4] > bs[k][1]]
            if up:
                k = up[-1]
                ob = {"dir": -1, "i": k, "lo": min(bs[k][1], bs[k][4]), "hi": bs[k][2], "from": i}
        else:
            if last_lo and b[3] < last_lo[1] and c > last_lo[1]:
                events.append({"i": i, "kind": "SWEEP", "dir": 1, "level": last_lo[1]})
            elif last_hi and b[2] > last_hi[1] and c < last_hi[1]:
                events.append({"i": i, "kind": "SWEEP", "dir": -1, "level": last_hi[1]})
    retest = 0
    if ob:
        after = bs[ob["from"] + 1:]
        if ob["dir"] == 1 and any(b[3] <= ob["hi"] and b[4] >= ob["lo"] for b in after):
            retest = 1
        if ob["dir"] == -1 and any(b[2] >= ob["lo"] and b[4] <= ob["hi"] for b in after):
            retest = -1
    newest = lambda kind: next((e["dir"] for e in reversed(events) if e["kind"] == kind), 0)
    return {"events": events, "trend": trend, "ob": ob, "sweep": newest("SWEEP"),
            "bos": newest("BOS"), "choch": newest("CHoCH"), "retest": retest,
            "swing_hi": [bs[k][2] for k in hi][-3:], "swing_lo": [bs[k][3] for k in lo][-3:]}


def support_resistance(daily, price):
    """{"S1", "S2", "R1", "R2", "est"} around ``price`` from daily (high, low, close) rows, oldest first.

    Levels are the turning points (and the highest / lowest price) of the last LEVEL_DAYS
    sessions; turning points within half a normal day's range of each other are one level.
    S1 / R1 are the nearest at least one normal day's range (ATR) from the price, S2 / R2 the
    next at least that far on. Where the price has none left, 1.5 ATR steps stand in (``est``).
    """
    daily = daily[-LEVEL_DAYS:]
    if len(daily) < MIN_LEVEL_DAYS:
        return None
    ranges = [max(h, c0) - min(l, c0) for (h, l, _c), (_h, _l, c0) in zip(daily[1:], daily)][-14:]
    atr = max(sum(ranges) / len(ranges), price * 0.005)
    k = LEVEL_SWING
    points = [max(d[0] for d in daily), min(d[1] for d in daily)]
    for i in range(k, len(daily) - k):
        around = daily[i - k:i] + daily[i + 1:i + k + 1]
        if daily[i][0] >= max(d[0] for d in around):
            points.append(daily[i][0])
        if daily[i][1] <= min(d[1] for d in around):
            points.append(daily[i][1])
    groups = []
    for v in sorted(points):
        if groups and v - groups[-1][0] <= atr / 2:
            groups[-1].append(v)
        else:
            groups.append([v])
    found = [sum(g) / len(g) for g in groups]
    out = {"est": []}
    for side, d in (("R", 1), ("S", -1)):
        at = price
        for n in ("1", "2"):
            beyond = [v for v in found if (v - at) * d >= atr]
            if not beyond:
                out["est"].append(side + n)
            at = min(beyond, key=lambda v: abs(v - at)) if beyond else at + d * 1.5 * atr
            out[side + n] = at
    return out


def _daily(sym, day, prev_day, prev):
    """Adjusted (high, low, close) of the sessions before ``day``, in that day's own prices."""
    from core_analysis.models import AdjustedPrice as P
    rows = list(P.objects.filter(symbol=sym, business_date__lt=day).order_by("-business_date")
                .values_list("business_date", "high_price_adj", "low_price_adj", "close_price_adj")[:LEVEL_DAYS])[::-1]
    # On a book-close day NEPSE lowers the previous close: bring the older prices down with it.
    k = prev / float(rows[-1][3]) if rows and prev and rows[-1][3] and rows[-1][0] == prev_day else 1
    return [(float(h) * k, float(l) * k, float(c) * k) for _d, h, l, c in rows if h and l and c]


def _previous_session(day):
    from core_analysis.models import NepseDailyStockPrice as P
    return (P.objects.filter(business_date__lt=day).order_by("-business_date")
            .values_list("business_date", flat=True).first())


_hlc_memo = {}


def _prev_hlc(prev_day):
    from core_analysis.models import NepseDailyStockPrice as P
    if not prev_day:
        return {}
    if prev_day in _hlc_memo:
        return _hlc_memo[prev_day]
    out = {s: (float(h), float(l), float(c)) for s, h, l, c in P.objects.filter(business_date=prev_day)
            .values_list("symbol", "high_price", "low_price", "close_price") if h and l and c}
    if out:                                  # a settled session: fixed from here on
        if len(_hlc_memo) > 8:
            _hlc_memo.clear()
        _hlc_memo[prev_day] = out
    return out


def _sectors():
    from core_analysis.models import CompanyProfile
    return {s: (n or "Others") for s, n in CompanyProfile.objects.values_list("symbol", "sector_name")}


SHORT_SECTOR = {
    "Commercial Banks": "Banking", "Development Banks": "Dev Bank", "Finance": "Finance",
    "Microfinance": "Microfinance", "Hydro Power": "Hydropower", "Life Insurance": "Life Ins",
    "Non Life Insurance": "Non-Life Ins", "Manufacturing And Processing": "Manufacture",
    "Hotels And Tourism": "Hotels", "Investment": "Investment", "Tradings": "Trading",
    "Others": "Others",
}


def _metrics(sym, rows, prev, base, expected_share, tf):
    """Day figures, label and score for one stock (None when it cannot be priced)."""
    if not rows or not prev:
        return None
    qty = sum(q for _m, q, _r in rows)
    turnover = sum(q * r for _m, q, r in rows)
    o, last = rows[0][2], rows[-1][2]
    hi, lo = max(r for _m, _q, r in rows), min(r for _m, _q, r in rows)
    vwap = turnover / qty if qty else last
    chg = (last / prev - 1) * 100
    avg_vol = (base or {}).get("avg_vol") or 0
    normal = avg_vol * expected_share
    vol_x = qty / normal if normal else None
    d = 1 if chg > 0 else -1 if chg < 0 else 0
    bs = bars(rows, tf)
    closes = [b[4] for b in bs]
    steps = [closes[k] - closes[k - 1] for k in range(1, len(closes))]
    trend_share = (sum(1 for s in steps if s * d > 0) / len(steps)) if steps and d else 0
    rng = hi - lo
    loc = ((last - lo) / rng if d >= 0 else (hi - last) / rng) if rng else 0.5
    avg_move = (base or {}).get("avg_move") or 1.0
    vx = vol_x if vol_x is not None else 1.0
    score = 0.0
    if d:
        score = (30 * min(abs(chg) / max(avg_move, 0.5), 3) / 3
                 + 25 * min(vx, 5) / 5
                 + 20 * loc
                 + 15 * trend_share
                 + 10 * (1 if (last - vwap) * d > 0 else 0))
    hi20, lo20 = (base or {}).get("hi20"), (base or {}).get("lo20")
    st = structure(bs) if len(bs) > 2 * SWING else {"bos": 0, "choch": 0}
    checks = [
        bool(d) and (last - vwap) * d > 0,
        bool(d) and loc >= 0.7,
        vx >= 1.5,
        bool(d) and ((d > 0 and hi20 and last > hi20) or (d < 0 and lo20 and last < lo20)),
        bool(d) and (st.get("bos") == d or st.get("choch") == d),
    ]
    heavy = vx >= 1.0
    label = ("long" if heavy else "rise") if d > 0 else ("short" if heavy else "fall") if d < 0 else "flat"
    return {
        "symbol": sym, "price": round(last, 2), "prev": round(prev, 2), "open": round(o, 2),
        "high": round(hi, 2), "low": round(lo, 2), "vwap": round(vwap, 2),
        "chg": round(chg, 2), "chg_rs": round(last - prev, 2), "qty": qty, "turnover": round(turnover),
        "trades": len(rows), "vol_x": round(vol_x, 2) if vol_x is not None else None,
        "label": label, "dir": d, "score": round(score), "checks": checks,
        "spark": [round(c, 2) for c in closes][-24:],
        "vols": [b[5] for b in bs][-24:],
        "profile": profile(rows, lo, hi),
        "bar_dq": (bs[-1][5] - bs[-2][5]) if len(bs) > 1 else None,
        "tradable": turnover >= MIN_TURNOVER,
    }


def _path(rows, prev, now_min):
    """% change vs previous close every PATH_STEP minutes from 11:00 up to now (last trade carried)."""
    out, k, last = [], 0, None
    for m in range(DAY_START, min(now_min, DAY_END) + 1, PATH_STEP):
        while k < len(rows) and rows[k][0] <= m:
            last = rows[k][2]
            k += 1
        out.append(None if last is None else round((last / prev - 1) * 100, 2))
    return out


def _index(day, live):
    """(value, change, change %) of the NEPSE index for ``day`` (live from our NEPSE-API)."""
    if live:
        from core_analysis.services import index_contributors as ic
        got = ic.live_index()
        if got and got[0] == day and got[1] and got[2]:
            return got[2], got[2] - got[1], (got[2] / got[1] - 1) * 100
    from core_analysis.models import NepseMarketIndex as I
    r = I.objects.filter(business_date=day, sector_name="NEPSE INDEX").first()
    if r:
        return float(r.close_index), float(r.absolute_change), float(r.percentage_change)
    return None


def board(day=None, tf=15):
    """The whole board for ``day`` (default: the current / last session) at ``tf`` minutes."""
    from django.utils import timezone as djtz

    from core_analysis.services import accumulation as acc
    from core_analysis.services import bulk_orders as bo
    from core_analysis.services import broker_analytics as ba
    from core_analysis.services import live_floorsheet as lf
    from core_analysis.services import market_radar as mr

    tf = tf if tf in TIMEFRAMES else 15
    day = day or bo.session_day()
    if not day:
        return {"ok": False, "reason": "No floorsheet captured yet."}
    per, source, trades = _stocks(day)
    if not per:
        return {"ok": False, "reason": f"No trades stored for {day}."}
    ck = f"orderflow_v{PAYLOAD_VERSION}_{day}_{tf}_{source}_{len(trades)}"
    hit = cache.get(ck)
    if hit is not None:
        return hit

    live = day == djtz.localdate() and lf.market_open()
    base = mr.baselines(day)
    curve, _ = mr.volume_curve(day)
    prev = mr._official_prev(day)
    if not prev and source == "live" and day == djtz.localdate():
        prev = mr._api_prev()
    non_eq = set(acc._non_equity_symbols())
    sectors = _sectors()
    names = ba._company_names()
    now_min = max(m for rows in per.values() for m, _q, _r in rows[-1:])
    share = max(curve[mr._minute(now_min * 60)], mr.CURVE_FLOOR)

    stocks, paths = [], {}
    for sym, rows in per.items():
        if sym in non_eq:
            continue
        p = prev.get(sym) or (base.get(sym) or {}).get("prev")
        m = _metrics(sym, rows, p, base.get(sym), share, tf)
        if m is None:
            continue
        # A trade beyond the +-10% circuit means an unadjusted previous close (book close).
        if abs(m["chg"]) > mr.STALE_PCT:
            continue
        m["name"] = names.get(sym) or sym
        m["sector"] = SHORT_SECTOR.get(sectors.get(sym), sectors.get(sym) or "Others")
        stocks.append(m)
        paths[sym] = _path(rows, p, now_min)

    ranked = [s for s in stocks if s["tradable"]]
    longs = sorted((s for s in ranked if s["dir"] > 0), key=lambda s: -s["score"])[:LIST_SIZE]
    shorts = sorted((s for s in ranked if s["dir"] < 0), key=lambda s: -s["score"])[:LIST_SIZE]

    by_sector = defaultdict(list)
    for s in stocks:
        by_sector[s["sector"]].append(s["chg"])
    sector_rows = sorted(({"sector": k, "chg": round(sum(v) / len(v), 2), "n": len(v),
                           "up": sum(1 for x in v if x > 0), "down": sum(1 for x in v if x < 0)}
                          for k, v in by_sector.items()), key=lambda r: -r["chg"])

    idx = _index(day, live)
    all_qty = sum(q for _c, _s, _b, _x, q, _r, _t in trades)
    all_turn = sum(q * r for _c, _s, _b, _x, q, r, _t in trades)
    payload = {
        "ok": True, "date": day.isoformat(), "tf": tf, "source": source, "live": live,
        "last_time": f"{now_min // 60:02d}:{now_min % 60:02d}",
        "index": {"value": round(idx[0], 2), "chg": round(idx[1], 2), "pct": round(idx[2], 2)} if idx else None,
        "totals": {"turnover": round(all_turn, 2), "shares": all_qty, "trades": len(trades),
                   "scrips": len({t[1] for t in trades})},
        "counts": {"up": sum(1 for s in stocks if s["dir"] > 0), "down": sum(1 for s in stocks if s["dir"] < 0),
                   "flat": sum(1 for s in stocks if s["dir"] == 0)},
        "path_start": "11:00", "path_step": PATH_STEP,
        "stocks": stocks, "paths": paths, "sectors": sector_rows,
        "longs": [s["symbol"] for s in longs], "shorts": [s["symbol"] for s in shorts],
        "details": {s["symbol"]: detail(day, s["symbol"], tf, _given=(per, source)) for s in longs[:3] + shorts[:3]},
    }
    cache.set(ck, payload, CACHE_LIVE if source == "live" else CACHE_PAST)
    return payload


def detail(day, sym, tf=15, _given=None):
    """Chart bars (previous session + today), setup and levels for one stock."""
    from core_analysis.services import market_radar as mr

    sym = (sym or "").upper()
    per, _source = _given if _given else _stocks(day)[:2]
    rows = per.get(sym)
    if not rows:
        return None
    prev_day = _previous_session(day)
    prev_rows = []
    if prev_day:
        prev_per, _s, _t = _stocks(prev_day)
        prev_rows = prev_per.get(sym) or []
    old = [[b[0] - 100, *b[1:]] for b in bars(prev_rows, tf)]     # negative index = previous session
    today = bars(rows, tf)
    bs = old + today
    st = structure(bs)
    hlc = _prev_hlc(prev_day).get(sym)
    last = rows[-1][2]
    qty = sum(q for _m, q, _r in rows)
    vwap = sum(q * r for _m, q, r in rows) / qty if qty else last
    prev = mr._official_prev(day).get(sym) or (hlc[2] if hlc else None)
    lv = support_resistance(_daily(sym, day, prev_day, prev), last)
    d = 1 if prev and last > prev else -1 if prev and last < prev else 0
    ob = st["ob"] if st["ob"] and st["ob"]["dir"] == (d or st["ob"]["dir"]) else None
    zone = (ob["lo"], ob["hi"]) if ob else (min(vwap, last), max(vwap, last))
    plan = trade_plan(d, last, zone, lv)
    flags = {"SWEEP": st["sweep"] == d and d != 0, "CHoCH": st["choch"] == d and d != 0,
             "OB": bool(ob), "RETEST": st["retest"] == d and d != 0, "BOS": st["bos"] == d and d != 0}
    return {
        "symbol": sym, "dir": d, "tf": tf, "prev_day": prev_day.isoformat() if prev_day else None,
        "bars": [[b[0], round(b[1], 2), round(b[2], 2), round(b[3], 2), round(b[4], 2), b[5]] for b in bs],
        "split": len(old), "vwap": round(vwap, 2),
        "events": [dict(e, i=e["i"]) for e in st["events"][-6:]],
        "ob": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in ob.items()} if ob else None,
        "flags": flags, "flag_count": sum(flags.values()),
        "levels": {k: v if k == "est" else round(v, 2) for k, v in lv.items()} if lv else None,
        "zone": [round(zone[0], 2), round(zone[1], 2)],
        **plan,
    }


def trade_plan(d, last, zone, lv):
    """Stop, targets, risk % and reward:risk for the stock's direction."""
    if not lv or not d:
        return {"stop": None, "targets": [], "risk_pct": None, "rr": None}
    if d > 0:
        stop = zone[0] * 0.998 if zone[0] < last else lv["S1"]
        targets = [lv["R1"], lv["R2"]]
        risk = last - stop
        reward = targets[0] - last
    else:
        stop = zone[1] * 1.002 if zone[1] > last else lv["R1"]
        targets = [v for v in (lv["S1"], lv["S2"]) if v > 0]
        risk = stop - last
        reward = last - targets[0] if targets else 0
    rr = reward / risk if risk > 0 and reward > 0 else None
    return {"stop": round(stop, 2), "targets": [round(t, 2) for t in targets],
            "risk_pct": round(risk / last * 100, 2) if risk > 0 else None,
            "rr": round(rr, 1) if rr else None}
