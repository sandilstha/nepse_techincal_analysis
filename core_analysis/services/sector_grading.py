"""
sector_grading.py — Sector Grading (Quality + Valuation, 1 = best, 5 = worst).

A database-driven port of the desk's Excel grading workbooks
("<Sector> Grading.xlsx": Data → Scoring → Ranking, tuned on Settings). The
method is reproduced exactly:

  1. Every metric is RANKED across the sector's companies: best = 100,
     worst = 0, ties share the average rank (Excel RANK.AVG). Rank-based, so
     outliers do not distort. A company with no value for a metric scores a
     neutral 50 on it.
  2. F score = weighted average of the Quality metrics; V score = weighted
     average of the Valuation metrics (weights per sector, below).
  3. Each is mapped to a 1–5 scale: grade = 1 + 4 × (1 − score / 100).
  4. FINAL = F grade × 0.7 + V grade × 0.3 → letter grade from the bands, plus a
     plain-language signal from the F / V grades.

Inputs come from the local tables only (no external call):
  * FinancialStatement BS + IS — each company's latest quarter that has BOTH
    statements (amounts Rs '000, income year-to-date);
  * FinancialStatement KS — NPL (lenders), latest published;
  * ProposedDividend — last declared total dividend (bonus + cash, % of face)
    from the two most recent fiscal years, falling back to the KeyStats DPS;
  * NepseDailyStockPrice — latest close (LTP).

Derived exactly as on the workbooks' Data sheet: net profit annualised
(YTD × 4 / quarter), EPS = annualised profit / (paid-up / 100), BV/share =
equity / shares, ROE = EPS / BV, reserves = equity − paid-up, PE / PBV / P/R =
9999 when EPS / BV / reserves ≤ 0 (ranked worst).
"""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import date

from django.core.cache import cache

logger = logging.getLogger(__name__)

CACHE_TTL = 900  # 15 min — statements change on sync, prices once a session.

# ── Grading framework (the workbooks' Settings sheet) ───────────────────────
F_WEIGHT = 0.7                      # final = F × 0.7 + V × 0.3
BANDS = (("A+", 2.0), ("A", 2.5), ("B", 3.0), ("C", 3.5), ("D", 4.0), ("E", 5.0))
SIGNAL_CUTOFF = 2.5                 # grade ≤ this counts as "good"
SENTINEL = 9999.0                   # PE/PBV/P/R when the denominator is ≤ 0

# Metric catalogue: key → (label, better-when, display format).
METRICS = {
    "net_profit":     ("Net Profit (annualised)", "Higher", "rs000"),
    "eps":            ("EPS", "Higher", "num"),
    "roe":            ("ROE", "Higher", "pct"),
    "npl":            ("NPL", "Lower", "pct"),
    "dps":            ("DPS (% of face)", "Higher", "num"),
    "reserve_paidup": ("Reserve / Paidup", "Higher", "x"),
    "distributable":  ("Distributable Profit", "Higher", "rs000"),
    "market_cap":     ("Market Cap (Rs mn)", "Higher", "num"),
    "net_margin":     ("Net Margin", "Higher", "pct"),
    "revenue_growth": ("Revenue Growth YoY", "Higher", "pct"),
    "debt_equity":    ("Debt / Equity", "Lower", "x"),
    "bvps":           ("Net Worth / Share", "Higher", "num"),
    "premium_growth": ("Net Premium Growth YoY", "Higher", "pct"),
    "net_premium":    ("Net Premium (YTD)", "Higher", "rs000"),
    "claims_ratio":   ("Claims Ratio", "Lower", "pct"),
    "pe":             ("PE", "Lower", "x"),
    "pbv":            ("PBV", "Lower", "x"),
    "div_yield":      ("Dividend Yield", "Higher", "pct"),
    "p_r":            ("P/R", "Lower", "x"),
}

_VALUATION = (("pe", 35), ("pbv", 25), ("div_yield", 25), ("p_r", 15))
_CORE = (("net_profit", 15), ("eps", 20), ("roe", 15))


def _bfi(distributable_weight=10):
    return {
        "kind": "bfi",
        "F": _CORE + (("npl", 15), ("dps", 10), ("reserve_paidup", 10),
                      ("distributable", distributable_weight), ("market_cap", 5)),
        "V": _VALUATION,
    }


def _general(*extra):
    return {
        "kind": "general",
        "F": _CORE + (("dps", 10), ("reserve_paidup", 10), ("market_cap", 5)) + extra,
        "V": _VALUATION,
    }


