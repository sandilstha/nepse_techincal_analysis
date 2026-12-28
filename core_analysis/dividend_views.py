"""Proposed dividends page (/dividends/).

Every board-proposed dividend scraped from ShareSansar (services/proposed_dividend,
refreshed after each daily price sync), priced at the latest close so the cash
yield is current. Filtering and sorting happen in the browser; the table is
limited to the newest YEARS_SHOWN fiscal years (about 1,000 rows).

/dividends/expected/ estimates the commercial banks' dividends from their
distributable profit (services/expected_dividend).
"""
from __future__ import annotations

import os
from datetime import timedelta

from django.contrib.staticfiles import finders
from django.db.models import Max
from django.shortcuts import render
from django.utils import timezone

from .models import CompanyProfile, NepseDailyStockPrice, ProposedDividend
from .services import expected_dividend
from .services.morningstar import _par_value

SOON_DAYS = 7          # book closes within this many days are flagged "soon"
YEARS_SHOWN = 5        # fiscal years sent to the page
PRICED_YEARS = 2       # older dividends say nothing about today's price
MF_PAR = 10.0          # mutual fund units are issued at Rs 10, not Rs 100


def _asset_version():
    paths = (finders.find(f"core_analysis/{p}") for p in ("js/dividends.js", "css/dividends.css"))
    return max((int(os.path.getmtime(p)) for p in paths if p), default=1)


def _f(v):
    return float(v) if v is not None else None


def _latest_closes():
    """{symbol: close} at each symbol's newest close within 30 days of the last session."""
    last = NepseDailyStockPrice.objects.aggregate(d=Max("business_date"))["d"]
    if not last:
        return {}, None
    out = {}
    for sym, px in (NepseDailyStockPrice.objects
                    .filter(business_date__gte=last - timedelta(days=30), close_price__gt=0)
                    .order_by("business_date")
                    .values_list("symbol", "close_price")):
        out[sym] = float(px)          # ordered oldest first, so the newest wins
    return out, last


def dividend_rows(today=None):
    """One dict per announcement, newest first, with price, yield and book-close status."""
    today = today or timezone.localdate()
    closes, as_of = _latest_closes()
    sectors = dict(CompanyProfile.objects.values_list("symbol", "sector_name"))
    years = sorted(set(ProposedDividend.objects.values_list("fiscal_year", flat=True)), reverse=True)
    current = set(years[:PRICED_YEARS])
    rows = []
    for d in ProposedDividend.objects.filter(fiscal_year__in=years[:YEARS_SHOWN]).order_by("-announcement_date", "symbol"):
        bonus, cash, total = _f(d.bonus_percent) or 0.0, _f(d.cash_percent) or 0.0, _f(d.total_percent) or 0.0
        price = closes.get(d.symbol) or _f(d.ltp)
        sector = sectors.get(d.symbol) or ""
        par = MF_PAR if sector == "Mutual Fund" else _par_value(d.symbol)
        cash_rs = cash / 100 * par
        priced = price if d.fiscal_year in current else None
        if d.bookclose_date and d.bookclose_date >= today:
            days = (d.bookclose_date - today).days
            status = "soon" if days <= SOON_DAYS else "upcoming"
        elif d.bookclose_date or d.bookclose_status == "Closed" or d.fiscal_year not in current:
            days, status = None, "closed"
        else:
            days, status = None, "awaiting"
        rows.append({
            "symbol": d.symbol,
            "name": d.company_name,
            "sector": sector,
            "fy": d.fiscal_year,
            "bonus": round(bonus, 2),
            "cash": round(cash, 2),
            "total": round(total, 2),
            "kind": "both" if bonus and cash else "bonus" if bonus else "cash" if cash else "none",
            "par": par,
            "cash_rs": round(cash_rs, 2),
            "price": round(price, 2) if price else None,
            "cash_yield": round(cash_rs / priced * 100, 2) if priced else None,
            "ex_bonus": round(priced / (1 + bonus / 100), 2) if priced and bonus else None,
            "announced": d.announcement_date.isoformat() if d.announcement_date else "",
            "bookclose": d.bookclose_date.isoformat() if d.bookclose_date else "",
            "days": days,
            "status": status,
            "distributed": d.distribution_date.isoformat() if d.distribution_date else "",
            "bonus_listed": d.bonus_listing_date.isoformat() if d.bonus_listing_date else "",
        })
    return rows, as_of


def proposed_dividends_view(request):
    rows, as_of = dividend_rows()
    years = sorted({r["fy"] for r in rows}, reverse=True)
    synced = ProposedDividend.objects.aggregate(m=Max("synced_at"))["m"]
    return render(request, "core_analysis/dividends.html", {
        "rows": rows,
        "years": years,
        "sectors": sorted({r["sector"] for r in rows if r["sector"]}),
        "price_as_of": as_of,
        "synced_at": synced,
        "soon_days": SOON_DAYS,
        "asset_version": _asset_version(),
    })


def expected_dividends_view(request):
    closes, as_of = _latest_closes()
    return render(request, "core_analysis/expected_dividends.html", {
        "d": expected_dividend.report(closes=closes),
        "price_as_of": as_of,
        "asset_version": _asset_version(),
    })
