"""NRB quarterly "Key Financial Indicators" of commercial banks: spread, NPL, CAR per bank.

Source: https://www.nrb.org.np/category/key-financial-indicators/?department=bsd
One PDF per quarter (the entry link itself serves the PDF), a single table with one
row per bank: core capital, CAR, CCAR, deposits, loans, CD ratio, net liquidity, SLR,
base rate, spread, NPL, net NPL, priority-sector lending shares.

Columns are matched by HEADER TEXT, not position: NRB added base rate and spread
(and net NPL, more priority sectors) over the years, so the column order moves.
Numbers in the PDF carry stray spaces from its text layout ("3 .38", "2 8,902");
they are removed before parsing.

The monthly statistics (services/nrb_monthly) carry no spread or NPL per bank, which
is why this second source exists. Banks are matched to the monthly data's NRB codes
by full name.
"""
import io
import logging
import re
import time
from decimal import Decimal, InvalidOperation

import requests
from django.db import transaction

from core_analysis.services.nrb_monthly import HEADERS, PAUSE, TIMEOUT, NrbError, _norm_name

logger = logging.getLogger(__name__)

LIST_URL = "https://www.nrb.org.np/category/key-financial-indicators/"
LIST_PAGE_URL = "https://www.nrb.org.np/category/key-financial-indicators/page/{n}/"
FUNDA_URL = "https://funda.aurasrp.com.np/nrbapi/kfi-by-symbol"

# metric -> header patterns (lower-case, spaces removed). First match wins, so the
# more specific patterns come first ("netnpl" before "npl", "lcydeposit" before "totaldeposit").
COLUMNS = [
    ("core_capital", ("corecapital",)),
    ("total_capital", ("totalcapital",)),
    ("ccar", ("ccar",)),
    ("car", ("car",)),
    ("lcy_deposit", ("lcydeposit",)),
    ("total_deposit", ("totaldeposit",)),
    ("lcy_loan", ("lcyloan",)),
    ("total_loan", ("totalloan",)),
    ("cd_ratio", ("cdratio", "ccdratio")),
    ("net_liquidity", ("netliquidity",)),
    ("slr", ("slr",)),
    ("base_rate", ("baserate",)),
    ("spread", ("spread",)),
    ("net_npl", ("netnpl",)),
    ("npl", ("npl",)),
    ("agriculture_pct", ("agriculture",)),
    ("energy_pct", ("hydropower", "energy")),
    ("tourism_pct", ("tourism",)),
    ("msme_pct", ("mcsmi", "msme", "sme")),
    ("it_pct", ("it&", "itcommun", "communication")),
    ("export_pct", ("export",)),
    ("prescribed_total_pct", ("totalprescribed", "totalpriority")),
    ("individual_deposit", ("individualdeposit", "publicdeposit")),
]

_MONTH_END = {"january": "09", "jan": "09", "april": "12", "apr": "12",
              "july": "03", "jul": "03", "october": "06", "oct": "06"}


def period_of(label):
    """BS quarter-end year-month from a label like "2083-84 (Mid October 2026)".

    Mid-July and mid-October fall in the BS year AD+57 (Ashadh, Ashwin); mid-January
    and mid-April in AD+56 (Poush, Chaitra). The LAST "Mid <month> <year>" wins, so
    "Mid August 2015- Mid July 2016" is the July 2016 quarter.
    """
    hits = re.findall(r"mid[\s-]*([a-z]+)[\s,-]*(\d{4})", label.lower())
    for mon, year in reversed(hits):
        mm = _MONTH_END.get(mon)
        if mm:
            bs = int(year) + (57 if mm in ("03", "06") else 56)
            return f"{bs}-{mm}"
    return None


_ENTRY = re.compile(r'<a href="(https://www\.nrb\.org\.np/bsd/[^"]+)"[^>]*>([^<]+)</a>')