_OPERATING = (("net_margin", 10), ("revenue_growth", 10), ("debt_equity", 10))

# One entry per FinancialStatement sector, matching each sector's workbook.
SECTOR_CONFIG = {
    "Commercial Banks": _bfi(),
    "Development Banks": _bfi(),
    "Finance": _bfi(),
    # MFI statements (NRB format) have no Distributable Profit line → weight 0.
    "Microfinance": _bfi(distributable_weight=0),
    # Hydro departs from the workbook in three ways (UPPER graded A on a
    # Q1×4 EPS of 31 while its real 12-month EPS was ~4 and net worth ~52):
    #  * ttm — profit is the trailing 12 months, not YTD×4/q. Q1 is the wet-
    #    season peak and many hydros lose money through the dry months.
    #  * roe_on_par — ROE uses max(book value, Rs100 par), so accumulated
    #    losses that shrink equity cannot inflate ROE.
    #  * Net worth/share scored (15) and Debt/Equity raised 10 -> 15.
    "Hydro Power": {
        "kind": "general",
        "F": _CORE + (("dps", 10), ("reserve_paidup", 10), ("market_cap", 5),
                      ("net_margin", 10), ("revenue_growth", 10), ("debt_equity", 15), ("bvps", 15)),
        "V": _VALUATION,
        "ttm": True,
        "roe_on_par": True,
    },
    "Hotels And Tourism": _general(*_OPERATING),
    "Manufacturing And Processing": _general(*_OPERATING),
    "Others": _general(*_OPERATING),
    "Tradings": _general(*_OPERATING),   # no workbook — same frame as Others
    "Investment": _general(("net_margin", 10), ("revenue_growth", 10)),
    # Claims ratio is NOT scored for life insurers (maturities/surrenders).
    "Life Insurance": _general(("premium_growth", 15), ("net_premium", 10)),
    "Non Life Insurance": _general(("claims_ratio", 15), ("premium_growth", 10)),
}

# A company whose newest BS+IS quarter is more than this many quarters behind
# the sector's newest is left out (its numbers are no longer comparable).
MAX_QUARTERS_BEHIND = 4

# ── Statement line-item roles (matched on the item_code's descriptive tail) ──
# Each sector prefixes its own codes (cb_bs_310_paid_up_capital,
# hp_bs_100_paid_up_capital, …); the tail after the sort number is stable.
_ROLE_PATTERNS = {
    "paidup": ("paid_up_capital", "share_capital"),
    "reserves": ("reserves_and_surpluses", "reserves_and_surplus", "reserve_and_surplus"),
    "equity": ("total_equity", "shareholders_equity", "capital_and_reserves"),
    "net_profit": ("profit_loss_for_the_period", "net_profit_loss_as_per_profit_or_loss",
                   "net_profit_loss", "net_profit_after_tax", "net_profit"),
    "distributable": ("distributable_profit",),
    "revenue": ("income_from_sale_of_energy", "sales_less_return", "revenue_from_operations",
                "net_earned_premiums", "total_income", "total_operating_income"),
    "net_premium": ("net_earned_premiums",),
    "net_claims": ("net_benefits_and_claims_paid",),
}
# Borrowings are SUMMED across every matching line (some formats split
# current / non-current); the fallbacks cover hydro and hotel layouts.
_BORROWING_PATTERNS = (("borrowings",), ("long_term_liabilities",),
                       ("medium_and_long_term_loans", "short_term_loans"))

# Top-level (no sub-number) balance-sheet equity components other than the
# paid-up capital — summed when a statement carries no total-equity line.
_EQUITY_PART_RE = re.compile(
    r"_bs_\d+_(share_premium|reserves|special_reserves|catastrophe_reserves|"
    r"retained_earnings|other_equity|reserve_and_surplus|reserves_and_surplus)$")

_TAIL_RE = {}


def _tail_re(name):
    rx = _TAIL_RE.get(name)
    if rx is None:
        # "<prefix>_<num>[_<sub>]_<name>" — anchored so "reserves" never matches
        # "catastrophe_reserves" and "net_profit" never matches "..._before_tax".
        rx = re.compile(r"_\d+(?:_\d+)?_" + re.escape(name) + r"$")
        _TAIL_RE[name] = rx
    return rx


def _pick(items, names):
    """First role match in priority order → amount (or None)."""
    for name in names:
        rx = _tail_re(name)
        for code, amt in items.items():
            if rx.search(code):
                return amt
    return None


