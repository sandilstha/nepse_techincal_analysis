"""Promoter / MF lock-in periods, synced from the public Hathway Stock analytics page.

    https://analytics.hathwaystock.com.np/companies/lock-ins/

The page is one server-rendered table (no login, robots.txt allows it), one row per listed
company: listing date, LTP, shares outstanding / floated, promoter shares, promoter lock-in
end, locked shares and MF & others lock-in end. Dates look like "2026-02-25 (2082-11-13)"
(AD + BS); very old ones have the AD part only. "-" means none, and "Locked Share" is "-1"
when unknown. One request per sync — lock-ins change rarely, so weekly is plenty.

Used by the daily checklist (check 8, "No lock-in"): a promoter lock-in ending within 90 days
means a large block of shares may soon be sellable.
"""
from __future__ import annotations

import html as _html
import re
from datetime import date, timedelta

import requests
from django.db import transaction

URL = "https://analytics.hathwaystock.com.np/companies/lock-ins/"
HEADERS = {"User-Agent": "Mozilla/5.0 (NEPSE analytics desk; weekly lock-in sync)"}
COLUMNS = ["Symbol", "Listed In NEPSE", "LTP", "Share Outstanding", "Shares Floated",
           "Promoter Shares", "Promoter Lock-In Till", "Locked Share", "MF & Others Lock-In Till"]
_DATE = re.compile(r"^(\d{4}-\d\d-\d\d)(?:\s*\((\d{4}-\d\d-\d\d)\))?$")


def _cells(row_html: str) -> list[str]:
    return [_html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.S)]


def _date(s: str):
    """'2026-02-25 (2082-11-13)' -> (date(2026, 2, 25), '2082-11-13'); '-' -> (None, '')."""
    m = _DATE.match(s or "")
    if not m:
        return None, ""
    return date.fromisoformat(m.group(1)), m.group(2) or ""


def _int(s: str):
    s = (s or "").replace(",", "").strip()
    if not s or s == "-":
        return None
    try:
        v = int(float(s))
    except ValueError:
        return None
    return v if v >= 0 else None          # "-1" = unknown


def _float(s: str):
    s = (s or "").replace(",", "").strip()
    try:
        return float(s) if s and s != "-" else None
    except ValueError:
        return None


def parse_lockins(page: str) -> list[dict]:
    """Rows of the #lockInTable. Raises ValueError if the table or its columns changed."""
    m = re.search(r'<table[^>]*id="lockInTable".*?</table>', page, re.S)
    if not m:
        raise ValueError("lock-in table not found - the page layout changed")
    table = m.group(0)
    head = _cells(re.search(r"<thead.*?</thead>", table, re.S).group(0))
    if head != COLUMNS:
        raise ValueError(f"lock-in table columns changed: {head}")
    body = re.search(r"<tbody.*?</tbody>", table, re.S).group(0)
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.S):
        c = _cells(row)
        if len(c) != len(COLUMNS) or not c[0]:
            continue
        listed, listed_bs = _date(c[1])
        prom, prom_bs = _date(c[6])
        mf, mf_bs = _date(c[8])
        out.append({
            "symbol": c[0].upper(), "listed_date": listed, "listed_date_bs": listed_bs,
            "ltp": _float(c[2]), "shares_outstanding": _int(c[3]), "shares_floated": _int(c[4]),
            "promoter_shares": _int(c[5]), "promoter_lockin_till": prom, "promoter_lockin_till_bs": prom_bs,
            "locked_shares": _int(c[7]), "mf_lockin_till": mf, "mf_lockin_till_bs": mf_bs,
        })
    if not out:
        raise ValueError("lock-in table is empty")
    return out


def fetch(timeout: int = 30) -> str:
    r = requests.get(URL, headers=HEADERS, timeout=timeout)
    r.raise_for_status()
    return r.text


def sync(page: str | None = None, log=print) -> dict:
    """Fetch + upsert every row. Symbols no longer on the page are kept (not deleted)."""
    from core_analysis.models import PromoterLockIn

    rows = parse_lockins(page if page is not None else fetch())
    existing = set(PromoterLockIn.objects.values_list("symbol", flat=True))
    with transaction.atomic():
        for r in rows:
            PromoterLockIn.objects.update_or_create(symbol=r["symbol"], defaults=r)
    new = len({r["symbol"] for r in rows} - existing)
    log(f"lock-ins: {len(rows)} companies stored ({new} new)")
    return {"rows": len(rows), "new": new}


def upcoming(days: int = 90, today: date | None = None, kind: str = "promoter") -> list[dict]:
    """Lock-ins ending between today and today + days, soonest first.

    kind = "promoter" or "mf". Each row adds days_left and, for promoters, the locked share
    count as % of shares outstanding (how big the possible supply is)."""
    from core_analysis.models import PromoterLockIn

    today = today or date.today()
    field = "promoter_lockin_till" if kind == "promoter" else "mf_lockin_till"
    qs = (PromoterLockIn.objects
          .filter(**{f"{field}__gte": today, f"{field}__lte": today + timedelta(days=days)})
          .order_by(field))
    out = []
    for o in qs:
        end = getattr(o, field)
        locked = o.locked_shares or o.promoter_shares
        out.append({
            "symbol": o.symbol, "ends": end, "ends_bs": getattr(o, f"{field}_bs"),
            "days_left": (end - today).days, "locked_shares": locked,
            "locked_pct": round(100 * locked / o.shares_outstanding, 1)
            if locked and o.shares_outstanding else None,
        })
    return out


def lockin_expiring(symbol: str, days: int = 90, today: date | None = None) -> bool:
    """Checklist helper: True if this symbol's promoter lock-in ends within `days`."""
    from core_analysis.models import PromoterLockIn

    today = today or date.today()
    end = (PromoterLockIn.objects.filter(symbol=symbol.upper())
           .values_list("promoter_lockin_till", flat=True).first())
    return bool(end and today <= end <= today + timedelta(days=days))
