"""Key Statistics (KS) for a bank whose quarter's KS block has not been filed yet.

The quarterly feed publishes a bank's balance sheet and income statement days or
weeks before its KS block. Morning Star reads per-share figures and regulatory
ratios from KS, so without this a whole sector waits for its slowest filers (on
2026-12-24, 5 of 16 development banks had Q1 BS/IS but no Q1 KS, and the sector
was scored on the previous year's Q4).

What is derived, and how it was checked against the 30 banks that DID file
2026/27 Q1 KS:

  * outstanding shares = (paid-up capital - preference capital) / 100       28/30 exact
  * EPS (annualised)   = YTD net profit x 4/q / shares                      27/30 exact
  * book value / share = (shareholders' equity - preference capital) / shares  28/30 exact
    Preference capital (NABIL Rs 5 bn, ADBL 5.4 bn, SBL 3.5 bn, NMB 3 bn) is read
    off the last filed KS: its ordinary share count against that quarter's
    paid-up / 100. Misses: MBL and SANIMA issued theirs (Rs 3 bn, 2 bn) in the very
    quarter being derived, so no earlier KS shows it; and ADBL's filed EPS (0.78)
    does not follow from its own filed profit and shares (3.05).
  * ROA (TTM)          = trailing-12-month profit / mean(total assets now,
                         same quarter last year)                            29/30 within 0.2 pp
  * ROE (TTM)          = trailing-12-month profit / mean equity over the
                         last five quarter-ends                             25/30 within 0.2 pp, max 0.9 pp
  * revenue, gross profit, net income = interest income, net interest
    income, net profit                                                      30/30 exact

Regulatory ratios (NPL, capital adequacy, provision coverage, spread, base rate,
CD ratio, liquidity, cost of funds) cannot come from BS/IS. For commercial banks
NRB's own quarterly Key Financial Indicators give NPL, CAR, spread, base rate, CD
ratio and net liquidity for the SAME quarter (they match the filed KS to rounding).
Everything else, and every ratio for development banks (NRB publishes no KFI for
them), is carried forward from the bank's latest filed KS and labelled so.

Nothing here is written to the database: the filed statements stay exactly as
filed, and the derived block only lives inside one Morning Star scan.
"""
from __future__ import annotations

import logging
import statistics

logger = logging.getLogger(__name__)

DERIVE_SECTORS = {"Commercial Banks", "Development Banks"}

# KS codes carried forward from the latest filed KS (fragments, as morningstar._find uses).
CARRY_FRAGMENTS = (
    "capital_fund_to_rwa", "npl_to_total", "non_performing", "loan_loss_provision",
    "cost_of_funds", "credit_deposit", "base_rate", "net_interest_spread",
    "net_liquid", "dividend_per_share",
)
# NRB KFI metric (percent) -> KS code fragment it replaces for the same quarter.
KFI_TO_KS = {
    "npl": "npl_to_total_loan",
    "car": "capital_fund_to_rwa",
    "spread": "net_interest_spread",
    "base_rate": "base_rate",
    "cd_ratio": "credit_deposit_ratio",
    "net_liquidity": "net_liquid_asset",
}

NI_EPS = "_net_profit_loss_as_per_profit_or_loss"   # what the feed's EPS is built on
NI_TTM = "_profit_loss_for_the_period"              # what its ROE / ROA are built on


def _f(d, *frags):
    for frag in frags:
        for k, v in (d or {}).items():
            if frag in k and v is not None:
                return v
    return None


def _fy_start(fy):
    try:
        return int(str(fy).split("/")[0])
    except (ValueError, IndexError):
        return None


def _fy_label(start, like):
    """2025 -> '2025/26' in the width of ``like`` ('2026/27' or '2083/2084')."""
    w = len(str(like).split("/")[-1])
    return f"{start}/{str(start + 1)[-w:] if w < 4 else start + 1}"


