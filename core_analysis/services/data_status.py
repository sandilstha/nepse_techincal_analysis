"""Data freshness strip for the Raw Inventory Manager.

One row per feed: the newest day we hold and whether that is current. The
reference point is the newest price day — every other daily feed should reach
the same day, so a feed that lags it is flagged. Prices themselves are judged
against today's calendar date, with slack for weekends and holidays.

The strip is read-only and uncached: eight MAX() lookups on indexed date
columns, so it is always true the moment a sync redirects back to the page.
"""

from datetime import date

from django.db import DatabaseError
from django.db.models import Max

from core_analysis.models import (
    FundaFundamentalSnapshot,
    MarketDepthSnapshot,
    MutualFundNav,
    NepseDailyStockPrice,
    NepseFloorsheet,
    NepseMarketCapDaily,
    NepseMarketIndex,
    AdjustedPrice,
)

# Prices older than this many calendar days are stale — long enough to cover a
# weekend plus a festival closure, short enough to catch a dead feed.
PRICE_STALE_DAYS = 5
# A daily feed may legitimately trail prices by this many days (a sync that
# ran before the feed caught up); beyond it the feed is behind.
LAG_WARN_DAYS = 2


def _max(model, field="business_date", **flt):
    # Some of these tables are unmanaged (floorsheet_raw, the funda tables) and
    # exist only on the live DB. A glance strip must never take the Workbench
    # down with it, so a missing table reads as "no data".
    try:
        return model.objects.filter(**flt).aggregate(m=Max(field))["m"]
    except DatabaseError:
        return None


def _state(latest, ref, warn_days, ok_days=0):
    """'ok' | 'warn' | 'stale' | 'none', plus a short human note.

    A lag up to ``ok_days`` is the feed's normal cadence; up to ``warn_days``
    it is worth a look; beyond that the feed is behind.
    """
    if latest is None:
        return "none", "no data"
    lag = (ref - latest).days
    if lag <= 0:
        return "ok", "current"
    days = f"{lag} day{'s' if lag != 1 else ''}"
    if lag <= ok_days:
        return "ok", f"{days} ago"
    if lag <= warn_days:
        return "warn", f"{days} behind"
    return "stale", f"{days} behind"


def _row(label, latest, ref, warn_days, hint="", ok_days=0):
    state, note = _state(latest, ref, warn_days, ok_days)
    return {"label": label, "latest": latest, "state": state, "note": note, "hint": hint}


def _price_row(latest, today):
    """Prices are judged against the calendar, not another feed: yesterday's
    close is the normal state (today's lands after 15:00), and a weekend or
    festival gap is fine up to PRICE_STALE_DAYS."""
    hint = "Daily OHLC from the NEPSE relay. Everything else keys off this day."
    if latest is None:
        return {"label": "Prices", "latest": None, "state": "none", "note": "no data", "hint": hint}
    lag = (today - latest).days
    if lag <= 1:
        state, note = "ok", "current"
    elif lag <= PRICE_STALE_DAYS:
        state, note = "ok", f"{lag} days ago"
    else:
        state, note = "stale", f"{lag} days behind"
    return {"label": "Prices", "latest": latest, "state": state, "note": note, "hint": hint}


def build(today=None):
    today = today or date.today()
    price = _max(NepseDailyStockPrice)
    # Without any prices the daily feeds have nothing to be measured against;
    # fall back to today so they still render, all as stale.
    ref = price or today

    rows = [
        _price_row(price, today),
        _row("Indices", _max(NepseMarketIndex), ref, LAG_WARN_DAYS,
             "Rides along with Sync Price when scope includes indices."),
        _row("Floorsheet", _max(NepseFloorsheet), ref, LAG_WARN_DAYS,
             "Trade-level broker rows. Feeds the Floorsheet desk."),
        _row("Market cap", _max(NepseMarketCapDaily), ref, LAG_WARN_DAYS,
             "Whole-market totals. Pulled by the 15:15 close sync; button under Maintenance."),
        _row("Adjusted prices", _max(AdjustedPrice), ref, LAG_WARN_DAYS,
             "Bonus/rights-adjusted series the desks run on. Built here after every 15:15 sync "
             "(build_adjusted_prices)."),
        _row("Market depth", _max(MarketDepthSnapshot), ref, LAG_WARN_DAYS,
             "TMS top-5 book captures. Button under Maintenance."),
    ]

    # Funds publish NAV weekly, so a week's lag is normal and a month is
    # the point to run the scrape again.
    nav = _max(MutualFundNav, "nav_daily_date") or _max(MutualFundNav, "nav_weekly_date")
    rows.append(_row("Fund NAV", nav, today, 31,
                     "Scraped from ShareSansar. Weekly is normal; run Sync Fund NAV monthly.",
                     ok_days=10))

    # Fundamentals are quarterly: show the newest period and how many
    # companies are on it rather than a date lag.
    newest = _max(FundaFundamentalSnapshot, "latest_period")
    on_it = FundaFundamentalSnapshot.objects.filter(latest_period=newest).count() if newest else 0
    total = FundaFundamentalSnapshot.objects.count()
    rows.append({
        "label": "Fundamentals", "latest": None,
        "state": "ok" if newest else "none",
        "note": f"{newest} — {on_it}/{total} companies" if newest else "no data",
        "hint": "Newest quarter synced on any company. Use Fundamentals Sync below.",
    })

    worst = "ok"
    for r in rows:
        if r["state"] == "stale" or (r["state"] == "none" and worst != "stale"):
            worst = "stale" if r["state"] == "stale" else worst
        if r["state"] == "warn" and worst == "ok":
            worst = "warn"
    return {"rows": rows, "price_date": price, "worst": worst, "today": today}

