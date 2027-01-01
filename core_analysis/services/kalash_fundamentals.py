"""Quarterly statements from Kalash Stock, used ahead of the funda.aurasrp figures.

Three steps, all run by ``manage.py sync_kalash``:

1. ``fetch``  - log in to pro.kalashstock.com.np with the account in kalash_stock/.env
   (read here, never printed or logged) and save each company's balance sheet, income
   statement and key financials, five quarters each, exactly as published, in
   ``kalash_statement``. One request a second; read-only calls.
2. ``learn_mapping`` - Kalash names its lines its own way ("Cash & Cash Equivalent"),
   our sector templates have their own item codes. A Kalash line is tied to one of our
   codes when the two carry the same figure for the same company and quarter in at
   least 80% (and 3+) of the quarters both sides have. The map is kept in
   ``computed_result`` (key ``kalash|map``).
3. ``apply`` - copy each mapped Kalash figure into fundamentals_financialstatdbs
   (Kalash first, ours kept as the fallback). A figure is refused, and ours kept, when:
   - the balance sheet does not balance (total assets vs liabilities + equity > 1%);
   - an income statement for Q2-Q4 is lower than the quarter before on most lines
     (Kalash's income statements are year-to-date, so they only grow);
   - it is 10x away from ours, or 0 where ours is not (a unit or typing slip);
   - the newest paid-up capital is off NEPSE's listed shares x Rs 100 while ours fits.
   A quarter we do not have at all is added only when Kalash fills at least half of
   our template for that sector (Kalash's hydro balance sheet, for one, does not).
   Every change and refusal is written to ``kalash_change`` with the old figure, so
   ``sync_kalash --undo`` puts our figures back.
"""
import json
import logging
import re
import time
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

BASE_URL = "https://pro.kalashstock.com.np"
REPORTS = {"BS": "Balance Sheet", "IS": "Income Statement"}
MAP_KEY, MAP_VERSION = "kalash|map", "v1"
PAUSE = 1.0              # seconds between requests
MIN_HITS, MIN_SHARE = 3, 0.8
MIN_FILL = 0.5           # add a quarter we lack only if Kalash fills half our template
REMARK = "Kalash Stock"


# ------------------------------------------------------------------ fetch ----

def _env_file():
    return Path(getattr(settings, "KALASH_ENV_FILE", "") or Path(settings.BASE_DIR) / "kalash_stock" / ".env")


def _credentials():
    from dotenv import dotenv_values
    env = dotenv_values(_env_file())
    # Not os.environ: on Windows USERNAME is the OS account name.
    return env.get("username") or env.get("USERNAME"), env.get("password") or env.get("PASSWORD")


def decode(raw):
    """Kalash wraps the payload in {"result": "<json string>"}, sometimes twice."""
    data = raw
    for _ in range(4):
        if isinstance(data, (bytes, str)):
            try:
                data = json.loads(data)
            except ValueError:
                return None
        elif isinstance(data, dict) and "result" in data:
            data = data["result"]
        else:
            break
    return data


