"""Monthly interest spread and base rate of banks and finance companies.

NRB publishes the spread only once a quarter (services/nrb_kfi). Each bank must
also publish it monthly on its own site, so this reads those pages. Five sites
refuse scripts (automatic=False); their months come from
``data/bank_spread_manual.csv`` or are typed in the admin. We do not work around
a refusal, and requests go out under the library's own name.

Gaps are filled from bankstatsnepal.com, a third party that collects the same
disclosures (also development banks and finance companies). Order of trust:
the bank's own site, then a figure typed by hand, then the backup.

Months are BS "2083-08" (Mangsir). A value is stored only for a month that has ended.
"""
import csv
import io
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from decimal import Decimal
from html import unescape as html_unescape
from html.parser import HTMLParser
from pathlib import Path

import requests
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)
MANUAL = Path(__file__).resolve().parent.parent / "data" / "bank_spread_manual.csv"
FIRST = "2080-01"
TIMEOUT = 45

# symbol: (page for people, automatic)
SOURCES = {
    "ADBL": ("https://adbl.gov.np/en/spread-rate", True),
    "CZBIL": ("https://www.ctznbank.com/spread-rate/", False),
    "EBL": ("https://everestbankltd.com/supports/interest-and-rates/base-spread-rate/", True),
    "GBIME": ("https://www.globalimebank.com/spread-rate/", True),
    "HBL": ("https://himalayanbank.com/interest-rate-spread/", True),
    "KBL": ("https://www.kumaribank.com/spread-rate", True),
    "LSL": ("https://www.laxmisunrise.com/additional-disclosures/spread-rates/", True),
    "MBL": ("https://www.machbank.com/spread-rate/", True),
    # One PDF per month with an unguessable name: paste the new link in the admin each month.
    "NABIL": ("https://assets.nabilbank.com/uploads/Finance/2082-2083/base-rate-and-spread-mangsir-2083-b05e1466.pdf", True),
    "NBL": ("https://www.nepalbank.com.np/personal/spread-rate-history", True),
    "NICA": ("https://www.nicasiabank.com/interest-rates/", True),
    "NIMB": ("https://www.nimb.com.np/en/personal-banking/base-rate-and-interest-rate-spread-(3-years-data)", True),
    "NMB": ("https://www.nmb.com.np/en/average-interest-spread", True),
    "PCBL": ("https://www.primebank.com.np/investor-relation/base-rate-and-interest-spread", True),
    "PRVU": ("https://www.prabhubank.com/financials/base-rate--interest-spread", False),
    "SANIMA": ("https://www.sanimabank.com/know-us/interest-rate", True),
    "SBI": ("https://nsbl.statebank/interest-spread-rates", False),
    "SBL": ("https://www.siddharthabank.com/rates-charges-limit/base-rate--interest-spread-rate/", False),
    "SCB": ("https://www.sc.com/np/important-information/historical-base-rate-interest/", False),
}


BACKUP = "https://bankstatsnepal.com/base-rate-spread/commercial-banks/"     # this page holds all three groups
# its id for an institution -> our symbol (NRB code where not listed)
BACKUP_IDS = {
    "commercial_banks": {
        "adbl": "ADBL", "ctzn": "CZBIL", "gbime": "GBIME", "hbl": "HBL", "kbl": "KBL", "lsbl": "LSL", "mbl": "MBL",
        "nabil": "NABIL", "nbl": "NBL", "nimb": "NIMB", "sbi": "SBI", "nicasia": "NICA", "nmb": "NMB", "pcbl": "PCBL",
        "rbb": "RBB", "sanima": "SANIMA", "sbl": "SBL", "scb": "SCB", "ebl": "EBL", "prabhu": "PRVU"},
    "development_banks": {
        "corporate": "CORBL", "excel": "EDBL", "green": "GRDBL", "kamana": "KSBBL", "lumbini": "LBBL",
        "mahalaxmi": "MLBL", "miteri": "MDB", "muktinath": "MNBBL", "salapa": "SABBL", "saptakoshi": "SKDBL",
        "shangrila": "SADBL", "shine": "SHINE", "sindu": "SINDU", "garima": "GBBL", "jbbl": "JBBL", "narayani": "NABBC"},
    "finance_companies": {
        "guheshwori": "GMFIL", "icfc": "ICFC", "janaki": "JFL", "manjushree": "MFIL", "multipurpose": "MPFL",
        "nepalfinance": "NFS", "pokhara": "PFL", "progressive": "PROFL", "best": "BFC", "central": "CFCL",
        "goodwill": "GFCL", "gurkhas": "GUFL", "reliance": "RLFL", "shreeinvestment": "SIFC"},
}