def _borrowings(items):
    for group in _BORROWING_PATTERNS:
        found = [amt for name in group for code, amt in items.items()
                 if _tail_re(name).search(code)]
        if found:
            return sum(found)
    return None


def _fy_start(fy):
    try:
        return int(str(fy).split("/")[0])
    except (TypeError, ValueError):
        return None


def _prev_fy(fy):
    parts = (fy or "").split("/")
    if len(parts) != 2:
        return None
    try:
        a, b = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    return f"{a - 1}/{b - 1:0{len(parts[1])}d}"


def _qindex(fy, q):
    s = _fy_start(fy)
    return None if s is None else s * 4 + (q - 1)


def _is_aggregate(ticker):
    return bool(ticker) and ticker.upper().endswith(("_MEDIAN", "_N_AVG", "_W_AVG"))


# ── Data loading ────────────────────────────────────────────────────────────
def settle_hotel(items):
    """A hotel's profit for the year to date and its equity, from the report's own lines.

    Two hotels (BANDIPUR, HFIN) give the quarter alone as profit after tax, with the year to date only on the
    before-tax line. One report (CGH, Q1 2083/84) kept the total equity of the quarter before.
    """
    get = lambda n: items.get("ht_" + n)
    after, whole = get("is_420_net_profit_after_tax"), get("is_418_net_profit_loss_before_tax")
    if after and whole and after == get("is_412_net_profit_loss_before_bonus_and_tax") and \
            not get("is_419_provision_for_income_tax_deferred_tax"):
        items["ht_is_420_net_profit_after_tax"] = whole
    capital, reserves = get("bs_102_share_capital"), get("bs_103_reserve_and_surplus")
    if capital and reserves and get("bs_101_capital_and_reserves"):
        items["ht_bs_101_capital_and_reserves"] = capital + reserves
    return items


def _load_statements(sector):
    """{ticker: {(fy, q): {code: amount}}} for BS + IS, quarters 1–4."""
    from core_analysis.models import FinancialStatement

    ck = "sector_grading_fys_" + re.sub(r"\W+", "_", sector)
    fys = cache.get(ck)
    if fys is None:
        fys = sorted(
            {fy for fy in FinancialStatement.objects.filter(sector=sector, fs_type__in=("BS", "IS"))
             .order_by().values_list("fiscal_year_ad", flat=True).distinct() if _fy_start(fy)},
            key=_fy_start,
        )[-3:]   # latest year, its prior year (growth), and one spare
        cache.set(ck, fys, CACHE_TTL)
    rows = (FinancialStatement.objects
            .filter(sector=sector, fs_type__in=("BS", "IS"), fiscal_year_ad__in=fys,
                    quarter__in=(1, 2, 3, 4))
            .values_list("ticker", "fiscal_year_ad", "quarter", "fs_type", "item_code", "amount"))
    data = defaultdict(lambda: defaultdict(dict))
    types = defaultdict(set)
    for t, fy, q, fs, code, amt in rows:
        if _is_aggregate(t):
            continue
        data[t][(fy, q)][code] = float(amt) if amt is not None else None
        types[(t, fy, q)].add(fs)
    return data, types


def _latest_npl(sector, tickers):
    """Latest published NPL ratio (fraction) per ticker from KeyStats."""
    from core_analysis.models import FinancialStatement

    rows = (FinancialStatement.objects
            .filter(sector=sector, fs_type="KS", ticker__in=list(tickers))
            .filter(item_code__regex=r"(npl_to_total_loan|non_performing_loan_npl_to_total_loan)$")
            .values_list("ticker", "fiscal_year_ad", "quarter", "amount"))
    best = {}
    for t, fy, q, amt in rows:
        if amt is None:
            continue
        k = _qindex(fy, q or 4)
        if k is None:
            continue
        if t not in best or k > best[t][0]:
            best[t] = (k, float(amt))
    return {t: v for t, (k, v) in best.items()}


