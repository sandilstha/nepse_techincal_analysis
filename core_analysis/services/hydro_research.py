"""Hydropower analyst database, synced from a published Google Sheet ("Core Database" tab).

One row per listed hydro company: review priority, risk tags, direct capacity (MW), project
stage, contracted energy (GWh/yr), credit rating (issuer rating, band, agency, date) and the
analyst's notes on projects, subsidiaries, construction progress, watchouts and promoters.

The sheet is published to the web, so its CSV export needs no login. Row 1 is blank, row 2
holds group titles ("ANALYST VIEW", "CREDIT RATING", ...) and row 3 the column headings; the
parser finds the heading row by its first cell "Symbol" and refuses to sync if the headings
change. A sync replaces the table: companies removed from the sheet are removed here too.
"""
from __future__ import annotations

import csv
import io
from datetime import date, datetime

import requests
from django.db import transaction

URL = ("https://docs.google.com/spreadsheets/d/e/2PACX-1vQUx2oWlqQWTe8CT9v01FdvpGizcaHMMDZiXJLsjx3pyLDCNCWvA4hHhN8PlQXzt7Ng9pwyNjozUSDF"
       "/pub?gid=483129440&single=true&output=csv")
HEADERS = {"User-Agent": "Mozilla/5.0 (NEPSE analytics desk; weekly hydro research sync)"}

# sheet heading -> (model field, kind)
COLUMNS = [
    ("Symbol", "symbol", "symbol"),
    ("Company", "company", "text"),
    ("Review Priority", "review_priority", "text"),
    ("Risk / Event Tags", "risk_tags", "text"),
    ("Direct Hydro Capacity (MW)", "capacity_mw", "num"),
    ("Project Stage", "project_stage", "text"),
    ("Contracted Energy (GWh/yr)", "contracted_gwh", "num"),
    ("Energy Basis", "energy_basis", "text"),
    ("MCAP per GWh (NPR m)", "mcap_per_gwh", "num"),
    ("MCAP per MW (NPR m)", "mcap_per_mw", "num"),
    ("Issuer Rating (latest)", "issuer_rating", "text"),
    ("Rating Band", "rating_band", "text"),
    ("Rating Agency", "rating_agency", "text"),
    ("Rating Date", "rating_date", "date"),
    ("Direct Projects & Status", "direct_projects", "text"),
    ("Investments / Subsidiaries / Associates", "investments", "text"),
    ("Construction / COD Progress (dated)", "construction_progress", "text"),
    ("Credit & Operational Watchouts", "watchouts", "text"),
    ("Promoters / Major Shareholders", "promoters", "text"),
]
HEADINGS = [c[0] for c in COLUMNS]


def _num(s: str):
    s = (s or "").replace(",", "").strip()
    try:
        return float(s) if s and s not in ("-", "—") else None
    except ValueError:
        return None


def _date(s: str):
    """'24-Jun-26' -> date(2026, 6, 24). Also accepts 2026-06-24 and 24-Jun-2026."""
    s = (s or "").strip()
    for fmt in ("%d-%b-%y", "%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def parse_sheet(text: str) -> list[dict]:
    """Rows of the published CSV. Raises ValueError if the heading row is missing or changed."""
    rows = list(csv.reader(io.StringIO(text)))
    try:
        h = next(i for i, r in enumerate(rows) if r and r[0].strip() == "Symbol")
    except StopIteration:
        raise ValueError("heading row ('Symbol', 'Company', ...) not found - the sheet changed")
    head = [c.strip() for c in rows[h]]
    if head[:len(HEADINGS)] != HEADINGS:
        raise ValueError(f"sheet headings changed: {head}")
    out, seen = [], set()
    for r in rows[h + 1:]:
        r = (r + [""] * len(COLUMNS))[:len(COLUMNS)]
        sym = r[0].strip().upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        rec = {}
        for (_, field, kind), raw in zip(COLUMNS, r):
            raw = raw.strip()
            rec[field] = (sym if kind == "symbol" else _num(raw) if kind == "num"
                          else _date(raw) if kind == "date" else raw)
        rec["rating_date_raw"] = r[13].strip()
        out.append(rec)
    return out


def fetch() -> str:
    resp = requests.get(URL, headers=HEADERS, timeout=60)
    resp.raise_for_status()
    resp.encoding = "utf-8"
    return resp.text


def sync(text: str | None = None, log=print) -> dict:
    """Download (or take ``text``), parse and replace the hydro_company_research table."""
    from core_analysis.models import HydroCompanyResearch

    rows = parse_sheet(text if text is not None else fetch())
    if not rows:
        raise ValueError("sheet has no company rows - refusing to wipe the table")
    old = set(HydroCompanyResearch.objects.values_list("symbol", flat=True))
    new_syms = {r["symbol"] for r in rows}
    with transaction.atomic():
        HydroCompanyResearch.objects.exclude(symbol__in=new_syms).delete()
        for r in rows:
            HydroCompanyResearch.objects.update_or_create(symbol=r["symbol"], defaults=r)
    res = {"rows": len(rows), "new": len(new_syms - old), "removed": len(old - new_syms)}
    log(f"hydro research: {res['rows']} companies ({res['new']} new, {res['removed']} removed)")
    return res