class KalashClient:
    def __init__(self):
        import requests
        self.http = requests.Session()
        self.http.headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
        self.logged_in = False
        self._last = 0.0

    def _wait(self):
        gap = PAUSE - (time.monotonic() - self._last)
        if gap > 0:
            time.sleep(gap)
        self._last = time.monotonic()

    def login(self):
        user, password = _credentials()
        if not user or not password:
            raise RuntimeError(f"Kalash username/password missing from {_env_file()}")
        self.http.cookies.clear()
        self._wait()
        page = self.http.get(BASE_URL + "/account/login?ReturnUrl=%2F", timeout=60)
        token = re.search(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', page.text)
        if not token:
            raise RuntimeError("Kalash login form not found")
        self._wait()
        self.http.post(BASE_URL + "/Account/Login?ReturnUrl=%2F", allow_redirects=False, timeout=60, data={
            "__RequestVerificationToken": token.group(1), "ReturnUrl": "/",
            "UserName": user, "Password": password, "RememberMe": "false"})
        if ".AspNetCore.Identity.Application" not in self.http.cookies:
            raise RuntimeError("Kalash login failed (check the account in kalash_stock/.env)")
        self.logged_in = True

    def get(self, path, **params):
        if not self.logged_in:
            self.login()
        for attempt in range(3):
            self._wait()
            try:
                r = self.http.get(BASE_URL + path, timeout=90, allow_redirects=False,
                                  params={**params, "_": int(time.time() * 1000)},
                                  headers={"X-Requested-With": "XMLHttpRequest",
                                           "Accept": "application/json, text/javascript, */*; q=0.01"})
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(5)
                continue
            if r.status_code == 401 or (r.status_code in (301, 302) and "/account/login" in r.headers.get("location", "").lower()):
                self.login()
                continue
            if r.status_code == 204 or not r.content:
                return None
            r.raise_for_status()
            return decode(r.content)
        return None

    def companies(self):
        rows = self.get("/api/GetAutoCompleteCompanies") or []
        return {r["stockSymbol"]: r["companyId"] for r in rows if r.get("stockSymbol")}

    def report(self, company_id, fs_type, quarters=5):
        common = dict(companyId=company_id, timeline="Quarterly", period="YTD", nature="company",
                      dataSampleCount=quarters, dataPrecision=1000, fiscalYearId=0, quarterNo="",
                      comparisonType="Q2Q")
        if fs_type == "KF":
            return self.get("/api/GetKeyFinancials", **common)
        return self.get("/api/GetFinReport", reportType=REPORTS[fs_type], **common)


def _fy(ad):
    """'2026/2027' -> '2026/27'."""
    m = re.match(r"^(\d{4})/(\d{2,4})$", str(ad or "").strip())
    return f"{m.group(1)}/{m.group(2)[-2:]}" if m else None


def _quarter(q):
    m = re.search(r"([1-4])", str(q or ""))
    return int(m.group(1)) if m else None


def _items(period):
    out = []
    for i in period.get("items") or period.get("financials") or []:
        name = (i.get("itemName") or "").strip()
        if name:
            line = {"name": name, "level": i.get("itemLevel") or 0, "bold": bool(i.get("isBold")),
                "value": i.get("itemValue")}
        if i.get("itemType") and i.get("itemType") != "mapped":
            line["group"] = i["itemType"]
        out.append(line)
    return out


def store(ticker, fs_type, payload):
    """Save one report's quarters; returns how many quarters were new or changed."""
    from core_analysis.models import KalashStatement
    if isinstance(payload, dict):
        payload = [payload] if ("items" in payload or "financials" in payload) else payload.get("data") or []
    changed = 0
    for period in payload or []:
        if not isinstance(period, dict):
            continue
        fy, q = _fy(period.get("fiscalYearAD")), _quarter(period.get("quarterNo"))
        items = _items(period)
        if not fy or not q or not any(i["value"] is not None for i in items):
            continue
        text = json.dumps(items, separators=(",", ":"), ensure_ascii=False)
        row = KalashStatement.objects.filter(ticker=ticker, fs_type=fs_type, fiscal_year_ad=fy, quarter=q).first()
        if row is None:
            KalashStatement.objects.create(ticker=ticker, fs_type=fs_type, fiscal_year_ad=fy, quarter=q, items=text)
            changed += 1
        elif row.items != text:
            row.items = text
            row.save(update_fields=["items", "fetched_at"])
            changed += 1
        else:
            row.save(update_fields=["fetched_at"])
    return changed


def our_tickers():
    """Companies we keep statements for (not the *_INDS_* / OT_* aggregates)."""
    from core_analysis.models import FinancialStatement as FS
    return sorted(t for t in FS.objects.filter(fs_type="BS").values_list("ticker", flat=True).distinct()
                  if t and "_" not in t)


def due_tickers(limit):
    """Daily pick: companies without the newest quarter first, then the longest unchecked."""
    from django.db.models import Max
    from core_analysis.models import KalashStatement
    seen = {r["ticker"]: r for r in KalashStatement.objects.filter(fs_type="BS").values("ticker")
            .annotate(last=Max("fetched_at"), fy=Max("fiscal_year_ad"))}
    newest_q = {}
    for t, fy, q in KalashStatement.objects.filter(fs_type="BS").values_list("ticker", "fiscal_year_ad", "quarter"):
        newest_q[t] = max(newest_q.get(t, ("", 0)), (fy, q))
    top = max(newest_q.values(), default=("", 0))
    epoch = timezone.now() - timezone.timedelta(days=3650)

    def order(t):
        behind = newest_q.get(t, ("", 0)) < top
        last = seen[t]["last"] if t in seen else epoch
        return (not behind, last)
    return sorted(our_tickers(), key=order)[:limit]


def fetch(tickers, client=None, log=print):
    client = client or KalashClient()
    ids = client.companies()
    done = changed = 0
    for n, t in enumerate(tickers, 1):
        cid = ids.get(t)
        if not cid:
            continue
        for fs in ("BS", "IS", "KF"):
            try:
                changed += store(t, fs, client.report(cid, fs))
            except Exception as exc:     # one company must not stop the run
                log(f"  {t} {fs}: {exc.__class__.__name__}")
        done += 1
        if n % 25 == 0:
            log(f"  {n}/{len(tickers)} {t}")
    return done, changed


def import_dir(folder):
    """Load files saved as <TICKER>__{balance-sheet,income-statement,key-financials}.json."""
    kinds = {"balance-sheet": "BS", "income-statement": "IS", "key-financials": "KF"}
    changed = 0
    for f in sorted(Path(folder).glob("*__*.json")):
        t, _, kind = f.stem.partition("__")
        if kind in kinds and f.stat().st_size:
            changed += store(t, kinds[kind], decode(f.read_bytes()))
    return changed


# ---------------------------------------------------------------- mapping ----

def _norm(s):
    return re.sub(r"[^a-z]", "", (s or "").lower().replace("&", "and"))


def _keys(items):
    """Stable key per line: level|name, with #2, #3 for a name repeated at that level."""
    seen = Counter()
    for i in items:
        base = f"{i['level']}|{i['name']}"
        seen[base] += 1
        yield (base if seen[base] == 1 else f"{base}#{seen[base]}"), i


def _sectors(tickers):
    from core_analysis.models import CompanyProfile, FinancialStatement as FS
    out = dict(FS.objects.filter(ticker__in=tickers, fs_type="BS").values_list("ticker", "sector").distinct())
    for t, s in CompanyProfile.objects.filter(symbol__in=[t for t in tickers if t not in out]).values_list("symbol", "sector_name"):
        if s:
            out[t] = s
    return out


def _statements(tickers=None):
    from core_analysis.models import KalashStatement
    qs = KalashStatement.objects.filter(fs_type__in=("BS", "IS"))
    if tickers is not None:
        qs = qs.filter(ticker__in=tickers)
    return [(r.ticker, r.fs_type, r.fiscal_year_ad, r.quarter, json.loads(r.items)) for r in qs]


def _ours(tickers, years):
    from core_analysis.models import FinancialStatement as FS
    out = defaultdict(dict)
    for t, fy, q, fs, code, amt in FS.objects.filter(
            ticker__in=tickers, fiscal_year_ad__in=years, fs_type__in=("BS", "IS"), data_source="PUBLISHED"
    ).values_list("ticker", "fiscal_year_ad", "quarter", "fs_type", "item_code", "amount"):
        out[(t, fy, q, fs)][code] = float(amt) if amt is not None else None
    return out


def learn_mapping(save=True):
    """{sector: {fs: {kalash key: item_code}}} from figures both sides agree on."""
    from core_analysis.services import saved_results
    stmts = _statements()
    tickers = sorted({s[0] for s in stmts})
    sectors = _sectors(tickers)
    ours = _ours(tickers, sorted({s[2] for s in stmts}))
    hits = defaultdict(Counter)          # (sector, fs, kkey) -> Counter(code)
    seen = Counter()                     # (sector, fs, kkey) -> quarters with a figure on both sides
    for t, fs, fy, q, items in stmts:
        mine = ours.get((t, fy, q, fs))
        sector = sectors.get(t)
        if not mine or not sector:
            continue
        by_value = defaultdict(list)
        for code, amt in mine.items():
            if amt:
                by_value[round(amt)].append(code)
        for kkey, i in _keys(items):
            v = i["value"]
            if not v:
                continue
            seen[(sector, fs, kkey)] += 1
            r = round(v)
            for code in set(by_value.get(r, []) + by_value.get(r - 1, []) + by_value.get(r + 1, [])):
                hits[(sector, fs, kkey)][code] += 1
    mapping = defaultdict(lambda: defaultdict(dict))
    picks = []
    for key, counter in hits.items():
        for code, n in counter.items():
            if n >= MIN_HITS and n / seen[key] >= MIN_SHARE:
                picks.append((n, key, code))
    taken = set()
    for n, (sector, fs, kkey), code in sorted(picks, key=lambda p: -p[0]):
        if kkey in mapping[sector][fs] or (sector, fs, code) in taken:
            continue
        mapping[sector][fs][kkey] = code
        taken.add((sector, fs, code))
    plain = {s: {f: dict(m) for f, m in v.items()} for s, v in mapping.items()}
    if save:
        saved_results.save(MAP_KEY, MAP_VERSION, plain)
    return plain


def load_mapping():
    from core_analysis.services import saved_results
    return saved_results.load(MAP_KEY, MAP_VERSION)


# ------------------------------------------------------------------ apply ----

def _find(items, *needles):
    for i in items:
        n = _norm(i["name"])
        if all(x in n for x in needles) and i["value"]:
            return float(i["value"])
    return None


def _repeats(items, previous):
    """True when most figures are the ones of the quarter before (a stale copy)."""
    prev = dict(_keys(previous))
    same = compared = 0
    for kkey, i in _keys(items):
        p = prev.get(kkey)
        if p and i["value"] and p["value"]:
            compared += 1
            same += abs(i["value"] - p["value"]) <= 1
    return compared >= 3 and same >= 0.8 * compared


def statement_problem(fs, items, previous=None, mapping=None, same_year=True):
    """Why a whole Kalash statement should not be used, or '' when it looks sound.

    ``previous`` is Kalash's statement for the quarter before (Q4 of the year
    before for a Q1); the year-to-date rule only applies within one year.
    """
    if previous and _repeats(items, previous):
        return "same figures as the quarter before"
    if fs == "BS":
        assets = _find(items, "totalassets")
        other = _find(items, "total", "liabilit", "equity")
        if assets and other and abs(assets - other) > 0.01 * max(abs(assets), abs(other)):
            return "balance sheet does not balance"
    if fs == "IS" and previous and same_year:
        prev = dict(_keys(previous))
        down = compared = 0
        for kkey, i in _keys(items):
            if mapping is not None and kkey not in mapping:
                continue
            p = prev.get(kkey)
            if p and i["value"] and p["value"] and i["value"] > 0 and p["value"] > 0:
                compared += 1
                down += i["value"] < 0.95 * p["value"]
        if compared >= 3 and down > compared / 2:
            return "lower than the quarter before (should be year-to-date)"
    return ""


def looks_like_full_year(items, last_q4):
    """A Q1 income statement as big as the whole year before it (SMH, Q1 2083/84).

    Three months of depreciation and expenses cannot match twelve; real growth
    lifts income, not every line at once.
    """
    prev = dict(_keys(last_q4))
    big = compared = 0
    for kkey, i in _keys(items):
        p = prev.get(kkey)
        if p and i["value"] and p["value"] and i["value"] > 0 and p["value"] > 0:
            compared += 1
            big += i["value"] > 0.8 * p["value"]
    return compared >= 5 and big > 0.7 * compared


# Hotels whose reports give each quarter alone. Their reserves fall by exactly that much a quarter,
# so the year to date is the sum (sector_grading.settle_hotel).
QUARTER_ALONE = {"BANDIPUR", "HFIN"}

# Kalash's "Reserves and Surplus" leaves out "Other Equity", which our hydro line holds.
# Learned from the many hydros without other equity, it was wrong for those that have it.
NOT_SAME_LINE = {"hp_bs_120_reserves"}

# Lines whose figures never match one for one, so learn_mapping cannot find them. Used only
# to fill a quarter we lack. {sector: {fs: {our code: Kalash keys added, "-" = taken off}}}
FILL_LINES = {
    "Manufacturing And Processing": {
        "BS": {
            "mfg_bs_110_property_plant_and_equipment": ("2|Property, Plant and Equipment",),
            "mfg_bs_111_intangible_assets": ("2|Intangible Assets",),
            "mfg_bs_112_financial_assets": ("2|Investments",),
            "mfg_bs_120_total_non_current_assets": ("1|Total Non-Current Assets",),
            "mfg_bs_143_prepaid_loans_advances_deposits_and_other_receivables": ("2|Prepayments#2", "2|Advances#2"),
            "mfg_bs_145_other_current_assets": ("2|Other Current Assets",),
            "mfg_bs_150_total_current_assets": ("1|Total Current Assets",),
            "mfg_bs_310_secured_loan": ("2|Borrowing",),
            "mfg_bs_313_provisions": ("2|Retirement Benefit Obligation", "2|Provisions and Payables"),
            "mfg_bs_340_trade_and_other_payables": ("2|Trade Payables",),
            "mfg_bs_341_borrowings": ("2|Borrowing#2",),
            "mfg_bs_342_provisions": ("2|Provisions and Payables#2",),
            "mfg_bs_344_other_current_liabilities": ("2|Other Current Liabilities",),
        },
        "IS": {
            "mfg_is_420_total_income": ("0|Revenue from Operation", "0|Other Income"),
            "mfg_is_452_administrative_expenses": ("0|Administrative and Operating Expenses",
                                                   "0|Employee Benefit Expenses"),
            "mfg_is_484_current": ("1|Current Tax",),
            "mfg_is_485_deferred": ("1|Deferred Tax",),
        },
    },
    "Hydro Power": {
        "BS": {
            "hp_bs_120_reserves": ("0|Total Equity", "-0|Paid up Capital"),
            "hp_bs_130_long_term_liabilities": ("0|Total Non Current Liabilities",),
            "hp_bs_140_total_sources_of_funds": ("0|Sources of Fund",),
            "hp_bs_170_net_fixed_assets": ("0|Property Plant and Equipment (Net)", "0|Intangible Assets"),
            "hp_bs_190_investments": ("0|Financial Assets (Investments)",),
            "hp_bs_200_work_in_progress": ("0|Capital Work In Progress",),
            "hp_bs_220_receivables": ("0|Receivables",),
            "hp_bs_230_advances_payments_loans_and_deposits": ("0|Other Current Assets", "0|Financial Assets"),
            "hp_bs_260_short_term_liabilities": ("0|Total Current Liabilities (B)",),
            "hp_bs_280_total_short_term_liabilities": ("0|Total Current Liabilities (B)",),
            "hp_bs_290_application_of_funds": ("0|Application of Fund",),
        },
    },
    "Microfinance": {
        "BS": {
            "mf_bs_120_reserves_and_surplus": ("0|Total Equity", "-1|Share Capital"),
            "mf_bs_170_other_liabilities": ("1|Provisions", "1|Other Liabilities", "1|Deferred Tax Liabilities"),
            "mf_bs_210_cash_and_bank_balance": (
                "1|Cash and Cash Equivalent", "1|Statutory Balances and due from Nepal Rastra Bank",
                "1|Placement with Bank & Financial Institutions"),
            "mf_bs_230_investments": ("1|Investment Securities",),
            "mf_bs_240_loan_and_advances": ("1|Loans and Advances to Customers",
                                            "1|Loan and advances to MFIs & Cooperatives"),
            "mf_bs_260_fixed_assets": ("1|Property and Equipment", "1|Goodwill and Intangible Assets"),
            "mf_bs_280_other_assets": ("1|Current Tax Assets", "1|Deferred Tax Assets", "1|Other Assets"),
        },
    },
}


def fill_lines(sector, fs, items):
    """{our code: figure} for a quarter we lack, from FILL_LINES. Lines Kalash lacks are left out."""
    have = dict(_keys(items))
    out = {}
    for code, keys in FILL_LINES.get(sector, {}).get(fs, {}).items():
        first = have.get(keys[0].lstrip("-"))
        if not first or first["value"] is None:
            continue
        out[code] = round(sum((-1 if k.startswith("-") else 1) * float((have.get(k.lstrip("-")) or {}).get("value") or 0)
                              for k in keys), 4)
    return out


def _figure_problem(new, old):
    if old in (None, 0):
        return ""
    if new == 0:
        return "Kalash shows 0"
    ratio = abs(new / old)
    if ratio > 10 or ratio < 0.1 or (new < 0) != (old < 0) and abs(new - old) > 0.5 * abs(old):
        return "far from ours (10x or sign)"
    return ""


def _previous_year(fy):
    a = int(fy[:4]) - 1
    return f"{a}/{str(a + 1)[-2:]}"


ANCHORS = {"BS": "total_assets", "IS": "net_profit"}


def _anchor_agrees(fs, items, lines, mine):
    """Kalash and ours give the same bottom line (total assets / net profit)."""
    for kkey, i in _keys(items):
        code = lines.get(kkey)
        if code and ANCHORS[fs] in code and i["value"] is not None:
            old = mine.get(code)
            return bool(old) and abs(old - i["value"]) <= max(1, 0.001 * abs(old))
    return False


def _fits_neighbours(new, old, around):
    """Kalash's figure sits with the quarters either side and ours does not.

    For balance-sheet levels and year-to-date lines a neighbour is within 2x in a
    normal company; a figure 10x off its neighbours is the slip, whoever made it.
    """
    import math
    near = [abs(x) for x in around if x]
    if not near or not new or not old:
        return False
    mid = sorted(near)[len(near) // 2]
    off = lambda x: abs(math.log(abs(x) / mid))
    return off(new) < math.log(2) and off(old) > math.log(5)


def _listed_capital(ticker):
    from core_analysis.models import ListedShares
    n = ListedShares.objects.filter(symbol=ticker).values_list("listed_shares", flat=True).first()
    return n / 10 if n else None          # Rs 100 a share, in Rs. '000


def apply(tickers=None, mapping=None, dry_run=False, details=None):
    """Copy mapped Kalash figures into fundamentals_financialstatdbs. Returns counts."""
    from core_analysis.models import FinancialStatement as FS, KalashChange
    from core_analysis.services.funda_financials import _fybs_for

    mapping = mapping if mapping is not None else (load_mapping() or learn_mapping())
    stmts = _statements(tickers)
    if not stmts:
        return Counter()
    names = sorted({s[0] for s in stmts})
    sectors = _sectors(names)
    ours = _ours(names, sorted({s[2] for s in stmts}))
    by_period = {(t, fs, fy, q): items for t, fs, fy, q, items in stmts}
    newest = {}
    for t, fs, fy, q, _ in stmts:
        if fs == "BS":
            newest[t] = max(newest.get(t, ("", 0)), (fy, q))
    old_logs = {(c.ticker, c.fs_type, c.fiscal_year_ad, c.quarter, c.item_code): c
                for c in KalashChange.objects.filter(ticker__in=names)}
    templates, fybs_cache = {}, {}
    counts = Counter()
    now = timezone.now()

    def neighbours(t, fs, fy, q, code):
        """Our figures for the same line one quarter before and after."""
        before = (fy, q - 1) if q > 1 else (_previous_year(fy), 4)
        nxt_fy = f"{int(fy[:4]) + 1}/{str(int(fy[:4]) + 2)[-2:]}"
        after = (fy, q + 1) if q < 4 else (nxt_fy, 1)
        return [ours.get((t, y, n, fs), {}).get(code) for y, n in (before, after)]

    def template(sector, fs):
        if (sector, fs) not in templates:
            rows = {}
            for r in FS.objects.filter(sector=sector, fs_type=fs).values("item_code", "item", "item_name", "sorting_code", "unit"):
                rows.setdefault(r["item_code"], r)
            templates[(sector, fs)] = rows
        return templates[(sector, fs)]

    def log(key, kname, old, new, status, reason=""):
        if details is not None:
            details.append((*key, kname, old, new, status, reason))
        prev = old_logs.get(key)
        first_old = prev.old_amount if prev is not None and prev.status == "applied" else (
            None if old is None else Decimal(str(old)))
        if dry_run:
            return
        KalashChange.objects.update_or_create(
            ticker=key[0], fs_type=key[1], fiscal_year_ad=key[2], quarter=key[3], item_code=key[4],
            defaults={"kalash_item": kname[:255], "old_amount": first_old, "new_amount": Decimal(str(new)),
                      "status": status, "reason": reason[:255]})

    with connection.cursor() as cur:
        cur.execute("SET FOREIGN_KEY_CHECKS=0")
    try:
        for t, fs, fy, q, items in sorted(stmts, key=lambda s: (s[0], s[1], s[2], s[3])):
            sector = sectors.get(t)
            lines = {k: c for k, c in ((mapping.get(sector) or {}).get(fs) or {}).items()
                     if c not in NOT_SAME_LINE}
            if not lines:
                counts["no mapping"] += 1
                continue
            prev_key = (t, fs, fy, q - 1) if q > 1 else (t, fs, _previous_year(fy), 4)
            problem = statement_problem(fs, items, by_period.get(prev_key), lines, same_year=q > 1)
            if not problem and fs == "IS" and q == 1 and by_period.get(prev_key) \
                    and looks_like_full_year(items, by_period[prev_key]):
                problem = "as large as the whole year before (should be three months)"
            if not problem and fs == "IS" and q > 1 and t in QUARTER_ALONE:
                problem = "one quarter alone (should be year-to-date)"
            if problem:
                counts["statements refused"] += 1
            mine = ours.get((t, fy, q, fs), {})
            extra = fill_lines(sector, fs, items) if not mine and not problem else {}
            if not mine and len(set(lines.values()) | set(extra)) < MIN_FILL * len(template(sector, fs)):
                counts["quarters skipped (too few lines)"] += 1
                continue
            anchor_agrees = _anchor_agrees(fs, items, lines, mine)
            capital = _listed_capital(t) if fs == "BS" and newest.get(t) == (fy, q) else None
            figures = [(lines.get(kkey), i["value"], i["name"]) for kkey, i in _keys(items)]
            figures += [(c, v, "worked out from Kalash lines") for c, v in extra.items()
                        if c not in set(lines.values())]
            for code, v, name in figures:
                if code is None or v is None:
                    continue
                v = round(float(v), 4)
                old = mine.get(code)
                if old is not None and abs(old - v) <= 1:
                    counts["same"] += 1
                    continue
                key = (t, fs, fy, q, code)
                reason = problem or _figure_problem(v, old)
                if reason.startswith("far") and _fits_neighbours(v, old, neighbours(t, fs, fy, q, code)):
                    reason = ""          # ours is the odd one out (NICA Q4 total assets)
                if not reason and old and anchor_agrees:
                    reason = "same total as ours, line grouped differently"
                if not reason and capital and ("paidup" in _norm(code) or "sharecapital" in _norm(code)) and old:
                    near = lambda x: abs(x - capital) <= 0.02 * capital
                    if not near(v) and near(old):
                        reason = "paid-up capital off the listed shares"
                if reason:
                    if old is not None:
                        log(key, name, old, v, "rejected", reason)
                        counts["refused"] += 1
                    continue
                if old is None:
                    row = template(sector, fs).get(code)
                    if fy not in fybs_cache:
                        fybs_cache[fy] = _fybs_for(fy)
                    if row is None or fybs_cache[fy] is None:
                        continue
                    if not dry_run:
                        FS.objects.create(
                            sector=sector, fiscal_year_ad=fy, quarter=q, data_source="PUBLISHED", ticker=t,
                            fs_type=fs, item_code=code, item_name=row["item_name"], sorting_code=row["sorting_code"],
                            unit=row["unit"], amount=v, remarks=REMARK, created_at=now,
                            fiscal_year_bs=fybs_cache[fy], item=row["item"])
                    counts["added"] += 1
                else:
                    if not dry_run:
                        FS.objects.filter(ticker=t, fiscal_year_ad=fy, quarter=q, fs_type=fs, item_code=code,
                                          data_source="PUBLISHED").update(amount=v, remarks=REMARK)
                    counts["replaced"] += 1
                log(key, name, old, v, "applied")
    finally:
        with connection.cursor() as cur:
            cur.execute("SET FOREIGN_KEY_CHECKS=1")
    return counts


def apply_symbol(ticker):
    """Re-apply stored Kalash figures after funda.aurasrp rewrote a company. Never raises."""
    try:
        mapping = load_mapping()
        return apply([ticker], mapping) if mapping else Counter()
    except Exception:
        logger.warning("Kalash re-apply failed for %s", ticker, exc_info=True)
        return Counter()


def undo(tickers=None):
    """Put our own figures back wherever Kalash changed them."""
    from core_analysis.models import FinancialStatement as FS, KalashChange
    qs = KalashChange.objects.filter(status="applied")
    if tickers:
        qs = qs.filter(ticker__in=tickers)
    n = 0
    with transaction.atomic():
        for c in qs:
            rows = FS.objects.filter(ticker=c.ticker, fiscal_year_ad=c.fiscal_year_ad, quarter=c.quarter,
                                     fs_type=c.fs_type, item_code=c.item_code, data_source="PUBLISHED")
            if c.old_amount is None:
                rows.filter(remarks=REMARK).delete()
            else:
                rows.update(amount=c.old_amount)
                rows.filter(remarks=REMARK).update(remarks="")
            n += 1
        qs.delete()
    return n