def _latest_dividends(tickers):
    """{ticker: (dps % of face, fiscal year)} — last declared in the two most
    recent fiscal years on record; KeyStats DPS fills the gaps."""
    from core_analysis.models import FundaFundamentalSnapshot, ProposedDividend

    fys = sorted({fy for fy in ProposedDividend.objects.order_by()
                  .values_list("fiscal_year", flat=True).distinct() if _fy_start(fy)},
                 key=_fy_start)
    recent = set(fys[-2:])
    out = {}
    for sym, fy, total in (ProposedDividend.objects
                           .filter(symbol__in=list(tickers), fiscal_year__in=recent)
                           .order_by("symbol", "-fiscal_year", "-announcement_date")
                           .values_list("symbol", "fiscal_year", "total_percent")):
        if sym not in out and total is not None:
            out[sym] = (float(total), fy)
    for sym, ks in FundaFundamentalSnapshot.objects.filter(
            symbol__in=[t for t in tickers if t not in out]).values_list("symbol", "ks"):
        dps = (ks or {}).get("dps")
        if dps:
            out[sym] = (float(dps), "KeyStats")
    return out


PRICE_WINDOW_DAYS = 120   # a stock's latest close is almost always within this


def _recent_closes():
    """{symbol: (date, close)}: each symbol's newest close within PRICE_WINDOW_DAYS of
    the last session. One query shared by every sector (cached briefly), instead of a
    MAX(business_date) GROUP BY over the whole price history per sector."""
    from datetime import timedelta

    from core_analysis.models import NepseDailyStockPrice

    last = (NepseDailyStockPrice.objects.order_by("-business_date")
            .values_list("business_date", flat=True).first())
    if not last:
        return {}
    ck = f"sector_grading_recent_closes_{last}"
    hit = cache.get(ck)
    if hit is not None:
        return hit
    out = {}
    for sym, d, c in (NepseDailyStockPrice.objects
                      .filter(business_date__gte=last - timedelta(days=PRICE_WINDOW_DAYS))
                      .order_by("business_date")
                      .values_list("symbol", "business_date", "close_price")):
        out[sym] = (d, c)                    # ascending, so the newest row wins
    cache.set(ck, out, CACHE_TTL)
    return out


def _latest_prices(tickers):
    from django.db.models import Max

    from core_analysis.models import NepseDailyStockPrice

    recent = _recent_closes()
    latest = {t: recent[t][0] for t in tickers if t in recent}
    closes = {t: recent[t][1] for t in latest}
    # Symbols that have not traded for months: the full-history lookup, for them only.
    missing = [t for t in tickers if t not in recent]
    if missing:
        old = dict(NepseDailyStockPrice.objects.filter(symbol__in=missing)
                   .values_list("symbol").annotate(d=Max("business_date")))
        if old:
            for s_, d, c in (NepseDailyStockPrice.objects
                             .filter(symbol__in=list(old), business_date__in=set(old.values()))
                             .values_list("symbol", "business_date", "close_price")):
                if old.get(s_) == d:
                    latest[s_], closes[s_] = d, c
    if not latest:
        return {}, None
    prices = {s_: float(c) for s_, c in closes.items() if c}
    return prices, max(latest.values())


SHARE_TOLERANCE = 0.03    # a filed and a listed count this close are the same count


def quarter_end(fy, quarter):
    """Last day of a fiscal quarter, to within a day ('2026/27', 1 -> 17 Oct 2026)."""
    y = int(str(fy)[:4])
    return {1: date(y, 10, 17), 2: date(y + 1, 1, 14), 3: date(y + 1, 4, 13)}.get(quarter, date(y + 1, 7, 16))


def share_events(tickers):
    """{ticker: [(ex-date, bonus %, close before, close adjusted)]}: NEPSE's price adjustments, oldest first."""
    from core_analysis.models import PriceAdjustmentEvent
    out = defaultdict(list)
    for t, day, bonus, before, after in PriceAdjustmentEvent.objects.filter(symbol__in=tickers).order_by("ex_date").values_list(
            "symbol", "ex_date", "bonus_percent", "prior_close", "adjusted_prior_close"):
        out[t].append((day, float(bonus or 0), float(before or 0), float(after or 0)))
    return out


def shares_now(filed, listed, face, events, since):
    """(shares today, right shares among them) from the count in a report whose quarter ended on ``since``.

    A bonus adds shares and no money. Right shares are paid for at face value, money a report from before
    the issue cannot show. They count only when NEPSE's price adjustment and its listed shares give the
    same ratio. A bonus counts from its ex-date even where the listed figure is unusable (NGPL)."""
    bonus, right = 1.0, 0.0
    for day, percent, before, after in events:
        if day <= since:
            continue
        if percent:
            bonus *= 1 + percent / 100
        elif after > face:
            right = (1 + right) * (1 + (before - after) / (after - face)) - 1
    plain = filed * bonus
    if listed and right > 0 and abs(listed / (plain * (1 + right)) - 1) <= 0.02:
        return listed, listed - plain
    return max(plain, listed or 0.0), 0.0


