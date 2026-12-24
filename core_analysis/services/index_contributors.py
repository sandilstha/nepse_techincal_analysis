"""index_contributors.py - our own NEPSE index point contributors.

NEPSE's index is market-cap weighted:

    index = sum(listed shares x price) / divisor

so one stock's share of today's move, in index points, is

    points = listed shares x (price - previous close) / divisor
    divisor = sum(listed shares x previous close) / previous index

Listed shares come from NEPSE's security details (ListedShares, sync_listed_shares, weekly).
Prices: during the session NEPSE-API's /LiveMarket (last traded price, previous close) and
/NepseIndex; after the close the day's official prices (nepse_daily_stock_prices) and index.
A stock that has not traded adds 0 points and keeps its last close in the divisor.

The points add up to our own computed index move; `check` compares it with NEPSE's
official index so a wrong share count (a bonus issue not synced yet) shows up as a gap.

Returns the same shape as nepse_contributors.fetch_contributors (index, positive, negative,
sectors) plus `all` (every stock) and `check`, or None when the data is not there yet.
"""
from __future__ import annotations

import logging
from datetime import timedelta

import requests
from django.core.cache import cache
from django.db.models import Max
from django.utils import timezone

logger = logging.getLogger(__name__)

CACHE_KEY = "own_index_contributors:v1"
TTL_LIVE = 45
TTL_EOD = 600
TOP_N = 8
# Instruments in the NEPSE index: ordinary shares. Mutual funds have their own index and
# are left out (checked against the official index: including them overshoots the move).
INDEX_INSTRUMENTS = {"EQ"}
MIN_STOCKS = 150            # share counts needed before we trust the sums


def clear_cache():
    cache.delete(CACHE_KEY)


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _universe():
    # A company's listed count already includes its promoter shares, so the separate
    # promoter-share securities (NIMBPO, HIDCLP, ...) would count them twice. Leaving
    # them out brings our sum to within ~0.05 points of NEPSE's move (checked over
    # 8 sessions; counting them was off by up to 2 points).
    from core_analysis.models import ListedShares
    return {r["symbol"]: r for r in ListedShares.objects.filter(instrument__in=INDEX_INSTRUMENTS)
            .exclude(security_name__icontains="promoter")
            .values("symbol", "listed_shares", "sector", "security_name")}


def _last_closes(before):
    """symbol -> last official close before `before` (for stocks with no trade today)."""
    from core_analysis.models import NepseDailyStockPrice as P
    since = before - timedelta(days=45)
    latest = dict(P.objects.filter(business_date__lt=before, business_date__gte=since)
                  .values("symbol").annotate(d=Max("business_date")).values_list("symbol", "d"))
    out = {}
    for sym, px, day in (P.objects.filter(business_date__lt=before, business_date__gte=since)
                         .values_list("symbol", "close_price", "business_date")):
        if latest.get(sym) == day:
            out[sym] = _f(px)
    return out


RAW_TTL_LIVE = 20          # one NEPSE-API answer serves every page for this long
RAW_TTL_CLOSED = 300


def _get(url):
    return requests.get(url, timeout=30).json()


def _raw_ttl():
    from core_analysis.services.live_floorsheet import market_open
    return RAW_TTL_LIVE if market_open() else RAW_TTL_CLOSED


def _indices():
    """NEPSE-API /NepseIndex (shared cache), or None when unreachable."""
    ck = "nepseapi_raw:NepseIndex"
    hit = cache.get(ck)
    if hit is not None:
        return hit or None
    try:
        out = _get(f"{_api()}/NepseIndex")
    except (requests.RequestException, ValueError):
        out = None
    cache.set(ck, out or [], _raw_ttl() if out else 30)
    return out


def _api():
    from core_analysis.services.live_floorsheet import API
    return API


def _nepse_row(indices):
    return next((i for i in indices or [] if str(i.get("index", "")).upper() == "NEPSE INDEX"), None)


