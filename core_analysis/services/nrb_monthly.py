"""NRB "Banking and Financial Statistics, Monthly": bank-wise data, straight from NRB.

Source: https://www.nrb.org.np/category/monthly-statistics/?department=bfr
NRB publishes one Excel workbook per Nepali month, roughly four weeks after the
month ends. Three of its sheets are bank-by-bank (one column per institution):

  BS    statement of assets & liabilities (C8)
  PL    profit & loss, fiscal-year-to-date (C9)
  LOAN  loans by sector, product and collateral (C10)

Sheets are found by CONTENT, not by their C-number: NRB has renumbered the
workbook over the years, but a balance sheet always starts at "CAPITAL FUND",
a P&L at "Interest Expense", a loan sheet at "Sector Wise".

Each line is stored under a PATH ("Liabilities / DEPOSITS / Savings / Domestic")
built from the sheet's own indentation, so "Domestic" under Savings and
"Domestic" under Fixed stay distinct, and a renumbered line keeps its key.

funda.aurasrp.com.np republishes the same data. We read NRB directly (the
original never moves) and use funda only to cross-check a parsed month.
"""
import io
import logging
import re
import time
from decimal import Decimal, InvalidOperation

import requests
from django.db import transaction

logger = logging.getLogger(__name__)

LIST_URL = "https://www.nrb.org.np/category/monthly-statistics/"
LIST_PAGE_URL = "https://www.nrb.org.np/category/monthly-statistics/page/{n}/"
FUNDA_URL = "https://funda.aurasrp.com.np/nrbapi/stat/bfi-by-symbol"
HEADERS = {"User-Agent": "Mozilla/5.0 (nepse-analytics monthly-statistics sync)"}
TIMEOUT = 60
PAUSE = 1.0          # between downloads: one request a second is polite to NRB

# Group names as C16 heads its sections.
_GROUPS = [("commercial bank", "Commercial Bank"), ("development bank", "Development Bank"),
           ("finance compan", "Finance Company"), ("microfinance", "Microfinance"),
           ("infrastructure", "Infrastructure Bank")]

# A few NRB names differ from NEPSE's register in more than punctuation.
_SYMBOL_OVERRIDES = {
    "RBB": "",            # Rastriya Banijya Bank: not listed
    "SCBNL": "SCB", "MBL": "MBL", "Laxmi": "LSL", "ADBNL": "ADBL", "Kamana": "KSBBL",
    "Sindhu": "SINDU", "NSML": "NSM", "Shree": "SIFC", "CMerchant": "CMB",
    "GMBFL": "GMFIL", "Manju": "MFIL", "Central": "CFCL", "PFCL": "CFCL",
}
# Codes the bank-wise sheets use that the name list spells differently.
_NAME_OVERRIDES = {"Central": ("Central Finance Limited", "Finance Company")}


class NrbError(RuntimeError):
    pass


# ---------------------------------------------------------------- listing

_ENTRY = re.compile(
    r'href="https://www\.nrb\.org\.np/bfr/[^"]+"[^>]*>\s*(\d{4}-\d{2})\s*\(([^)]*)\)'
    r'.*?href="(https://www\.nrb\.org\.np/contents/uploads/[^"]+\.xlsx?)"',
    re.S)