def _share_basis(sector, chosen, data):
    """{ticker: (shares '000, preference capital Rs '000, face value, note, right-share money Rs '000)}.

    The share count behind today's price, per company:
      * NEPSE's listed (ordinary) shares, from ``ListedShares`` (weekly sync) — or the
        exchange's market cap / close when a stock is not in that table.
      * The KS block's own ordinary count where filed (banks). When it is well BELOW
        paid-up / face the gap is preference capital (NABIL Rs 5 bn, ADBL 5.4 bn ...),
        which is then also taken out of book value.
      * The larger of listed and filed wins: a bonus listed after the quarter end
        raises the listed count (and the price has already fallen for it), while
        capital raised but not yet listed (KSBBL, Dec 2026) is only in the filing.
      * Right shares issued after the quarter end (NICA 50%, MHL 66%, PRIN 43%, late 2026)
        bring in Rs 100 each that the filing does not have: the last item, for book value.
    """
    from core_analysis.models import FinancialStatement, ListedShares
    from core_analysis.services.morningstar import _latest_nonzero_caps, _par_value

    tickers = list(chosen)
    listed = {s_: n / 1000.0 for s_, n in ListedShares.objects.filter(symbol__in=tickers)
              .values_list("symbol", "listed_shares") if n}
    missing = [t for t in tickers if t not in listed]
    if missing:
        for t, (_cap, sh) in _latest_nonzero_caps(missing).items():
            if sh:
                listed[t] = sh / 1000.0
    ks_shares = {}
    for t, fy, q, amt in (FinancialStatement.objects
                          .filter(sector=sector, fs_type="KS", ticker__in=tickers,
                                  item_code__contains="outstanding_shares")
                          .values_list("ticker", "fiscal_year_ad", "quarter", "amount")):
        if amt and chosen.get(t) == (fy, q):
            ks_shares[t] = float(amt)

    out, events = {}, share_events(tickers)
    for t in tickers:
        face = _par_value(t)
        paidup = _pick(data[t][chosen[t]], _ROLE_PATTERNS["paidup"])
        if not paidup or paidup <= 0:
            continue
        gross = paidup / face
        ks, ls = ks_shares.get(t), listed.get(t)
        pref, notes = 0.0, []
        filed = gross
        if ks and ks < gross * (1 - SHARE_TOLERANCE):
            # The KS count is ordinary shares only; trust it when NEPSE lists the same.
            if not ls or abs(ls / ks - 1) <= SHARE_TOLERANCE or ls > ks:
                pref = paidup - ks * face
                filed = ks
                notes.append(f"Rs {pref / 1e6:,.2f} bn preference capital excluded")
        shares, right = shares_now(filed, ls, face, events[t], quarter_end(*chosen[t]))
        if right:
            notes.append(f"{right / (shares - right) * 100:.0f}% right shares at Rs {face:.0f} since the statement; "
                         f"the Rs {right * face / 1e4:,.1f} crore they bring is added to book value")
        elif shares > filed * (1 + SHARE_TOLERANCE):
            more = shares / filed - 1
            bonus = any(p and abs(p / 100 - more) < 0.01 for _, p, *_ in events[t][-2:])
            notes.append(f"{more * 100:.0f}% {'bonus' if bonus else 'more'} shares listed since the statement")
        if face != 100.0:
            notes.append(f"Rs {face:.0f} face value")
        out[t] = (shares, pref, face, "; ".join(notes), right * face)
    return out


# ── Inputs → metrics (the workbook's Data sheet) ────────────────────────────
def _ratio(num, den):
    if num is None or den is None or den <= 0:
        return None
    return num / den