def list_files(pages=1):
    """[(period, label, url)] newest first."""
    out, seen = [], set()
    for n in range(1, pages + 1):
        url = LIST_URL if n == 1 else LIST_PAGE_URL.format(n=n)
        try:
            r = requests.get(url, params={"department": "bsd"}, headers=HEADERS, timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise NrbError(f"Could not reach NRB: {exc}") from exc
        if r.status_code == 404:
            break
        if r.status_code != 200:
            raise NrbError(f"NRB KFI list page {n}: HTTP {r.status_code}")
        found = 0
        for link, label in _ENTRY.findall(r.text):
            period = period_of(label)
            if not period or period in seen:
                continue
            seen.add(period)
            out.append((period, label.strip(), link))
            found += 1
        if not found:
            break
        if n < pages:
            time.sleep(PAUSE)
    return out


def _num(s):
    if s is None:
        return None
    t = re.sub(r"\s+", "", str(s)).replace(",", "").replace("*", "")
    if t in ("", "-", "–", "—", "N/A", "NA"):
        return None
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()")
    try:
        v = Decimal(t)
    except InvalidOperation:
        return None
    return -v if neg else v


def _key(text):
    return re.sub(r"\s+", "", (text or "")).lower()


def parse_pdf(content):
    """[(bank_name, {metric: value})] from one KFI PDF, bank rows only (no subtotals)."""
    import pdfplumber
    try:
        pdf = pdfplumber.open(io.BytesIO(content))
    except Exception as exc:
        raise NrbError(f"not a readable PDF: {exc}") from exc
    rows = []
    with pdf:
        for page in pdf.pages:
            for table in page.extract_tables():
                rows.extend(_parse_table(table))
    return rows


def _is_bank_head(cell):
    """The bank-name column: "Banks", "Bank", "Code of Bank", "Name of Bank"."""
    return _key(cell).rstrip("s") in ("bank", "codeofbank", "nameofbank", "bankname")


def _parse_table(table):
    if not table or len(table) < 3:
        return []
    width = max(len(r) for r in table)
    table = [list(r) + [None] * (width - len(r)) for r in table]
    head_i = next((i for i, r in enumerate(table[:4])
                   if any(_is_bank_head(c) for c in r if c)), None)
    if head_i is None:
        return []
    name_col = next(j for j, c in enumerate(table[head_i]) if c and _is_bank_head(c))
    # A column's header is its text over the first two or three header rows.
    body_start = head_i + 1
    while body_start < len(table) and not _num(table[body_start][0] or "") and \
            not any(_num(c) is not None for c in table[body_start][name_col + 1:]):
        body_start += 1
    headers = {}
    for j in range(name_col + 1, width):
        text = _key(" ".join((table[i][j] or "") for i in range(max(0, head_i - 2), body_start)))
        # "Spread* (In %)" sits only in the first header row, merged over no sub-columns
        for metric, pats in COLUMNS:
            if metric in headers.values():
                continue
            if any(p in text for p in pats):
                if metric == "car" and "ccar" in text:
                    continue
                if metric == "npl" and "netnpl" in text:
                    continue
                headers[j] = metric
                break
    out = []
    for r in table[body_start:]:
        name = re.sub(r"\s+", " ", (r[name_col] or "")).strip()
        if not name or re.search(r"sub\s*total|grand\s*total|^total", name, re.I):
            continue
        values = {m: _num(r[j]) for j, m in headers.items()}
        if sum(v is not None for v in values.values()) < 3:
            continue
        out.append((name, values))
    return out


# Older reports name banks as they were before a merger or rename. Only the SURVIVING
# bank is mapped; banks absorbed by another (Sunrise, Civil, Mega, ...) stay unmatched.
_ALIASES = [
    ("nepalinvestmentbank", "NIMB"), ("laxmibank", "Laxmi"), ("siddharthbank", "SBL"),
    ("siddharthabank", "SBL"), ("agriculturedev", "ADBNL"), ("agriculturaldev", "ADBNL"),
    ("globalimebank", "Global"), ("kumaribank", "Kumari"), ("primecommercial", "Prime"),
    ("standardchartered", "SCBNL"), ("nepalsbi", "NSBI"), ("rastriyabanijya", "RBB"),
    ("machhapuchchhre", "MBL"), ("machhapuchhre", "MBL"), ("citizensbank", "Citizen"),
    ("nicasia", "NIC"), ("everestbank", "EBL"), ("himalayanbank", "HBL"), ("nabilbank", "NABIL"),
    ("nmbbank", "NMB"), ("prabhubank", "Prabhu"), ("sanimabank", "Sanima"), ("nepalbank", "NBL"),
]


def _code_for(names):
    """{bank_name: nrb_code} by full-name match against the monthly statistics."""
    from core_analysis.models import CompanyProfile, NrbInstitution
    by_name = {_norm_name(n): c for c, n in NrbInstitution.objects.exclude(full_name="")
               .values_list("nrb_code", "full_name")}
    by_symbol = dict(NrbInstitution.objects.exclude(symbol="").values_list("symbol", "nrb_code"))
    company = {}
    for sym, nm in CompanyProfile.objects.values_list("symbol", "security_name"):
        k = _norm_name(nm)
        if k and (k not in company or len(sym) < len(company[k])):
            company[k] = sym
    out = {}
    for n in names:
        k = _norm_name(n)
        code = by_name.get(k) or by_symbol.get(company.get(k, ""), "")
        if not code:   # renamed / surviving-merger names, longest alias first
            code = next((c for a, c in sorted(_ALIASES, key=lambda x: -len(x[0])) if k.startswith(a)), "")
        out[n] = code
    return out


def store(period, label, url, rows):
    from core_analysis.models import NrbKfi, NrbKfiFile
    codes = _code_for([n for n, _ in rows])
    objs, metrics = [], set()
    for name, values in rows:
        for metric, v in values.items():
            metrics.add(metric)
            objs.append(NrbKfi(period=period, bank_name=name[:160], nrb_code=codes.get(name, ""),
                               metric=metric, value=v))
    with transaction.atomic():
        NrbKfi.objects.filter(period=period).delete()
        NrbKfi.objects.bulk_create(objs, batch_size=2000, ignore_conflicts=True)
        NrbKfiFile.objects.update_or_create(
            period=period, defaults={"label": label[:120], "url": url, "banks": len(rows),
                                     "metrics": ",".join(sorted(metrics))[:400]})
    return len(rows), sorted(metrics), [n for n, c in codes.items() if not c]


def sync(pages=1, force=False, limit=None, log=print):
    from core_analysis.models import NrbKfiFile
    have = set(NrbKfiFile.objects.values_list("period", flat=True))
    files = list_files(pages)
    todo = [f for f in files if force or f[0] not in have]
    if limit:
        todo = todo[:limit]
    stats = {"listed": len(files), "loaded": [], "skipped": [], "errors": []}
    for i, (period, label, url) in enumerate(todo):
        if i:
            time.sleep(PAUSE)
        try:
            r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
            if r.status_code != 200:
                raise NrbError(f"HTTP {r.status_code}")
            if not r.content.startswith(b"%PDF"):
                stats["skipped"].append(f"{period} {label}: not a PDF")
                continue
            rows = parse_pdf(r.content)
        except Exception as exc:
            logger.warning("nrb_kfi: %s failed: %s", period, exc)
            stats["errors"].append(f"{period}: {exc}")
            continue
        if not rows:
            stats["skipped"].append(f"{period} {label}: no bank table found")
            continue
        n, metrics, unmatched = store(period, label, url, rows)
        has = [m for m in ("spread", "npl", "car") if m in metrics]
        log(f"  {period}  {n} banks  {len(metrics)} metrics ({', '.join(has)})"
            + (f"  unmatched: {', '.join(unmatched)}" if unmatched else ""))
        stats["loaded"].append(period)
    return stats


# ---------------------------------------------------------------- cross-check

_FUNDA_KEYS = {"CAR (%)": "car", "CCAR (%)": "ccar", "Spread (%)": "spread", "NPL (%)": "npl",
               "Base Rate (%)": "base_rate", "CD Ratio (%)": "cd_ratio", "Net NPL (%)": "net_npl"}


def crosscheck(period=None, symbol="NIMB"):
    """Compare one bank's parsed ratios with funda.aurasrp's copy of the same quarter.

    funda republishes the same NRB PDF; its quarters carry NRB's own labels, which map
    to our periods with the same rule. Uses the newest quarter both sides hold (at or
    before ``period``). Returns {"period", "compared", "mismatches"} or None.
    """
    from core_analysis.models import NrbInstitution, NrbKfi
    code = NrbInstitution.objects.filter(symbol=symbol).values_list("nrb_code", flat=True).first()
    if not code:
        return None
    try:
        d = requests.get(FUNDA_URL, params={"symbol": symbol}, timeout=TIMEOUT).json()
    except Exception as exc:
        logger.info("nrb_kfi: funda cross-check unavailable: %s", exc)
        return None
    theirs_by = {}
    for q in d.get("periods") or []:
        p = period_of(q.get("period_label") or "")
        if p and (not period or p <= period):
            theirs_by[p] = q.get("values") or {}
    qs = NrbKfi.objects.filter(nrb_code=code, period__in=list(theirs_by))
    ours_by = {}
    for p, m, v in qs.values_list("period", "metric", "value"):
        if v is not None:
            ours_by.setdefault(p, {})[m] = float(v)
    if not ours_by:
        return None
    use = max(ours_by)
    ours, theirs = ours_by[use], theirs_by[use]
    compared, bad = 0, []
    for fk, mk in _FUNDA_KEYS.items():
        t = theirs.get(fk)
        if t is None or mk not in ours:
            continue
        compared += 1
        if abs(float(t) - ours[mk]) > 0.011:
            bad.append((mk, ours[mk], float(t)))
    return {"period": use, "funda_quarter": use, "compared": compared, "mismatches": bad}


# ---------------------------------------------------------------- reading

def latest_for(nrb_codes, period=None):
    """{nrb_code: {metric: value, "period": p}} at ``period`` (or each bank's newest)."""
    from core_analysis.models import NrbKfi
    qs = NrbKfi.objects.filter(nrb_code__in=list(nrb_codes))
    if period:
        qs = qs.filter(period__lte=period)
    out = {}
    for code, p, m, v in qs.order_by("-period").values_list("nrb_code", "period", "metric", "value"):
        cur = out.setdefault(code, {"period": p})
        if cur["period"] != p:
            continue
        if v is not None:
            cur[m] = float(v)
    return out


def history(nrb_code):
    """[{period, metric...}] oldest first, for one bank."""
    from core_analysis.models import NrbKfi
    by = {}
    for p, m, v in NrbKfi.objects.filter(nrb_code=nrb_code).values_list("period", "metric", "value"):
        if v is not None:
            by.setdefault(p, {"period": p})[m] = float(v)
    return [by[p] for p in sorted(by)]