class SpreadError(Exception):
    pass


# ── Months and numbers ─────────────────────────────────────────────────────

_MONTHS = [(1, r"b?ais[ha]*kh?"), (2, r"jes?th?a?"), (3, r"as[ha]*[dr]h?"), (4, r"sh?r[ao]*wan"), (5, r"bhadra"),
           (6, r"a+s[hw]*[io]n|a+sh?[wo]+j"), (7, r"k[a]+rti[ck]"), (8, r"man?g?sh?ir"), (9, r"p[aou]+sh?"),
           (10, r"magh"), (11, r"falgun|phalgun"), (12, r"chai?tra")]


def month_no(word):
    w = re.sub(r"[^a-z]", "", (word or "").lower())
    return next((n for n, rx in _MONTHS if re.fullmatch(rx, w)), None)


def period_in(text):
    """'... for the month of Mangsir End 2083 (as per NRB)' -> '2083-08'."""
    for w, y in re.findall(r"([A-Za-z]+)\s*(?:End)?\s*,?\s*(20[78]\d)\b", text or ""):
        m = month_no(w)
        if m:
            return f"{y}-{m:02d}"
    return None


def ended_by(d):
    """BS month whose last day is ``d``, or the newest one finished by then (BS months end about the 13th-16th)."""
    y, m = d.year, d.month
    if d.day < 13:
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return f"{y + 57}-{m - 4:02d}" if m > 4 else f"{y + 56}-{m + 8:02d}"


def number(text):
    m = re.search(r"\d+(?:\.\d+)?", text or "")
    return float(m.group()) if m else None


# ── HTML tables ────────────────────────────────────────────────────────────

class _Tables(HTMLParser):
    """rows = [(cells, year last mentioned outside a table)]."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self.year, self._row, self._cell, self._skip = [], None, None, None, 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in ("td", "th") and self._cell is not None:
            self._row.append(re.sub(r"\s+", " ", "".join(self._cell)).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append((self._row, self.year))
            self._row = None

    def handle_data(self, data):
        if self._skip:
            return
        if self._cell is not None:
            self._cell.append(data)
        elif self._row is None:
            m = re.search(r"Rates? of (20[78]\d)", data)
            if m:
                self.year = m.group(1)


def rows_of(page):
    p = _Tables()
    p.feed(page)
    return p.rows


def by_month(page, cols):
    """{period: {col: value}} from tables with one month per row; ``cols`` name the cells after the month."""
    out = {}
    for cells, year in rows_of(page):
        for i, c in enumerate(cells[:3]):
            if month_no(c) and i and re.fullmatch(r"20[78]\d", cells[i - 1]):
                p = f"{cells[i - 1]}-{month_no(c):02d}"               # Year | Month | ...
            elif month_no(c) and year:
                p = f"{year}-{month_no(c):02d}"                       # "Spread Rates of 2083" above the table
            else:
                p = period_in(c)
            if p:
                vals = {k: number(v) for k, v in zip(cols, cells[i + 1:]) if k}
                if any(v is not None for v in vals.values()):
                    out.setdefault(p, vals)
                break
    return out


def by_fiscal_year(page, col):
    """Nepal Bank: one row per fiscal year, one column per month (averages in between)."""
    rows = [r for r, _ in rows_of(page)]
    head = next((r for r in rows if any(month_no(c) for c in r)), [])
    out = {}
    for r in rows:
        fy = next((re.match(r"(20[78]\d)/\d\d$", c) for c in r[:2] if re.match(r"(20[78]\d)/\d\d$", c)), None)
        if not fy or len(r) != len(head):
            continue
        for h, c in zip(head, r):
            m = month_no(h)
            if m and number(c) is not None:
                out[f"{int(fy.group(1)) + (m < 4)}-{m:02d}"] = {col: number(c)}
    return out


def by_date(page, col):
    """Himalayan: the month's closing date (15-Dec-2026 = end of Mangsir 2083)."""
    out = {}
    for cells, _ in rows_of(page):
        if len(cells) >= 2:
            try:
                d = datetime.strptime(cells[0], "%d-%b-%Y").date()
            except ValueError:
                continue
            if number(cells[1]) is not None:
                out[ended_by(d)] = {col: number(cells[1])}
    return out