def company_inputs(items, prior_items, quarter, price, dps, npl, kind,
                   prior_annual=None, ttm=False, roe_on_par=False,
                   shares=None, pref_capital=0.0, face=100.0, raised=0.0):
    """Raw metric values for one company from its statement line items.

    Pure function (no DB) so it is unit-testable. Returns (metrics, inputs)
    or (None, reason) when the core inputs are missing.

    ``ttm``: annual profit = trailing 12 months = this YTD + last FY's full
    year (``prior_annual``, its Q4) − last FY's same-quarter YTD
    (``prior_items``); falls back to YTD×4/q when either is missing.
    ``roe_on_par``: ROE denominator is at least the face value.

    Per-share figures need the ORDINARY share count behind today's price, and
    "paid-up / 100" is that only for a plain Rs 100 company with no recent issue:
      * ``shares`` ('000): the count to use (NEPSE's listed shares, see
        ``_share_basis``). A bonus listed after the quarter end is already in the
        price, so the old count would overstate EPS and understate P/E.
      * ``pref_capital`` (Rs '000): preference capital inside paid-up (six commercial
        banks carry Rs 2-5 bn). It is not ordinary equity, so it leaves book value.
      * ``face``: SHL is Rs 10 and HATHY Rs 50 a share.
      * ``raised`` (Rs '000): paid in for right shares after the quarter end. It is in the
        book value behind today's shares, not in the equity the profit was earned on.
    Left at their defaults the function behaves as the workbook does (paid-up / 100).
    """
    paidup = _pick(items, _ROLE_PATTERNS["paidup"])
    np_ytd = _pick(items, _ROLE_PATTERNS["net_profit"])
    if not paidup or paidup <= 0 or np_ytd is None:
        return None, "no paid-up capital / net profit"
    if not price:
        return None, "no traded price"

    if kind == "bfi":
        reserves = _pick(items, _ROLE_PATTERNS["reserves"]) or 0.0
        equity = paidup + reserves
    else:
        equity = _pick(items, _ROLE_PATTERNS["equity"])
        if not equity:
            # No total-equity line (hydro layouts; insurers in some quarters):
            # equity = paid-up + every top-level equity component on the sheet.
            equity = paidup + sum(
                amt for code, amt in items.items()
                if amt is not None and _EQUITY_PART_RE.search(code))
        reserves = equity - paidup

    pref_capital = min(max(pref_capital or 0.0, 0.0), paidup * 0.6)
    filed_shares = (paidup - pref_capital) / face  # Rs '000 / face → '000 ordinary shares
    shares = shares if shares and shares > 0 else filed_shares
    equity_ord = equity - pref_capital            # book value belonging to ordinary shares
    np_ann, basis = np_ytd * 4.0 / quarter, "annualised"
    if ttm:
        if quarter == 4:
            np_ann, basis = np_ytd, "full year"
        else:
            last_fy = _pick(prior_annual or {}, _ROLE_PATTERNS["net_profit"])
            last_q = _pick(prior_items or {}, _ROLE_PATTERNS["net_profit"])
            if last_fy is not None and last_q is not None:
                np_ann, basis = np_ytd + last_fy - last_q, "trailing 12m"
            else:
                basis = "annualised (no prior-year data)"
    eps = np_ann / shares
    bv = equity_ord / shares
    roe = (eps / max(bv, face) if roe_on_par else eps / bv) if bv > 0 else 0.0
    bv += raised / shares
    dps_v = dps if dps is not None else 0.0       # % of face value

    m = {
        "net_profit": np_ann,
        "eps": eps,
        "roe": roe,
        "dps": dps_v,
        "reserve_paidup": reserves / paidup,
        "bvps": bv,
        "market_cap": shares * price / 1e3,        # Rs mn
        "pe": (price / eps) if eps > 0 else SENTINEL,
        "pbv": (price / bv) if bv > 0 else SENTINEL,
        "p_r": (price / (reserves / shares)) if reserves > 0 else SENTINEL,
        "div_yield": dps_v * face / price,         # % (DPS is a % of face value)
    }
    if kind == "bfi":
        m["npl"] = npl
        m["distributable"] = _pick(items, _ROLE_PATTERNS["distributable"])
    else:
        rev = _pick(items, _ROLE_PATTERNS["revenue"])
        rev_prior = _pick(prior_items or {}, _ROLE_PATTERNS["revenue"])
        prem = _pick(items, _ROLE_PATTERNS["net_premium"])
        prem_prior = _pick(prior_items or {}, _ROLE_PATTERNS["net_premium"])
        claims = _pick(items, _ROLE_PATTERNS["net_claims"])
        borrow = _borrowings(items)
        m["net_margin"] = _ratio(np_ytd, rev)
        m["revenue_growth"] = (rev / rev_prior - 1) if (rev and rev > 0 and rev_prior and rev_prior > 0) else None
        m["premium_growth"] = (prem / prem_prior - 1) if (prem and prem > 0 and prem_prior and prem_prior > 0) else None
        m["net_premium"] = prem
        m["claims_ratio"] = _ratio(claims, prem)
        m["debt_equity"] = None if borrow is None else ((borrow / equity) if equity > 0 else SENTINEL)

    inputs = {"paidup": paidup, "equity": equity, "reserves": reserves, "np_ytd": np_ytd,
              "bv": bv, "price": price, "earnings_basis": basis,
              "shares": shares, "filed_shares": filed_shares, "pref_capital": pref_capital,
              "face": face}
    return m, inputs


