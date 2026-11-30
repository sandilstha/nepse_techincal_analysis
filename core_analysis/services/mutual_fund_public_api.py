"""Mutual-fund holdings & profiles from the PUBLIC funda.aurasrp.com.np feed.

Replaces the internal 192.168.1.39/.35 feed (services/mutual_fund_api), which
needed a session login, was rate-limited, and kept moving IP. This source is
public HTTPS, needs no credentials, and exposes richer data:

  * GET  /api/mutual-funds            -> list of 43 funds (NAV, AUM, units, ...)
  * GET  /api/mutual-funds/<SYMBOL>   -> one fund's detail, including:
      - all_holdings          : current per-script holdings
      - holdings_monthly       : per-script holdings for the last ~3 BS months
      - statementnav           : NAV / balance-sheet statements
      - buy_sell_tracker       : month-on-month share change per script

We map ``holdings_monthly`` into the existing tables so the MF desk and the
"Holding Changes" tab keep working unchanged. Only ~3 months are exposed per
call, so we UPSERT: new months (e.g. Shrawan 2083) are added and the recent
ones refreshed, while the 14 months already synced from the old feed stay put.

Field mapping (holdings_monthly rows -> MutualFundHolding):
    symbol        -> script
    company       -> company_name
    sector        -> sector (short code, e.g. "CB"; the desk re-resolves it)
    qty           -> kitta
    amount        -> market_value        (== current_market_value)
    port_weight   -> weight_percent       (fraction, so x100)
Month label ("Ashad 2083") is canonicalised, so it MERGES with the existing
"Ashadh 2083" rather than creating a duplicate period.
"""
import logging
import os
from datetime import date
from decimal import Decimal, InvalidOperation

import requests
from django.db import transaction

from core_analysis.models import (MutualFundHolding, MutualFundPortfolio,
                                   MutualFundProfile)
from core_analysis.services.mutual_fund_portfolio import canonical_period

logger = logging.getLogger(__name__)

BASE = os.environ.get(
    "NEPSE_MF_API_BASE", "https://funda.aurasrp.com.np/api/mutual-funds"
).rstrip("/")
TIMEOUT = 30
SOURCE = "funda.aurasrp.com.np"
HUNDRED = Decimal("100")


class FeedError(RuntimeError):
    """Raised on any transport/shape problem so callers can report it cleanly."""


def _num(value):
    if value in (None, "", "-"):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _parse_date(value):
    if not value:
        return None
    try:
        y, m, d = str(value)[:10].split("-")
        return date(int(y), int(m), int(d))
    except (ValueError, TypeError):
        return None


def _get(url):
    try:
        resp = requests.get(url, timeout=TIMEOUT, headers={"Accept": "application/json"})
    except requests.RequestException as exc:
        raise FeedError(f"Could not reach {url}: {exc}")
    if resp.status_code != 200:
        raise FeedError(f"{url} -> HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError:
        raise FeedError(f"{url} did not return JSON")


def fund_list():
    data = _get(BASE)
    if isinstance(data, dict):
        return data.get("results", []) or []
    return data if isinstance(data, list) else []


def fund_detail(symbol):
    return _get(f"{BASE}/{symbol}")


def _month_labels(holdings_monthly):
    """{by_month key -> human month label}, e.g. {'2083-04': 'Shrawan 2083'}."""
    out = {}
    for m in (holdings_monthly.get("months") or []):
        key = m.get("month_bs") or m.get("period_ad")
        if key is not None:
            out[str(key)] = m.get("month_label") or str(key)
    return out


def _store_profile(fund, detail):
    symbol = (fund.get("symbol") or "").strip().upper()
    if not symbol:
        return
    MutualFundProfile.objects.update_or_create(
        symbol=symbol,
        defaults={
            "fund_name": (fund.get("full_name") or "").strip()[:255],
            "fund_size": _num(fund.get("aum")),
            "maturity_period": str(fund.get("maturity") or "")[:64],
            "daily_nav": _num(fund.get("nav_per_unit")),
            "daily_nav_date": _parse_date(fund.get("nav_date")),
            "monthly_nav": _num(fund.get("nav_per_unit")),
        },
    )


@transaction.atomic
def _store_fund_months(symbol, fund_name, detail):
    """Upsert every month in this fund's holdings_monthly. Returns the list of
    canonical periods written."""
    hm = detail.get("holdings_monthly") or {}
    by_month = hm.get("by_month") or {}
    labels = _month_labels(hm)

    written = []
    for key, rows in by_month.items():
        period = canonical_period(labels.get(str(key), str(key)))
        if not period:
            # Unrecognised month -> refuse rather than invent a period.
            logger.warning("MF feed: skipped unrecognised month %r for %s", key, symbol)
            continue

        equity = Decimal("0")
        seen = {}
        for row in (rows or []):
            script = (row.get("symbol") or "").strip().upper()
            if not script:
                continue
            amount = _num(row.get("amount"))
            if amount:
                equity += amount
            weight = _num(row.get("port_weight"))
            seen[script] = {          # last row for a script wins (dedup)
                "script": script,
                "company_name": str(row.get("company") or "")[:255],
                "sector": str(row.get("sector") or "")[:80],
                "kitta": _num(row.get("qty")),
                "market_value": amount,
                "weight_percent": (weight * HUNDRED) if weight is not None else None,
            }

        pf, _ = MutualFundPortfolio.objects.update_or_create(
            symbol=symbol, period=period,
            defaults={"fund_name": (fund_name or "").strip()[:255],
                      "equity_value": equity, "source_name": SOURCE},
        )
        pf.holdings.all().delete()
        if seen:
            MutualFundHolding.objects.bulk_create(
                [MutualFundHolding(portfolio=pf, **h) for h in seen.values()])
        written.append(period)
    return written


def sync(only_symbols=None):
    """Pull the public feed into the local MF tables.

    ``only_symbols`` (an iterable of tickers) restricts the pull, mainly for
    tests / spot refreshes. Returns a stats dict for the caller to surface.
    """
    only = {s.strip().upper() for s in only_symbols} if only_symbols else None
    funds = fund_list()
    if not funds:
        raise FeedError("Fund list was empty.")

    stats = {"funds": 0, "fund_months": 0, "periods": set(),
             "holdings": 0, "errors": []}
    for fund in funds:
        symbol = (fund.get("symbol") or "").strip().upper()
        if not symbol or (only and symbol not in only):
            continue
        try:
            detail = fund_detail(symbol)
        except FeedError as exc:
            logger.warning("MF feed: %s detail failed: %s", symbol, exc)
            stats["errors"].append(f"{symbol}: {exc}")
            continue
        _store_profile(fund, detail)
        written = _store_fund_months(symbol, fund.get("full_name"), detail)
        stats["funds"] += 1
        stats["fund_months"] += len(written)
        stats["periods"].update(written)

    stats["holdings"] = MutualFundHolding.objects.filter(
        portfolio__period__in=stats["periods"]).count() if stats["periods"] else 0
    stats["periods"] = sorted(stats["periods"])
    return stats