# ── One reader per bank ────────────────────────────────────────────────────

def _get(url):
    r = requests.get(url, timeout=TIMEOUT)
    if r.status_code != 200:
        raise SpreadError(f"HTTP {r.status_code}")
    if b"Request Rejected" in r.content or b"requested URL was rejected" in r.content:
        raise SpreadError("the site refused an automated request")
    return r


def _html(url):
    return _get(url).content.decode("utf-8", "replace")


def _cms(url):
    return _get(url).json()["data"]["description"]


def _merge(*parts):
    out = {}
    for part in parts:
        for p, v in part.items():
            out.setdefault(p, {}).update(v)
    return out


def _pdf(url):
    import pdfplumber
    return pdfplumber.open(io.BytesIO(_get(url).content))


def parse_nabil(table):
    out, fy = {}, None
    for row in table:
        cells = [(c or "").strip() for c in row]
        fy = next((int(c[:4]) for c in cells if re.fullmatch(r"20[78]\d-\d\d", c)), fy)
        m = next((month_no(c) for c in cells if month_no(c)), None)
        vals = [number(c) for c in cells if re.fullmatch(r"[\d.]+\s*%", c)]
        if fy and m and len(vals) == 2:
            out[f"{fy + (m < 4)}-{m:02d}"] = {"base_rate": vals[0], "spread": vals[1]}
    return out


def parse_prime(text):
    out = {}
    for w, y, s, b in re.findall(r"^([A-Za-z]+) (20[78]\d) ([\d.]+)\s*% ([\d.]+)\s*%", text, re.M):
        if month_no(w):
            out[f"{y}-{month_no(w):02d}"] = {"spread": float(s), "base_rate": float(b)}
    return out


def parse_sanima(rows, field, col):
    out = {}
    for r in rows:
        y, m = int(r["year"]), month_no(r["month"])
        y += 57 if y < 2050 else 0                   # the spread list files BS 2083 under "2026"
        if m and number(r[field]) is not None:
            out[f"{y}-{m:02d}"] = {col: number(r[field])}
    return out


def _nabil(url):
    with _pdf(url) as pdf:
        return _merge(*[parse_nabil(t) for p in pdf.pages for t in p.extract_tables()])


def _prime(url):
    items = _get("https://primebank.com.np/pr1me4dm1n/api/base_rates/all/1").json()["items"]
    doc = next((i["DocPath"] for i in items if period_in(i["Title"])), None)
    if not doc:
        raise SpreadError("no monthly notice in Prime's list")
    with _pdf(doc) as pdf:
        return _merge(*[parse_prime(p.extract_text() or "") for p in pdf.pages])


def _sanima(url):
    api = "https://cms.sanimabank.com/framework/api/frontend/"
    return _merge(parse_sanima(_get(api + "interest-spread/list").json()["data"]["interestSpread"], "int_spread", "spread"),
                  parse_sanima(_get(api + "base-rate/list").json()["data"]["baseRate"], "base_rate", "base_rate"))


_NICA = "https://cms.nicasiabank.com/framework/api/frontend/content/"
_NIMB = "https://www.nimb.com.np/framework/api/frontend/content/base-rate-and-interest-rate-spread-(3-years-data)"


def _spread_only(url):
    return by_month(_html(url), ["spread"])


READERS = {
    "ADBL": lambda u: _merge(_spread_only(u), by_month(_html("https://adbl.gov.np/en/base-rate"), ["base_rate"])),
    "EBL": lambda u: by_month(_html(u), ["spread", "base_rate"]),
    "GBIME": _spread_only, "KBL": _spread_only, "LSL": _spread_only, "MBL": _spread_only, "NMB": _spread_only,
    "HBL": lambda u: by_date(_html(u), "spread"),
    "NABIL": _nabil,
    "NBL": lambda u: _merge(by_fiscal_year(_html(u), "spread"),
                            by_fiscal_year(_html("https://www.nepalbank.com.np/personal/base-rate-history"), "base_rate")),
    "NICA": lambda u: _merge(by_month(_cms(_NICA + "interest-spread-rate-and-base-rate"), ["spread"]),
                             by_month(_cms(_NICA + "base-rate"), ["base_rate"])),
    "NIMB": lambda u: by_month(_cms(_NIMB), [None, "base_rate", "spread"]),
    "PCBL": _prime, "SANIMA": _sanima,
}