# ── Scoring (the workbook's Scoring sheet) ──────────────────────────────────
def _rank_scores(values, better):
    """Excel: (RANK.AVG(x, range, asc if Higher) − 1) / (COUNT − 1) × 100.
    Missing values → 50 (neutral)."""
    present = [(i, v) for i, v in enumerate(values) if v is not None]
    n = len(present)
    out = [50.0] * len(values)
    if n < 2:
        return out
    srt = sorted(v for _, v in present)
    for i, v in present:
        lo = srt.index(v)                               # 0-based first position
        hi = lo + srt.count(v) - 1
        avg_rank_asc = (lo + hi) / 2.0 + 1.0           # RANK.AVG ascending
        rank = avg_rank_asc if better == "Higher" else (n + 1 - avg_rank_asc)
        out[i] = (rank - 1.0) / (n - 1.0) * 100.0
    return out


def _grade(final):
    for label, upto in BANDS:
        if final <= upto:
            return label
    return BANDS[-1][0]


def _signal(fg, vg):
    c = SIGNAL_CUTOFF
    if fg <= c and vg <= c:
        return "Quality + Fair price"
    if fg <= c:
        return "Quality but expensive"
    if vg <= c and fg <= 3:
        return "Value pick"
    if vg <= c:
        return "Cheap but weak"
    if fg <= 3:
        return "Average, pricey"
    return "Weak - avoid"


def score_companies(companies, config):
    """Grade a list of {"ticker", "metrics": {...}} dicts in place and return
    them sorted best-first. Pure — the same arithmetic as the Scoring sheet."""
    groups = {"F": list(config["F"]), "V": list(config["V"])}
    keys = [k for g in ("F", "V") for k, _ in groups[g]]
    scores = {k: _rank_scores([c["metrics"].get(k) for c in companies], METRICS[k][1]) for k in keys}

    for i, c in enumerate(companies):
        c["scores"] = {k: round(scores[k][i], 2) for k in keys}
        for g in ("F", "V"):
            tw = sum(w for _, w in groups[g])
            s = sum(scores[k][i] * w for k, w in groups[g]) / tw if tw else 50.0
            c[g.lower() + "_score"] = s
            c[g.lower() + "_grade"] = 1.0 + 4.0 * (1.0 - s / 100.0)
        c["final"] = c["f_grade"] * F_WEIGHT + c["v_grade"] * (1.0 - F_WEIGHT)
        c["grade"] = _grade(c["final"])
        c["signal"] = _signal(c["f_grade"], c["v_grade"])

    # Size band: Large = top N by market cap, Mid = next N, rest Small;
    # N = one third of the sector (the workbooks' Settings size bands).
    n = max(1, round(len(companies) / 3))
    by_cap = sorted(companies, key=lambda c: -(c["metrics"].get("market_cap") or 0))
    for pos, c in enumerate(by_cap):
        c["size"] = "Large" if pos < n else ("Mid" if pos < 2 * n else "Small")

    companies.sort(key=lambda c: c["final"])
    for r, c in enumerate(companies, 1):
        c["rank"] = r
    return companies


# ── Public entry point ──────────────────────────────────────────────────────
def available_sectors():
    from core_analysis.models import FinancialStatement

    have = set(FinancialStatement.objects.order_by().values_list("sector", flat=True).distinct())
    return [s for s in SECTOR_CONFIG if s in have]


def build_sector_grading(sector):
    config = SECTOR_CONFIG.get(sector)
    if not config:
        return {"ok": False, "error": f"No grading model for {sector}."}
    ck = "sector_grading_v4_" + re.sub(r"\W+", "_", sector)
    hit = cache.get(ck)
    if hit is not None:
        return hit
    try:
        payload = _compute(sector, config)
    except Exception:  # pragma: no cover - never break the desk
        logger.exception("sector grading failed for %s", sector)
        payload = {"ok": False, "error": "Grading engine error."}
    cache.set(ck, payload, CACHE_TTL if payload.get("ok") else 60)
    return payload