def _stamp_day(nepse):
    try:
        return timezone.datetime.fromisoformat(str(nepse.get("generatedTime") or "")[:10]).date()
    except ValueError:
        return None


def live_index():
    """(day, previous close, current value) of the NEPSE index from NEPSE-API only, or None.
    One light request (cached), for pages that need the index but not every stock."""
    nepse = _nepse_row(_indices())
    day = _stamp_day(nepse) if nepse else None
    if not day:
        return None
    return day, _f(nepse.get("previousClose")), _f(nepse.get("currentValue"))


def _live():
    """(day, {sym: (price, prev)}, index_prev, index_now, as_of) straight from NEPSE via
    our NEPSE-API, or None. During the session /LiveMarket; after the close NEPSE empties
    that list, so /PriceVolume (every traded stock's final price + previous close).
    The day and time come from NEPSE's index stamp. The index and market requests run
    in parallel and the market answer is cached briefly (shared by every page)."""
    from concurrent.futures import ThreadPoolExecutor

    ck = "nepseapi_raw:market"
    market = cache.get(ck)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_idx = pool.submit(_indices)
        f_mkt = None
        if market is None:
            from core_analysis.services.live_floorsheet import market_open
            # After the close NEPSE empties /LiveMarket: go straight to /PriceVolume.
            first = "LiveMarket" if market_open() else "PriceVolume"
            f_mkt = pool.submit(_get, f"{_api()}/{first}")
        indices = f_idx.result()
        if f_mkt is not None:
            try:
                market = f_mkt.result()
                if not market and first == "LiveMarket":
                    market = _get(f"{_api()}/PriceVolume")
            except (requests.RequestException, ValueError):
                market = None
            cache.set(ck, market or [], _raw_ttl() if market else 30)
    nepse = _nepse_row(indices)
    if not market or not nepse:
        return None
    day = _stamp_day(nepse)
    if not day:
        return None
    stamp = str(nepse.get("generatedTime") or "")
    prices = {r["symbol"]: (_f(r.get("lastTradedPrice")), _f(r.get("previousClose"))) for r in market}
    return day, prices, _f(nepse.get("previousClose")), _f(nepse.get("currentValue")), stamp[11:19]


def _eod(day=None):
    from core_analysis.models import NepseDailyStockPrice as P, NepseMarketIndex as I
    day = day or P.objects.aggregate(d=Max("business_date"))["d"]
    if not day:
        return None
    prices = {s: (_f(c), _f(p)) for s, c, p in
              P.objects.filter(business_date=day).values_list("symbol", "close_price", "previous_close")}
    idx = I.objects.filter(business_date=day, sector_name="NEPSE INDEX").first()
    if idx:
        close = _f(idx.close_index)
        return day, prices, close - _f(idx.absolute_change), close, None
    # The index feed often lands after the prices. The divisor only needs the
    # previous close, so the day's points can be computed now; the official
    # comparison (check) fills in once the index arrives.
    prev = (I.objects.filter(sector_name="NEPSE INDEX", business_date__lt=day)
            .order_by("-business_date").values_list("close_index", flat=True).first())
    return (day, prices, _f(prev), None, None) if prev else None


def _settled_day():
    """Newest day with both the official prices and the official NEPSE index (the index
    feed often lands later than the prices)."""
    from core_analysis.models import NepseDailyStockPrice as P, NepseMarketIndex as I
    last_px = P.objects.aggregate(d=Max("business_date"))["d"]
    if not last_px:
        return None
    return (I.objects.filter(sector_name="NEPSE INDEX", business_date__lte=last_px)
            .aggregate(d=Max("business_date"))["d"])