def parse_backup(page):
    """({symbol: {period: {...}}}, {symbol: bank's own page}, ids we do not know) from bankstatsnepal.com."""
    found, links, unknown = {}, {}, []
    for tr in re.findall(r'<tr data-name=.*?</tr>', page, re.S):
        key = re.search(r'data-cat="(\w+)" data-id="([\w-]+)"', tr)
        month = re.search(r'stale-month-badge[^>]*>([^<]+)<', tr)
        period = period_in(month.group(1)) if month else None
        if not key or not period:
            continue
        symbol = BACKUP_IDS.get(key.group(1), {}).get(key.group(2))
        if not symbol:
            unknown.append(key.group(2))
            continue
        cells = re.findall(r'<td class="num[^>]*>(.*?)</td>', tr, re.S)      # applicable, monthly, spread
        rate = [re.search(r'rate-value"[^>]*>\s*([\d.]+)\s*%', c) for c in cells]
        if len(rate) != 3:
            continue
        found[symbol] = {period: {k: float(m.group(1)) for k, m in (("base_rate", rate[1]), ("spread", rate[2])) if m}}
        href = re.search(r'inst-site-btn" href="(https?://[^"]+)"', tr)
        if href:
            links[symbol] = html_unescape(href.group(1))
    return found, links, unknown


# ── Store ──────────────────────────────────────────────────────────────────

LIMITS = {"spread": (0.5, 8), "base_rate": (1, 20)}


def clean(found, today=None):
    """Drop unfinished months, months before FIRST and figures no bank could publish."""
    last, out = ended_by(today or date.today()), {}
    for p, v in found.items():
        good = {k: x for k, x in v.items() if x is not None and LIMITS[k][0] <= x <= LIMITS[k][1]}
        if FIRST <= p <= last and good:
            out[p] = good
    return out


TRUST = {"bank": 3, "file": 2, "site": 1}


def store(symbol, found, origin):
    """Write new or changed months. Each figure is replaced only by an equally or more trusted source;
    a hand-entered figure the backup agrees with becomes the backup's (no longer unconfirmed)."""
    from core_analysis.models import BankSpread
    have, changed = {r.period: r for r in BankSpread.objects.filter(symbol=symbol)}, []
    with transaction.atomic():
        for p, vals in sorted(found.items()):
            row, touched = have.get(p) or BankSpread(symbol=symbol, period=p, origin=origin, base_origin=origin), False
            for k, src in (("spread", "origin"), ("base_rate", "base_origin")):
                if vals.get(k) is None:
                    continue
                new, old, was = Decimal(str(round(vals[k], 3))), getattr(row, k), getattr(row, src)
                if old is not None and TRUST[origin] < TRUST[was] and not (was == "file" and new == old):
                    continue
                if old != new or was != origin:
                    setattr(row, k, new)
                    setattr(row, src, origin)
                    touched = True
            if touched:
                row.save()
                changed.append(p)
    return changed


def load_manual(path=MANUAL):
    """Months entered by hand; only fills months not stored yet, so admin edits stay."""
    from core_analysis.models import BankSpread
    have, n = set(BankSpread.objects.values_list("symbol", "period")), 0
    with open(path, encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            if (r["symbol"], r["period"]) in have:
                continue
            vals = {k: float(r[k]) for k in ("spread", "base_rate") if r[k]}
            n += len(store(r["symbol"], clean({r["period"]: vals}), r["origin"]))
    return n


def sync(only=None, log=lambda s: None):
    from core_analysis.models import BankSpreadSource
    for s, (url, auto) in SOURCES.items():
        BankSpreadSource.objects.get_or_create(symbol=s, defaults={"url": url, "automatic": auto})
    stats = {"manual": load_manual(), "changed": 0, "errors": []}
    todo = [s for s in BankSpreadSource.objects.filter(automatic=True)
            if s.symbol in READERS and (not only or s.symbol in only)]

    def read(src):                                   # network only: no database use in the threads
        try:
            return clean(READERS[src.symbol](src.url)), ""
        except Exception as exc:                     # one bank's redesign must not stop the others
            return {}, f"{type(exc).__name__}: {exc}"[:250]

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(read, todo))
    for src, (found, error) in zip(todo, results):
        if not error and not any("spread" in v for v in found.values()):
            error = "page read, but no spread table found (the page may have changed)"
        src.checked_at, src.error = timezone.now(), error
        src.save()
        if error:
            stats["errors"].append(f"{src.symbol}: {error}")
            continue
        new = store(src.symbol, found, "bank")
        stats["changed"] += len(new)
        log(f"{src.symbol:7} newest {max(p for p, v in found.items() if 'spread' in v)}  months {len(found)}  new/changed {len(new)}")
    if not only:
        try:
            stats["backup"] = sync_backup(log)
        except (SpreadError, requests.RequestException) as exc:
            stats["errors"].append(f"backup site: {exc}"[:250])
    return stats


