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
    amount        -> book_value          (published cost, NOT market value)
    current_market_value -> market_value (falls back to amount if absent)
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


def _nav_period(nav_date, holdings_monthly):
    """Nepali month label for a NAV date, from the feed's own month calendar.

    ``holdings_monthly.months`` pairs each BS month with its month-end AD date
    (Kartik 2083 -> 2026-11-16), so the NAV's period is the month whose end is
    the newest one on or before the NAV date. No AD->BS conversion is guessed.
    """
    if not nav_date:
        return ""
    best = None
    for m in (holdings_monthly or {}).get("months") or []:
        end = _parse_date(m.get("period_ad"))
        if end and end <= nav_date and (best is None or end > best[0]):
            best = (end, m.get("month_label"))
    if best is None:
        return ""
    return canonical_period(best[1]) or ""


def _store_profile(fund, detail):
    symbol = (fund.get("symbol") or "").strip().upper()
    if not symbol:
        return
    nav_date = _parse_date(fund.get("nav_date"))
    MutualFundProfile.objects.update_or_create(
        symbol=symbol,
        defaults={
            "fund_name": (fund.get("full_name") or "").strip()[:255],
            "fund_size": _num(fund.get("aum")),
            "maturity_period": str(fund.get("maturity") or "")[:64],
            "daily_nav": _num(fund.get("nav_per_unit")),
            "daily_nav_date": nav_date,
            "monthly_nav": _num(fund.get("nav_per_unit")),
            # Previously never written, so the old feed's "Ashadh 2083" stayed
            # on rows whose NAV is dated Kartik.
            "monthly_nav_period": _nav_period(
                nav_date, (detail or {}).get("holdings_monthly"))[:32],
        },
    )


def _backfill_missing_profiles(feed_symbols):
    """Profiles for listed funds the feed does not carry, from the NAV table.

    The public feed has omitted trading schemes (MNMF2, NICEF), which then had
    no profile at all. ShareSansar's NAV feed does carry them, so a minimal
    profile is built from its newest reading. Only funds that traded in the
    last 30 days and are not matured qualify; feed-sourced rows are never
    touched. Returns the symbols written.
    """
    from datetime import timedelta

    from django.db.models import Max

    from core_analysis.models import MutualFundNav, NepseDailyStockPrice

    latest = {}
    for row in MutualFundNav.objects.order_by("symbol", "-synced_at", "-id"):
        latest.setdefault(row.symbol, row)
    candidates = [s for s, r in latest.items()
                  if s not in feed_symbols and r.fund_type != "1"]
    if not candidates:
        return []
    cutoff = date.today() - timedelta(days=30)
    traded = {r["symbol"] for r in NepseDailyStockPrice.objects
              .filter(symbol__in=candidates).values("symbol")
              .annotate(last=Max("business_date")) if r["last"] >= cutoff}

    written = []
    for symbol in sorted(traded):
        nav = latest[symbol]
        MutualFundProfile.objects.update_or_create(
            symbol=symbol,
            defaults={
                "fund_name": nav.fund_name[:255],
                # The feed's ``aum`` is in Rs thousands (C30MF 767,165 = Rs
                # 767m); ShareSansar's fund_size is in rupees. Scale to match.
                "fund_size": (nav.fund_size / 1000) if nav.fund_size is not None else None,
                "maturity_date": nav.maturity_date,
                "maturity_period": nav.maturity_period[:64],
                "daily_nav": nav.nav_daily or nav.nav_monthly,
                "daily_nav_date": nav.nav_daily_date,
                "monthly_nav": nav.nav_monthly,
                "monthly_nav_period": (canonical_period(nav.nav_period) or "")[:32],
            },
        )
        written.append(symbol)
    if written:
        logger.info("MF feed: profiles backfilled from NAV table: %s", written)
    return written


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
            # ``amount`` is the fund's published COST, not market value:
            # SAHAS 79,912 kitta -> amount 57,936,200 (Rs 725/kitta) against
            # current_market_value 58,191,918 (at LTP 728.2).
            cost = _num(row.get("amount"))
            market = _num(row.get("current_market_value"))
            if market is None:
                market = cost
            if market:
                equity += market
            weight = _num(row.get("port_weight"))
            seen[script] = {          # last row for a script wins (dedup)
                "script": script,
                "company_name": str(row.get("company") or "")[:255],
                "sector": str(row.get("sector") or "")[:80],
                "kitta": _num(row.get("qty")),
                "book_value": cost,
                "market_value": market,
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


# statementnav section headings that carry no figure of their own.
_STATEMENT_SKIP = {"StatementOfNav", "IncomeStatement"}


def _store_statements(symbol, detail):
    """Each month's published Balance Sheet + Income Statement lines.

    ``statementnav.data.format`` lists the lines in filing order; everything
    after its "INCOME STATEMENT" heading is IS, everything before is BS. The two
    fee lines appear in both statements under different columns (…Fee1 = BS
    accrual, …Fee2 = IS expense), which is why the column name, not the label,
    is the key. Figures are stored as filed (Rs '000), same as the old feed.

    The month comes from the feed's own calendar: a statement dated exactly on a
    month's end date belongs to that month. A date that matches no month end is
    skipped rather than guessed. Returns the periods written.
    """
    from core_analysis.models import MutualFundStatementItem

    data = ((detail or {}).get("statementnav") or {}).get("data") or {}
    layout = data.get("format") or []
    rows = data.get("statementnav") or []
    if not layout or not rows:
        return []

    month_of = {}
    for m in ((detail.get("holdings_monthly") or {}).get("months") or []):
        end = _parse_date(m.get("period_ad"))
        period = canonical_period(m.get("month_label") or "")
        if end and period:
            month_of[end] = period

    lines, fs = [], "BS"
    for item in layout:
        col = item.get("MySqlColumnName")
        if col == "IncomeStatement":
            fs = "IS"
        if not col or col in _STATEMENT_SKIP:
            continue
        lines.append((fs, col, (item.get("WorkSheetColumnName") or col).strip()))

    written = []
    for row in rows:
        nav_date = _parse_date(row.get("Date"))
        period = month_of.get(nav_date)
        if not period:
            continue
        items = [
            MutualFundStatementItem(
                symbol=symbol, period=period, fs_type=fs, item_name=name[:120],
                amount=_num(row.get(col)), nav_date=nav_date, position=i)
            for i, (fs, col, name) in enumerate(lines)
        ]
        with transaction.atomic():
            MutualFundStatementItem.objects.filter(
                symbol=symbol, period=period).delete()
            MutualFundStatementItem.objects.bulk_create(items, ignore_conflicts=True)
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

    stats = {"funds": 0, "fund_months": 0, "statement_months": 0, "periods": set(),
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
        stats["statement_months"] += len(_store_statements(symbol, detail))
        stats["funds"] += 1
        stats["fund_months"] += len(written)
        stats["periods"].update(written)

    if not only:
        feed_symbols = {(f.get("symbol") or "").strip().upper() for f in funds}
        stats["backfilled_profiles"] = _backfill_missing_profiles(feed_symbols)

    stats["holdings"] = MutualFundHolding.objects.filter(
        portfolio__period__in=stats["periods"]).count() if stats["periods"] else 0
    stats["periods"] = sorted(stats["periods"])
    return stats
