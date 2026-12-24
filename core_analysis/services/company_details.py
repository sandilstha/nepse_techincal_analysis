"""NEPSE code, trading flag and listing date for every company, from the Hathway Stock companies page.

    https://analytics.hathwaystock.com.np/companies/

One server-rendered table (#companiesTable, ~934 rows incl. delisted): NEPSE Code, Script / Ticker,
Company Name, Sector, Trading? (Yes/No), Status, Listing Date, Actions. Our nepse_company_profiles
list (sync_and_calculate) already matches it for name / sector / status, so this sync only fills the
three extra columns on existing rows, and adds companies we do not have yet.

NEPSE code check: the page agrees with the security_id in our official daily-price feed for all
traded stocks but one (RSML: page 9206, feed 9306), so the feed's id wins where we have one.
Placeholder codes like "0001_no_listed" are stored as NULL.
"""
from __future__ import annotations

import html as _html
import re
from datetime import date

import requests
from django.db import transaction
from django.utils import timezone

URL = "https://analytics.hathwaystock.com.np/companies/"
HEADERS = {"User-Agent": "Mozilla/5.0 (NEPSE analytics desk; company details sync)"}
COLUMNS = ["NEPSE Code", "Script / Ticker", "Company Name", "Sector", "Trading?", "Status",
           "Listing Date", "Actions"]


def _cells(row_html: str) -> list[str]:
    return [re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", "", c))).strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.S)]


def parse_companies(page: str) -> list[dict]:
    """Rows of #companiesTable. Raises ValueError if the table or its columns changed."""
    m = re.search(r'<table[^>]*id="companiesTable".*?</table>', page, re.S)
    if not m:
        raise ValueError("companies table not found - the page layout changed")
    table = m.group(0)
    head = _cells(re.search(r"<thead.*?</thead>", table, re.S).group(0))
    if head != COLUMNS:
        raise ValueError(f"companies table columns changed: {head}")
    body = re.search(r"<tbody.*?</tbody>", table, re.S).group(0)
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.S):
        c = _cells(row)
        if len(c) < 7 or not c[1]:
            continue
        try:
            listed = date.fromisoformat(c[6])
        except ValueError:
            listed = None
        trading = {"yes": True, "no": False}.get(c[4].lower())
        out.append({
            "symbol": c[1], "nepse_code": int(c[0]) if c[0].isdigit() else None,
            "name": c[2], "sector": c[3] or None, "is_trading": trading,
            "status": c[5] or "Active", "listing_date": listed,
        })
    if not out:
        raise ValueError("companies table is empty")
    return out


def fetch(timeout: int = 60) -> str:
    r = requests.get(URL, headers=HEADERS, timeout=timeout)
    r.raise_for_status()
    return r.text


def _feed_security_ids() -> dict:
    """symbol (upper) -> security_id from the newest daily-price row of each symbol."""
    from django.db.models import Max
    from core_analysis.models import NepseDailyStockPrice

    last = NepseDailyStockPrice.objects.aggregate(d=Max("business_date"))["d"]
    if not last:
        return {}
    ids = {}
    for sym, sid in (NepseDailyStockPrice.objects.filter(business_date=last)
                     .values_list("symbol", "security_id")):
        try:
            ids[sym.upper()] = int(sid)
        except (TypeError, ValueError):
            pass
    return ids


def sync(page: str | None = None, log=print) -> dict:
    """Fill nepse_code / is_trading / listing_date. Name, sector and status of existing rows are
    left to sync_and_calculate; companies missing from our table are created from the page."""
    from core_analysis.models import CompanyProfile

    rows = parse_companies(page if page is not None else fetch())
    feed = _feed_security_ids()
    ours = {s.upper(): s for s in CompanyProfile.objects.values_list("symbol", flat=True)}
    now = timezone.now()
    updated = created = code_fixed = 0
    mismatches = []
    with transaction.atomic():
        for r in rows:
            code = r["nepse_code"]
            fid = feed.get(r["symbol"].upper())
            if fid is not None and fid != code:
                if code is not None:
                    mismatches.append(f"{r['symbol']} page {code} -> feed {fid}")
                code, code_fixed = fid, code_fixed + 1
            extra = {"nepse_code": code, "is_trading": r["is_trading"],
                     "listing_date": r["listing_date"], "details_synced_at": now}
            key = ours.get(r["symbol"].upper())
            if key:
                CompanyProfile.objects.filter(symbol=key).update(**extra)
                updated += 1
            else:
                CompanyProfile.objects.create(symbol=r["symbol"].upper(), security_name=r["name"] or r["symbol"],
                                              sector_name=r["sector"], status=r["status"], **extra)
                ours[r["symbol"].upper()] = r["symbol"].upper()
                created += 1
    log(f"company details: {len(rows)} on page, {updated} updated, {created} new")
    if mismatches:
        log("NEPSE code differs from the official feed (feed used): " + "; ".join(mismatches))
    return {"rows": len(rows), "updated": updated, "created": created, "mismatches": mismatches}