def list_files(pages=1):
    """[(period, label, url)] newest first, from the first ``pages`` list pages."""
    out, seen = [], set()
    for n in range(1, pages + 1):
        url = LIST_URL if n == 1 else LIST_PAGE_URL.format(n=n)
        try:
            r = requests.get(url, params={"department": "bfr"}, headers=HEADERS, timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise NrbError(f"Could not reach NRB: {exc}") from exc
        if r.status_code == 404:
            break
        if r.status_code != 200:
            raise NrbError(f"NRB list page {n}: HTTP {r.status_code}")
        found = 0
        for period, when, link in _ENTRY.findall(r.text):
            if period in seen:
                continue
            seen.add(period)
            out.append((period, f"{period}({when.strip()})", link))
            found += 1
        if not found:
            break
        if n < pages:
            time.sleep(PAUSE)
    return out


def download(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise NrbError(f"Download failed {url}: {exc}") from exc
    if r.status_code != 200:
        raise NrbError(f"Download failed {url}: HTTP {r.status_code}")
    return r.content


# ---------------------------------------------------------------- parsing

def _num(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return Decimal(str(v))
    s = str(v).strip().replace(",", "")
    if s in ("", "-", "–"):
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def _clean(label):
    """Drop list numbering ("1.", "a.", "7.1.1.2", "e ") and collapse spaces."""
    s = re.sub(r"\s+", " ", str(label)).strip()
    # a bare leading number is only numbering when it has a dot: "1. Cash", not "3 to 6 months"
    s = re.sub(r"^(\d+(\.\d+)+\.?|\d+\.|[a-zA-Z]\.)\s*(?=\S)", "", s)
    s = re.sub(r"^[a-e]\s{1,}(?=[A-Z])", "", s)     # "e  Non Residents"
    return s.strip(" :")


def _indent(label):
    s = str(label).replace("\t", "    ")
    return len(s) - len(s.lstrip(" "))


_MAJOR = re.compile(r"^\d+\.\s")             # "1.   Interest Expense" at column 0, not "1.1"
_DOTTED = re.compile(r"^\s*(\d+(?:\.\d+)+)\.?\s")   # "7.1.1  General ..." -> depth from the number
_LETTER = re.compile(r"^\s*[a-zA-Z]\.\s*\S")


def _level(raw, sheet, xl_indent):
    """Nesting depth of a line; -1 is a top-level line.

    NRB nests lines three ways, none of them consistently: dotted numbering
    (7.1.1 under 7.1), letter items (a., b. under the line above) and leading
    spaces / Excel cell indent. Numbering wins where present. The loan sheet has
    only two depths but mixes spaces and Excel indent at random, so there any
    indent at all means "child".
    """
    s = str(raw)
    m = _DOTTED.match(s)
    if m:
        return 0.1 * len(m.group(1).split("."))     # 4.1 = 0.2, 7.1.1 = 0.3: above any spaced child
    spaces = _indent(s)
    if sheet == "LOAN":
        return 1 if (spaces or xl_indent) else 0
    return spaces + (0.5 if _LETTER.match(s) else 0)


def _kind(rows):
    """Which bank-wise sheet this is, or None."""
    labels = " | ".join(str(c) for r in rows[:12] for c in r if isinstance(c, str)).lower()
    if "bfi name" not in labels and "bank name" not in labels:
        return None
    if "capital fund" in labels:
        return "BS"
    if "interest expense" in labels:
        return "PL"
    if "sector wise" in labels:
        return "LOAN"
    return None


def parse_bankwise(rows, kind, indents=None):
    """{code: [(position, path, value)]} for one bank-wise sheet.

    ``indents`` (optional) is the Excel cell indent of each row's label cell.
    """
    head_i = next(i for i, r in enumerate(rows[:12])
                  if any(isinstance(c, str) and c.strip().lower() in ("bfi name", "bank name") for c in r))
    head = rows[head_i]
    label_col = next(j for j, c in enumerate(head)
                     if isinstance(c, str) and c.strip().lower() in ("bfi name", "bank name"))
    codes = {j: str(c).strip() for j, c in enumerate(head)
             if j > label_col and c not in (None, "") and str(c).strip()}
    sn_col = label_col - 1 if label_col > 0 else None

    out = {c: [] for c in codes.values()}
    section, stack, pos, used = "", [], 0, set()
    for ri in range(head_i + 1, len(rows)):
        r = list(rows[ri]) + [None] * (max(codes) + 1 - len(rows[ri]))
        xl_indent = (indents[ri] if indents and ri < len(indents) else 0) or 0
        raw = r[label_col]
        sn = r[sn_col] if sn_col is not None else None
        if (raw is None or not str(raw).strip()) and isinstance(sn, str) and sn.strip():
            raw = sn                                  # "TOTAL Liabilities" sits in the S.N. column
        if raw is None or not str(raw).strip():
            continue
        label = _clean(raw)
        if not label or label.lower().startswith(("note", "*", "#")):
            continue
        values = {code: _num(r[j]) for j, code in codes.items()}
        if all(v is None for v in values.values()):
            # a value-less line is a section heading ("Liabilities", "Sector Wise")
            section, stack = label, []
            continue

        major = (isinstance(sn, (int, float)) and not isinstance(sn, bool)) \
            or bool(_MAJOR.match(str(raw))) or label.lower().startswith("total")
        level = -1 if major else _level(raw, kind, xl_indent)
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, label))
        path = " / ".join(([section] if section else []) + [s[1] for s in stack])
        if path in used:                       # never let two lines share a key
            path = f"{path} #{pos}"
        used.add(path)
        for code, v in values.items():
            out[code].append((pos, path[:255], v))
        pos += 1
    return out


def _norm_name(s):
    s = str(s or "").lower().replace("&", " and ")
    s = re.sub(r"\b(limited|ltd|co|company|the|bittiya|sanstha|sastha|sanatha|bitiya)\b", " ", s)
    return re.sub(r"[^a-z0-9]", "", s)


def parse_names(rows):
    """{code: (full_name, group)} from the name-list sheet."""
    out, group = {}, ""
    for r in rows:
        cells = [c for c in r if c not in (None, "")]
        text = " ".join(str(c) for c in cells).lower()
        for key, name in _GROUPS:
            if key in text and len(cells) <= 2:
                group = name
        # rows hold one or two (SN, Full Name, Short Name) triples
        r = list(r)
        for j in range(len(r) - 2):
            sn, full, code = r[j], r[j + 1], r[j + 2]
            if isinstance(sn, (int, float)) and sn and isinstance(full, str) and isinstance(code, str) \
                    and len(full.strip()) > 6 and code.strip() and full.strip() != code.strip():
                out[code.strip()] = (full.strip(), group)
    return out


def parse_workbook(content):
    """{"sheets": {kind: {code: [...]}} , "names": {code: (name, group)}}."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    sheets, names = {}, {}
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            continue
        kind = _kind(rows)
        if kind and kind not in sheets:
            indents = None
            if kind == "LOAN":       # the only sheet that nests by Excel indent
                col = next(j for r in rows[:12] for j, c in enumerate(r)
                           if isinstance(c, str) and c.strip().lower() in ("bfi name", "bank name"))
                indents = []
                for cells in ws.iter_rows():
                    try:
                        indents.append(cells[col].alignment.indent if len(cells) > col else 0)
                    except AttributeError:          # EmptyCell carries no style
                        indents.append(0)
            sheets[kind] = parse_bankwise(rows, kind, indents)
            continue
        top = " ".join(str(c) for r in rows[:4] for c in r if isinstance(c, str)).lower()
        if "name list" in top and not names:
            names = parse_names(rows)
    wb.close()
    return {"sheets": sheets, "names": names}


# ---------------------------------------------------------------- storing

def _map_symbols(names):
    """{code: symbol} by full-name match against our company register."""
    from core_analysis.models import CompanyProfile
    by_name = {}
    for sym, name in CompanyProfile.objects.values_list("symbol", "security_name"):
        key = _norm_name(name)
        # prefer an active ordinary share over promoter / debenture lines
        if key and (key not in by_name or len(sym) < len(by_name[key])):
            by_name[key] = sym
    out = {}
    for code, (full, _g) in names.items():
        if code in _SYMBOL_OVERRIDES:
            out[code] = _SYMBOL_OVERRIDES[code]
            continue
        out[code] = by_name.get(_norm_name(full), "")
    return out


def store(period, label, url, parsed):
    from core_analysis.models import NrbBfiMonthly, NrbInstitution, NrbMonthlyFile

    names = dict(parsed["names"])
    if names:
        for code, val in _NAME_OVERRIDES.items():
            names.setdefault(code, val)
        symbols = _map_symbols(names)
        for code, (full, group) in names.items():
            obj, created = NrbInstitution.objects.get_or_create(
                nrb_code=code, defaults={"full_name": full, "group": group,
                                         "symbol": symbols.get(code, "")})
            if not created:
                obj.full_name, obj.group = full, group or obj.group
                if symbols.get(code):
                    obj.symbol = symbols[code]
                obj.save()

    objs, codes = [], set()
    for sheet, by_code in parsed["sheets"].items():
        for code, lines in by_code.items():
            codes.add(code)
            if code not in names:
                NrbInstitution.objects.get_or_create(
                    nrb_code=code, defaults={"symbol": _SYMBOL_OVERRIDES.get(code, "")})
            objs.extend(NrbBfiMonthly(period=period, sheet=sheet, nrb_code=code,
                                      item=path, position=pos, value=v)
                        for pos, path, v in lines)
    with transaction.atomic():
        NrbBfiMonthly.objects.filter(period=period).delete()
        NrbBfiMonthly.objects.bulk_create(objs, batch_size=2000)
        NrbMonthlyFile.objects.update_or_create(
            period=period, defaults={"label": label, "url": url, "rows": len(objs),
                                     "institutions": len(codes)})
    return len(objs), len(codes)


def sync(pages=1, force=False, limit=None, log=print):
    """Load every month on the first ``pages`` list pages not loaded yet.

    One list page holds ten months; ``pages=4`` reaches back ~3 years. Returns
    a stats dict.
    """
    from core_analysis.models import NrbMonthlyFile
    have = set(NrbMonthlyFile.objects.values_list("period", flat=True))
    files = list_files(pages)
    todo = [f for f in files if force or f[0] not in have]
    if limit:
        todo = todo[:limit]
    stats = {"listed": len(files), "loaded": [], "skipped": [], "errors": []}
    for i, (period, label, url) in enumerate(todo):
        if i:
            time.sleep(PAUSE)
        if not url.lower().endswith(".xlsx"):
            stats["skipped"].append(f"{period}: old .xls format")
            continue
        try:
            parsed = parse_workbook(download(url))
        except Exception as exc:                       # one bad month must not stop the rest
            logger.warning("nrb_monthly: %s failed: %s", period, exc)
            stats["errors"].append(f"{period}: {exc}")
            continue
        if not parsed["sheets"]:
            stats["skipped"].append(f"{period}: no bank-wise sheets found")
            continue
        rows, n = store(period, label, url, parsed)
        log(f"  {period}  {rows:>6} rows  {n} institutions  sheets {sorted(parsed['sheets'])}")
        stats["loaded"].append(period)
    return stats


# ---------------------------------------------------------------- cross-check

_FUNDA_SHEETS = {"bfi_balance_sheet": "BS", "bfi_profit_loss": "PL", "bfi_sector_wise": "LOAN"}


def _path_key(path):
    return re.sub(r"[^a-z0-9]", "", "/".join(_clean(p) for p in str(path).split(" / ")).lower())


def crosscheck(period=None, symbol="NIMB"):
    """Compare every parsed line of one bank with funda.aurasrp's copy of it.

    funda republishes the same NRB workbook, usually a month later, so this uses
    the newest month both sides hold (``period`` is the newest we want to check).
    Returns {"period", "compared", "mismatches": [(sheet, path, ours, theirs)]}
    or None when funda has nothing to compare. A mismatch means NRB moved a line
    and the parser needs a look.
    """
    from core_analysis.models import NrbBfiMonthly, NrbInstitution
    code = NrbInstitution.objects.filter(symbol=symbol).values_list("nrb_code", flat=True).first()
    if not code:
        return None
    try:
        d = requests.get(FUNDA_URL, params={"symbol": symbol}, timeout=TIMEOUT).json()
    except Exception as exc:
        logger.info("nrb_monthly: funda cross-check unavailable: %s", exc)
        return None
    tables = [t for t in d.get("tables") or [] if t.get("key") in _FUNDA_SHEETS]
    ours_periods = set(NrbBfiMonthly.objects.filter(nrb_code=code)
                       .values_list("period", flat=True).distinct())
    theirs_periods = {p for t in tables for p in t.get("periods") or []}
    common = sorted(p for p in ours_periods & theirs_periods if not period or p <= period)
    if not common:
        return None
    use = common[-1]
    ours = {(s, _path_key(i)): float(v) for s, i, v in NrbBfiMonthly.objects.filter(
        nrb_code=code, period=use).values_list("sheet", "item", "value") if v is not None}
    compared, bad = 0, []
    for t in tables:
        sheet = _FUNDA_SHEETS[t["key"]]
        for it in t.get("items") or []:
            theirs = ((t.get("values") or {}).get(it.get("key")) or {}).get(use)
            mine = ours.get((sheet, _path_key(it.get("path") or "")))
            if theirs is None or mine is None:
                continue
            compared += 1
            if abs(mine - float(theirs)) > max(0.01, abs(mine) * 0.0005):
                bad.append((sheet, it.get("path"), mine, float(theirs)))
    return {"period": use, "compared": compared, "mismatches": bad}


# ---------------------------------------------------------------- reading

# metric -> (sheet, exact path)
METRICS = {
    "total_assets": ("BS", "Assets / TOTAL ASSETS"),
    "deposits": ("BS", "Liabilities / DEPOSITS"),
    "loans": ("BS", "Assets / LOANS & ADVANCES (Including Bills Purchased)"),
    "capital_fund": ("BS", "Liabilities / CAPITAL FUND"),
    "paid_up": ("BS", "Liabilities / CAPITAL FUND / Paid-up Capital"),
    "retained_earning": ("BS", "Liabilities / CAPITAL FUND / Retained Earning"),
    "borrowings": ("BS", "Liabilities / BORROWINGS"),
    "loan_loss_provision": ("BS", "Liabilities / Other Liabilities / Loan Loss Provision"),
    "interest_suspense": ("BS", "Liabilities / Other Liabilities / Interest Suspense a/c"),
    "investments": ("BS", "Assets / INVESTMENT IN SECURITIES"),
    "liquid_funds": ("BS", "Assets / LIQUID FUNDS"),
    "interest_income_ytd": ("PL", "Income / Interest Income"),
    "interest_expense_ytd": ("PL", "Expenses / Interest Expense"),
    "commission_ytd": ("PL", "Income / Commission and Discount"),
    "staff_expense_ytd": ("PL", "Expenses / Staff Expense"),
    "opex_ytd": ("PL", "Expenses / Office Operating Expenses"),
    "provision_ytd": ("PL", "Expenses / Provision for Risk"),
    "writeback_ytd": ("PL", "Income / Write Back from Provisions for loss"),
    "net_profit_ytd": ("PL", "Expenses / Net Profit"),
    "loan_hydro": ("LOAN", "Sector Wise / Electricity,Gas and Water"),
    "loan_real_estate": ("LOAN", "Product Wise / Real Estate Loan"),
    "loan_margin": ("LOAN", "Product Wise / Margin Nature Loan"),
    "loan_home": ("LOAN", "Product Wise / Residential Personal Home Loan (Up to Rs. 30 million)#"),
    "loan_consumption": ("LOAN", "Sector Wise / Consumption Loans"),
}


def _key_of(sheet, path):
    """Match a stored path to a metric, tolerant of NRB's small label edits."""
    p = re.sub(r"[^a-z/]", "", path.lower())
    for name, (s, target) in METRICS.items():
        if s != sheet:
            continue
        t = re.sub(r"[^a-z/]", "", target.lower())
        if p == t:
            return name
        # home-loan heading changes its limit text ("Up to Rs. 20 million" -> 30)
        if name == "loan_home" and p.startswith("productwise/residentialpersonalhomeloan"):
            return name
    return None


def metrics(nrb_code, periods=None):
    """{period: {metric: value}} plus derived fields, for one institution."""
    from core_analysis.models import NrbBfiMonthly
    qs = NrbBfiMonthly.objects.filter(nrb_code=nrb_code)
    if periods:
        qs = qs.filter(period__in=list(periods))
    out = {}
    for period, sheet, item, value in qs.values_list("period", "sheet", "item", "value"):
        k = _key_of(sheet, item)
        if k and value is not None:
            out.setdefault(period, {})[k] = float(value)
    for period, m in out.items():
        if "interest_income_ytd" in m and "interest_expense_ytd" in m:
            m["nii_ytd"] = m["interest_income_ytd"] - m["interest_expense_ytd"]
        if m.get("deposits") and m.get("loans") is not None:
            m["loan_deposit_pct"] = m["loans"] / m["deposits"] * 100
    return out


def fiscal_month(period):
    """Shrawan (04) is month 1 of the Nepali fiscal year."""
    y, mo = int(period[:4]), int(period[5:7])
    return (mo - 4) % 12 + 1


def _prev_period(period):
    y, mo = int(period[:4]), int(period[5:7])
    return f"{y}-{mo - 1:02d}" if mo > 1 else f"{y - 1}-12"


def monthly_flows(series):
    """Add the month's own P&L (YTD minus the previous month's YTD) to each period.

    Shrawan is the first month of the fiscal year, so its YTD is already the month.
    """
    for period, m in series.items():
        prev = series.get(_prev_period(period)) if fiscal_month(period) > 1 else {}
        for key in ("net_profit_ytd", "nii_ytd", "provision_ytd", "interest_income_ytd"):
            if key not in m:
                continue
            if fiscal_month(period) == 1:
                m[key.replace("_ytd", "_month")] = m[key]
            elif prev and key in prev:
                m[key.replace("_ytd", "_month")] = m[key] - prev[key]
    return series


def bank_view(symbol):
    """Everything the Stock 360 NRB card needs for one symbol, or None."""
    from core_analysis.models import NrbInstitution, NrbMonthlyFile
    inst = NrbInstitution.objects.filter(symbol=symbol).first()
    if not inst:
        return None
    series = monthly_flows(metrics(inst.nrb_code))
    if not series:
        return None
    periods = sorted(series)
    latest = periods[-1]
    yoy = f"{int(latest[:4]) - 1}{latest[4:]}"
    labels = dict(NrbMonthlyFile.objects.values_list("period", "label"))
    rows = [dict(period=p, label=labels.get(p, p), **series[p]) for p in periods]
    from core_analysis.services import nrb_kfi
    return {
        "ok": True, "symbol": symbol, "nrb_code": inst.nrb_code, "name": inst.full_name,
        "group": inst.group, "latest": latest, "latest_label": labels.get(latest, latest),
        "yoy_period": yoy if yoy in series else None,
        "rows": rows,
        # quarterly KFI (spread, NPL, CAR...): commercial banks only
        "kfi": nrb_kfi.history(inst.nrb_code),
        "units": "Rs million",
    }


def ranking(period=None, group="Commercial Bank"):
    """Every institution of one group for one month, with YoY growth."""
    from core_analysis.models import NrbInstitution, NrbMonthlyFile
    if not period:
        period = NrbMonthlyFile.objects.values_list("period", flat=True).first()
    if not period:
        return {"ok": False, "error": "No NRB monthly data loaded yet."}
    yoy = f"{int(period[:4]) - 1}{period[4:]}"
    insts = NrbInstitution.objects.all()
    if group:
        insts = insts.filter(group=group)
    from core_analysis.services import nrb_kfi
    # Newest quarterly KFI at or before this month (spread, NPL, CAR). Quarterly, so a
    # month between quarter-ends shows the previous quarter's figures.
    kfi = nrb_kfi.latest_for(insts.values_list("nrb_code", flat=True), period)
    # The banks publish the spread monthly, ahead of NRB: with NRB's newest month on screen show
    # each bank's newest figure (it carries its own month); with an older month, that month's.
    from core_analysis.services import bank_spreads
    newest = NrbMonthlyFile.objects.values_list("period", flat=True).first()
    upto = None if period == newest else period
    symbols = [s or code for s, code in insts.values_list("symbol", "nrb_code")]
    monthly = bank_spreads.latest_for(symbols, upto)
    out = []
    for inst in insts:
        s = metrics(inst.nrb_code, [period, yoy])
        now, then = s.get(period), s.get(yoy) or {}
        if not now:
            continue
        def g(k):
            a, b = now.get(k), then.get(k)
            return (a / b - 1) * 100 if a is not None and b not in (None, 0) and b > 0 else None
        out.append({
            "code": inst.nrb_code, "symbol": inst.symbol, "name": inst.full_name,
            **{k: now.get(k) for k in ("deposits", "loans", "loan_deposit_pct", "net_profit_ytd",
                                       "nii_ytd", "provision_ytd", "loan_loss_provision",
                                       "capital_fund", "total_assets")},
            "deposit_growth": g("deposits"), "loan_growth": g("loans"),
            "profit_growth": g("net_profit_ytd"), "nii_growth": g("nii_ytd"),
            "net_profit_prev_ytd": then.get("net_profit_ytd"),
            **{k: (kfi.get(inst.nrb_code) or {}).get(k)
               for k in ("spread", "npl", "car", "ccar", "base_rate", "cd_ratio")},
            "kfi_period": (kfi.get(inst.nrb_code) or {}).get("period"),
        })
        r, m = out[-1], monthly.get(inst.symbol or inst.nrb_code) or {}
        r["spread_url"] = m.get("spread_url", "")
        for k, per in (("spread", "spread_period"), ("base_rate", "base_period")):
            if m.get(per) and m[per] >= (r["kfi_period"] or ""):
                r[k], r[per] = m[k], m[per]
            else:
                r[per] = r["kfi_period"] if r[k] is not None else None
        r["spread_origin"] = m.get("spread_origin") if r["spread_period"] == m.get("spread_period") else "nrb"
        r["base_origin"] = m.get("base_origin") if r["base_period"] == m.get("base_period") else "nrb"
        r["avg_base_rate"] = m.get("avg_base_rate") if r["base_period"] == m.get("base_period") else None
    out.sort(key=lambda r: -(r.get("total_assets") or 0))
    labels = dict(NrbMonthlyFile.objects.values_list("period", "label"))
    groups = sorted({g for g in NrbInstitution.objects.values_list("group", flat=True) if g})
    kfi_periods = sorted({r["kfi_period"] for r in out if r.get("kfi_period")})
    return {"ok": True, "period": period, "label": labels.get(period, period),
            "kfi_period": kfi_periods[-1] if kfi_periods else None,
            "spread_months": bank_spreads.recent_months(symbols, 6, upto),
            "yoy_period": yoy, "group": group, "groups": groups, "rows": out,
            "periods": list(NrbMonthlyFile.objects.values_list("period", flat=True)),
            "units": "Rs million"}