def _compute(sector, config):
    from core_analysis.models import CompanyProfile

    data, types = _load_statements(sector)
    # Each company's latest quarter with BOTH a balance sheet and an income statement.
    chosen = {}
    for t, periods in data.items():
        for items in periods.values():
            settle_hotel(items)
        full = [p for p in periods if types[(t, p[0], p[1])] >= {"BS", "IS"}]
        if full:
            chosen[t] = max(full, key=lambda p: _qindex(*p))
    if not chosen:
        return {"ok": False, "error": f"No statements for {sector}."}
    newest = max(_qindex(*p) for p in chosen.values())

    tickers = list(chosen)
    prices, price_date = _latest_prices(tickers)
    divs = _latest_dividends(tickers)
    npl = _latest_npl(sector, tickers) if config["kind"] == "bfi" else {}
    names = dict(CompanyProfile.objects.filter(symbol__in=tickers).values_list("symbol", "security_name"))
    try:
        basis = _share_basis(sector, chosen, data)
    except Exception:  # pragma: no cover - fall back to paid-up / 100
        logger.exception("share basis failed for %s", sector)
        basis = {}

    companies, excluded = [], []
    for t in sorted(tickers):
        fy, q = chosen[t]
        if newest - _qindex(fy, q) > MAX_QUARTERS_BEHIND:
            excluded.append({"ticker": t, "reason": f"stale statements ({fy} Q{q})"})
            continue
        prior = data[t].get((_prev_fy(fy), q), {})
        dps, dps_fy = divs.get(t, (None, None))
        metrics, info = company_inputs(data[t][(fy, q)], prior, q, prices.get(t), dps,
                                       npl.get(t), config["kind"],
                                       prior_annual=data[t].get((_prev_fy(fy), 4)),
                                       ttm=config.get("ttm", False),
                                       roe_on_par=config.get("roe_on_par", False),
                                       shares=basis.get(t, (None,))[0],
                                       pref_capital=basis.get(t, (None, 0.0))[1],
                                       face=basis.get(t, (None, 0.0, 100.0))[2],
                                       raised=basis.get(t, (0.0,))[-1])
        if metrics is None:
            excluded.append({"ticker": t, "reason": info})
            continue
        companies.append({
            "ticker": t, "name": names.get(t, ""), "period": f"{fy} Q{q}",
            "dps_fy": dps_fy, "metrics": metrics, "inputs": info,
            "share_note": basis.get(t, (None, 0.0, 100.0, ""))[3],
        })
    if len(companies) < 2:
        return {"ok": False, "error": (
            f"Only {len(companies)} company in {sector} has usable statements — "
            "grading ranks companies against each other, so it needs at least 2.")}

    score_companies(companies, config)

    def _r(v, nd=4):
        return None if v is None else round(float(v), nd)

    rows = []
    for c in companies:
        rows.append({
            "rank": c["rank"], "ticker": c["ticker"], "name": c["name"], "size": c["size"],
            "period": c["period"], "dps_fy": c["dps_fy"],
            "f_score": _r(c["f_score"], 2), "v_score": _r(c["v_score"], 2),
            "f_grade": _r(c["f_grade"]), "v_grade": _r(c["v_grade"]),
            "final": _r(c["final"]), "grade": c["grade"], "signal": c["signal"],
            "metrics": {k: _r(v, 6) for k, v in c["metrics"].items()},
            "scores": c["scores"],
            "price": c["inputs"]["price"],
            "earnings_basis": c["inputs"].get("earnings_basis"),
            "share_note": c.get("share_note") or "",
        })

    def _label(k):
        if k == "net_profit" and config.get("ttm"):
            return "Net Profit (trailing 12 months)"
        return METRICS[k][0]

    weights = [{"key": k, "label": _label(k), "group": g, "weight": w,
                "better": METRICS[k][1], "fmt": METRICS[k][2]}
               for g in ("F", "V") for k, w in config[g]]
    periods = sorted({r["period"] for r in rows}, reverse=True)
    grade_counts = {b: sum(1 for r in rows if r["grade"] == b) for b, _ in BANDS}
    return {
        "ok": True,
        "sector": sector,
        "kind": config["kind"],
        "periods": periods,
        "price_date": price_date.isoformat() if price_date else None,
        "weights": weights,
        "ttm": bool(config.get("ttm")),
        "roe_on_par": bool(config.get("roe_on_par")),
        "mix": {"F": F_WEIGHT, "V": round(1 - F_WEIGHT, 2)},
        "bands": [{"grade": b, "upto": u} for b, u in BANDS],
        "signal_cutoff": SIGNAL_CUTOFF,
        "grade_counts": grade_counts,
        "rows": rows,
        "excluded": excluded,
    }