def compute(day, prices, index_prev, index_now, as_of=None, live=False):
    """Pure calculation (also used by the tests)."""
    uni = _universe()
    if len(uni) < MIN_STOCKS or not index_prev:          # share counts not synced yet
        return None
    last = _last_closes(day)
    mcap_prev, rows = 0.0, []
    for sym, u in uni.items():
        px, prev = prices.get(sym, (None, None))
        prev = prev or last.get(sym)
        if not prev:
            continue
        mcap_prev += u["listed_shares"] * prev
        if px and px != prev:
            rows.append({"symbol": sym, "name": u["security_name"], "sector": u["sector"],
                         "ltp": px, "prev": prev, "pct": round(100.0 * (px / prev - 1), 2),
                         "_d": u["listed_shares"] * (px - prev)})
    if not mcap_prev:
        return None
    divisor = mcap_prev / index_prev
    sectors, total = {}, 0.0
    for r in rows:
        r["points"] = round(r.pop("_d") / divisor, 4)
        total += r["points"]
        sectors[r["sector"]] = sectors.get(r["sector"], 0.0) + r["points"]
    rows.sort(key=lambda r: -r["points"])
    pos = [r for r in rows if r["points"] > 0]
    neg = sorted((r for r in rows if r["points"] < 0), key=lambda r: r["points"])
    sec = [{"sector": k, "points": round(v, 2)} for k, v in sectors.items() if round(v, 2)]
    official_change = round(index_now - index_prev, 2) if index_now else None
    flat = sum(1 for s, (px, prev) in prices.items() if s in uni and px and prev and px == prev)
    return {
        "source": "own", "date": day.isoformat(), "as_of": as_of, "live": live,
        "index": {
            "value": round(index_prev + total, 2) if not index_now else index_now,
            "change": official_change if official_change is not None else round(total, 2),
            "pct": round(100.0 * (index_now / index_prev - 1), 2) if index_now else None,
            "prev_close": round(index_prev, 2),
            "positive_scripts": len(pos), "negative_scripts": len(neg), "flat_scripts": flat,
        },
        "positive": [_slim(r) for r in pos[:TOP_N]],
        "negative": [_slim(r) for r in neg[:TOP_N]],
        "sectors": {"positive": sorted((s for s in sec if s["points"] > 0), key=lambda s: -s["points"]),
                    "negative": sorted((s for s in sec if s["points"] < 0), key=lambda s: s["points"])},
        "all": [dict(_slim(r), name=r["name"], sector=r["sector"], prev=r["prev"]) for r in rows],
        "check": {"computed_change": round(total, 2), "official_change": official_change,
                  "gap": round(total - official_change, 2) if official_change is not None else None,
                  "stocks": len(uni)},
    }


def _slim(r):
    return {"symbol": r["symbol"], "points": round(r["points"], 2), "ltp": r["ltp"], "pct": r["pct"]}


def contributors(day=None):
    """Today's contributors (live while the market is open, else the latest close)."""
    from core_analysis.services.live_floorsheet import market_open

    if day is None:
        hit = cache.get(CACHE_KEY)
        if hit is not None:
            return hit or None
    try:
        out = None
        live = day is None and market_open()
        if live:
            got = _live()
            if got:
                out = compute(*got, live=True)
        # While the market is open, yesterday's close would read as today's move:
        # without live prices (NEPSE-API not reachable, e.g. from the Docker
        # container) return nothing so the caller falls back to the contributors page.
        if out is None and not live and day is None:
            # After the close: NEPSE's own final prices and index via NEPSE-API (no
            # dependence on the office price feed), unless the database already holds
            # a newer settled day. The database is the fallback (and what Docker uses).
            got = _live()
            if got and got[0] >= (_settled_day() or got[0]):
                out = compute(*got)
        if out is None and not live:
            got = _eod(day)
            if got:
                out = compute(*got)
    except Exception:                                   # never break the dashboard
        logger.exception("own index contributors failed")
        out = None
    if day is None:
        # Live and "not ready" answers expire quickly; a settled close can stay longer.
        cache.set(CACHE_KEY, out or {}, TTL_EOD if out and not out.get("live") else TTL_LIVE)
    return out