def sync_backup(log=lambda s: None):
    """Fill the gaps from bankstatsnepal.com; returns the number of months written."""
    from core_analysis.models import BankSpread, BankSpreadSource
    found, links, unknown = parse_backup(_html(BACKUP))
    spreads = sum("spread" in v for months in found.values() for v in months.values())
    if len(found) < 25 or spreads < 15:
        raise SpreadError(f"only {len(found)} institutions and {spreads} spreads found (the page may have changed)")
    for s, url in links.items():
        BankSpreadSource.objects.get_or_create(symbol=s, defaults={"url": url, "automatic": False})
    n = 0
    for s, months in found.items():
        for p, vals in clean(months).items():
            row = BankSpread.objects.filter(symbol=s, period=p, origin="bank", spread__isnull=False).first()
            if row and "spread" in vals and abs(float(row.spread) - vals["spread"]) > 0.011:
                log(f"backup differs: {s} {p} bank {row.spread} / backup {vals['spread']} (bank kept)")
        n += len(store(s, clean(months), "site"))
    if unknown:
        log("backup lists institutions we do not know: " + ", ".join(unknown))
    log(f"backup  {len(found)} institutions read, {n} month(s) filled")
    return n


# ── Read ───────────────────────────────────────────────────────────────────

def latest_for(symbols, upto=None):
    """{symbol: {spread, spread_period, spread_origin, base_rate, base_period, base_origin, avg_base_rate, spread_url}}."""
    from core_analysis.models import BankSpread, BankSpreadSource
    qs = BankSpread.objects.filter(symbol__in=list(symbols))
    if upto:
        qs = qs.filter(period__lte=upto)
    links = dict(BankSpreadSource.objects.filter(symbol__in=list(symbols)).values_list("symbol", "url"))
    out, bases = {s: {"spread_url": u} for s, u in links.items()}, {}
    for r in qs.order_by("-period"):
        o = out.setdefault(r.symbol, {"spread_url": links.get(r.symbol, "")})
        if r.spread is not None and "spread" not in o:
            o.update(spread=float(r.spread), spread_period=r.period, spread_origin=r.origin)
        if r.base_rate is not None:
            if r.symbol not in bases:
                o["base_origin"] = r.base_origin
            bases.setdefault(r.symbol, []).append((r.period, float(r.base_rate)))
    for s, b in bases.items():
        out[s].update(base_rate=b[0][1], base_period=b[0][0])
        idx = [int(p[:4]) * 12 + int(p[5:]) for p, _ in b[:3]]
        if len(b) >= 3 and idx[0] - idx[2] == 2:
            out[s]["avg_base_rate"] = round(sum(v for _, v in b[:3]) / 3, 2)
    return out


def recent_months(symbols, months=6, upto=None):
    """{"periods": newest first, "rows": {symbol: {period: spread}}} for the month-by-month table."""
    from core_analysis.models import BankSpread
    qs = BankSpread.objects.filter(symbol__in=list(symbols), spread__isnull=False)
    if upto:
        qs = qs.filter(period__lte=upto)
    periods = list(qs.order_by("-period").values_list("period", flat=True).distinct()[:months])
    rows = {}
    for s, p, v, o in qs.filter(period__in=periods).values_list("symbol", "period", "spread", "origin"):
        rows.setdefault(s, {})[p] = {"v": float(v), "o": o}
    return {"periods": periods, "rows": rows}