def _shift(fy, q, n):
    """(fy, q) moved back n quarters."""
    s = _fy_start(fy)
    idx = s * 4 + (q - 1) - n
    return _fy_label(idx // 4, fy), idx % 4 + 1


def kfi_period(fy, q):
    """KFI period (BS 'YYYY-MM' at quarter end) for an AD fiscal year label + quarter.
    2026/27 Q1 -> '2083-06' (Asoj); Q4 -> '2084-03' (Asar)."""
    s = _fy_start(fy)
    if s is None:
        return None
    bs = s + 57
    return {1: f"{bs}-06", 2: f"{bs}-09", 3: f"{bs}-12", 4: f"{bs + 1}-03"}.get(q)


def _load(tickers, periods):
    """{(ticker, fy, q, fs): {code: amount}} for the given periods."""
    from core_analysis.models import FinancialStatement as FS

    out = {}
    fys = sorted({fy for fy, _ in periods})
    for t, fy, q, fs, code, amt in (FS.objects
                                     .filter(ticker__in=list(tickers), fiscal_year_ad__in=fys,
                                             quarter__in={q for _, q in periods}, fs_type__in=("BS", "IS", "KS"))
                                     .values_list("ticker", "fiscal_year_ad", "quarter", "fs_type", "item_code", "amount")):
        if (fy, q) in periods and amt is not None:
            out.setdefault((t, fy, q, fs), {})[(code or "").lower()] = float(amt)
    return out


def _latest_ks(tickers, before):
    """{ticker: ((fy, q), {code: amount})}: each ticker's newest filed KS before ``before``."""
    from core_analysis.models import FinancialStatement as FS

    b_idx = _fy_start(before[0]) * 4 + before[1]
    best = {}
    for t, fy, q, code, amt in (FS.objects.filter(ticker__in=list(tickers), fs_type="KS")
                                .values_list("ticker", "fiscal_year_ad", "quarter", "item_code", "amount")):
        s = _fy_start(fy)
        if s is None or not q or amt is None:
            continue
        idx = s * 4 + q
        if idx >= b_idx:
            continue
        cur = best.get(t)
        if cur is None or idx > cur[0]:
            best[t] = (idx, (fy, q), {})
        if best[t][0] == idx:
            best[t][2][(code or "").lower()] = float(amt)
    return {t: (p, d) for t, (_i, p, d) in best.items()}


def _kfi(tickers, fy, q):
    """{ticker: {metric: fraction}} from NRB KFI for the same quarter (commercial banks)."""
    from core_analysis.models import NrbInstitution, NrbKfi

    period = kfi_period(fy, q)
    if not period:
        return {}
    code_to_sym = dict(NrbInstitution.objects.filter(symbol__in=list(tickers))
                       .values_list("nrb_code", "symbol"))
    out = {}
    for code, metric, v in (NrbKfi.objects.filter(period=period, nrb_code__in=list(code_to_sym),
                                                  metric__in=list(KFI_TO_KS))
                            .values_list("nrb_code", "metric", "value")):
        if v is not None:
            out.setdefault(code_to_sym[code], {})[metric] = float(v) / 100.0
    return out


def derive(sector, tickers, fy, q):
    """{ticker: (ks dict, note)} for ``tickers`` (banks with BS + IS but no KS at fy Q q).

    Tickers whose statements are too incomplete to derive from are left out."""
    if sector not in DERIVE_SECTORS or not tickers:
        return {}
    prefix = "cb" if sector == "Commercial Banks" else "db"
    py = _shift(fy, q, 4)[0]
    five = [_shift(fy, q, n) for n in range(5)]            # this quarter-end and the 4 before
    need = set(five) | {(py, 4), (py, q)}
    st = _load(tickers, need)
    carried = _latest_ks(tickers, (fy, q))
    kfi = _kfi(tickers, fy, q) if sector == "Commercial Banks" else {}

    out = {}
    for t in tickers:
        bs, is_ = st.get((t, fy, q, "BS")), st.get((t, fy, q, "IS"))
        if not bs or not is_:
            continue
        paid = _f(bs, "_paid_up_capital", "share_capital")
        equity = _f(bs, "_shareholders_equity", "total_equity")
        assets = _f(bs, "_total_assets")
        ni_eps = _f(is_, NI_EPS)
        if not paid or paid <= 0 or equity is None or ni_eps is None:
            continue
        # Preference capital sits inside paid-up at six commercial banks (Rs 2-5 bn) and is
        # not ordinary equity. The last filed KS gives the ordinary share count, so the gap
        # between it and that quarter's paid-up / 100 is the preference capital to remove.
        pref = 0.0
        if t in carried:
            (cfy, cq), cks = carried[t]
            c_sh = _f(cks, "outstanding_shares")
            c_paid = _f(st.get((t, cfy, cq, "BS")), "_paid_up_capital", "share_capital")
            if c_sh and c_paid and c_sh < c_paid / 100.0 * 0.97:
                pref = min(c_paid - c_sh * 100.0, paid * 0.6)
        shares = (paid - pref) / 100.0
        equity -= pref
        ks = {
            f"{prefix}_ks_derived_total_revenue_rs_000": _f(is_, "_interest_income"),
            f"{prefix}_ks_derived_gross_profit_rs_000": _f(is_, "_net_interest_income"),
            f"{prefix}_ks_derived_net_income_rs_000": ni_eps,
            f"{prefix}_ks_derived_eps_annualized": ni_eps * 4.0 / q / shares,
            f"{prefix}_ks_derived_book_value_per_share": equity / shares,
            f"{prefix}_ks_derived_outstanding_shares": shares,
        }
        # Trailing twelve months: YTD now + last year's full year - last year's same YTD.
        ni = _f(is_, NI_TTM)
        if ni is not None:
            if q == 4:
                ttm = ni
            else:
                ni_py4 = _f(st.get((t, py, 4, "IS")), NI_TTM)
                ni_pyq = _f(st.get((t, py, q, "IS")), NI_TTM)
                ttm = ni + ni_py4 - ni_pyq if None not in (ni_py4, ni_pyq) else None
            if ttm is not None:
                eqs = [_f(st.get((t, f_, q_, "BS")), "_shareholders_equity", "total_equity") for f_, q_ in five]
                if None not in eqs:
                    ks[f"{prefix}_ks_derived_return_on_equity_ttm"] = ttm / statistics.mean(eqs)
                a_py = _f(st.get((t, py, q, "BS")), "_total_assets")
                if assets and a_py:
                    ks[f"{prefix}_ks_derived_return_on_asset_ttm"] = ttm / ((assets + a_py) / 2.0)

        notes = []
        same_q = kfi.get(t) or {}
        for metric, frag in KFI_TO_KS.items():
            if metric in same_q:
                ks[f"{prefix}_ks_nrb_{frag}"] = same_q[metric]
        if same_q:
            notes.append(f"NPL, CAR and spread from NRB's {kfi_period(fy, q)} indicators")
        if t in carried:
            (cfy, cq), cks = carried[t]
            took = False
            for code, amt in cks.items():
                if any(fr in code for fr in CARRY_FRAGMENTS) and not any(
                        KFI_TO_KS[m] in code for m in same_q):
                    ks[code] = amt
                    took = True
            if took:
                notes.append(f"{'other ratios' if same_q else 'NPL, CAR, spread and DPS'} carried from the {cfy} Q{cq} filing")
        out[t] = ({k: v for k, v in ks.items() if v is not None},
                  f"{fy} Q{q} KS not filed yet: per-share figures and returns derived from the "
                  f"balance sheet and income statement; " + "; ".join(notes) if notes else
                  f"{fy} Q{q} KS not filed yet: derived from the balance sheet and income statement")
    return out


def check(sector, fy, q):
    """Derive KS for banks that DID file it and compare (development aid / audit).
    Returns [(ticker, item, derived, filed)] for items off by more than 1% (0.2 pp for ratios)."""
    from core_analysis.models import FinancialStatement as FS

    filed = {}
    for t, code, amt in FS.objects.filter(sector=sector, fs_type="KS", fiscal_year_ad=fy, quarter=q) \
            .values_list("ticker", "item_code", "amount"):
        if amt is not None:
            filed.setdefault(t, {})[code.lower()] = float(amt)
    got = derive(sector, list(filed), fy, q)
    bad = []
    for t, (ks, _note) in got.items():
        for frag in ("eps_an", "book_value_per_share", "return_on_equity", "return_on_asset",
                     "npl_to_total", "capital_fund_to_rwa", "net_interest_spread"):
            d = next((v for k, v in ks.items() if frag in k and "_ks_" in k
                      and ("derived" in k or "nrb" in k)), None)
            f_ = _f(filed[t], frag)
            if d is None or f_ is None:
                continue
            ratio_like = abs(f_) < 1.5
            off = abs(d - f_) > 0.002 if ratio_like else abs(d / f_ - 1) > 0.01 if f_ else d != 0
            if off:
                bad.append((t, frag, round(d, 4), round(f_, 4)))
    return got, bad
