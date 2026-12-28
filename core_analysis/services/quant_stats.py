"""Return and risk statistics for every NEPSE stock, fund and index (Statistics desk).

Everything is computed from our own tables: ``price_adjusted`` (bonus/rights-adjusted
closes, Nov 2022 onward) and ``nepse_market_indices``.

Sampling follows the portfolio desk so the two never disagree on what a number means:
  * daily closes  - volatility, VaR/CVaR, skew, drawdown, best/worst day
  * ISO-week closes - beta, alpha, correlation, tracking error, capture, Sharpe, Sortino
    (weekly because many scrips do not trade every day, which biases daily betas)
  * ``interval_stats`` repeats beta and the descriptive statistics on daily, weekly,
    AD-month and BS-month returns, so the three betas can be compared side by side

Prices are adjusted for bonus and rights only. Cash dividends are NOT added back, so
returns of high-dividend stocks are understated.
"""
import math

import numpy as np
import pandas as pd
from django.core.cache import cache
from django.db.models import Max, Sum

from core_analysis.services import risk_free, saved_results
from core_analysis.services.bs_calendar import month_number
from core_analysis.services.portfolio_analytics import (
    MIN_WEEKLY_RETURNS, WEEKS_YEAR)

BENCHMARK = "NEPSE INDEX"
PERIODS = {"1Y": 12, "2Y": 24, "3Y": 36, "ALL": None}      # months; None = all history
INDEX_START = pd.Timestamp("2010-01-01")   # older index rows contain misprints (e.g. +48% then -32%)
MIN_DAILY = 60            # daily returns needed before any risk figure is shown
LIMIT = 0.155             # NEPSE's widest daily limit is 15%; a larger move is a data/corporate-action break
ACTIVE_DAYS = 30          # in the screener only if it traded within this many calendar days
FULL_WINDOW = 0.9         # history shorter than 90% of the period is marked "short"
MAX_CORR = 15
CACHE_TTL = 1800
VERSION = 4            # 4: risk-free rate from NRB's 91-day T-bill

# Return intervals: daily, weekly, month (AD), month (BS) -> fewest returns before anything is shown.
INTERVALS = {"D": MIN_DAILY, "W": MIN_WEEKLY_RETURNS, "M": 18, "B": 18}
MIN_VAR99 = 100           # a 1-in-100 loss needs at least 100 returns

TRAILING = [("1D", None), ("1W", pd.DateOffset(weeks=1)), ("1M", pd.DateOffset(months=1)),
            ("3M", pd.DateOffset(months=3)), ("6M", pd.DateOffset(months=6)), ("YTD", "ytd"),
            ("1Y", pd.DateOffset(years=1)), ("3Y", pd.DateOffset(years=3))]

SECTOR_INDEX = {
    "Commercial Banks": "BANKING SUBINDEX", "Development Banks": "DEVELOPMENT BANK INDEX",
    "Finance": "FINANCE INDEX", "Hotels And Tourism": "HOTELS AND TOURISM INDEX",
    "Hydro Power": "HYDROPOWER INDEX", "Investment": "INVESTMENT INDEX", "Life Insurance": "LIFE INSURANCE",
    "Manufacturing And Processing": "MANUFACTURING AND PROCESSING", "Microfinance": "MICROFINANCE INDEX",
    "Mutual Fund": "MUTUAL FUND", "Non Life Insurance": "NON LIFE INSURANCE", "Others": "OTHERS INDEX",
    "Tradings": "TRADING INDEX",
}


# ── Pure helpers (no database) ─────────────────────────────────────────────

def _r(v, nd=2):
    """Round for JSON; NaN/inf become None."""
    return round(float(v), nd) if v is not None and math.isfinite(float(v)) else None


def _pct(v, nd=2):
    return _r(v * 100.0, nd) if v is not None else None


def clean(s):
    """Positive closes, date-ascending. A listing-day placeholder price (a jump beyond
    the daily limit within the first 5 bars) is dropped with everything before it."""
    s = s[s > 0].sort_index()
    s = s[~s.index.duplicated(keep="last")]
    r = s.pct_change().abs().to_numpy()
    early = [i for i in range(1, min(6, len(s))) if r[i] > LIMIT]
    return s.iloc[early[-1]:] if early else s


def weekly(s):
    """Last close of each ISO week."""
    iso = s.index.isocalendar()
    return s.groupby([iso.year.to_numpy(), iso.week.to_numpy()]).last()


def weekly_pair(s, bench):
    """Weekly returns of ``s`` and of the benchmark over the SAME intervals, so a
    week in which the stock did not trade never pairs a long gap with one index week."""
    df = pd.concat([weekly(s), weekly(bench)], axis=1, join="inner", keys=["s", "b"]).sort_index()
    return df.pct_change().dropna()


def _bucket(index, freq):
    """Running number of the day, ISO week (Monday start), AD month or BS month of each date."""
    if freq == "M":
        return index.year.to_numpy() * 12 + index.month.to_numpy()
    if freq == "B":
        return month_number(index)
    days = index.to_numpy().astype("datetime64[D]").astype(int)
    return (days + 3) // 7 if freq == "W" else days


def interval_closes(s, freq, as_of):
    """(interval numbers, last close of each). A month still in progress on ``as_of`` is left
    out: a few days must not count as a monthly return."""
    key, px = _bucket(s.index, freq), s.to_numpy()
    last = np.r_[key[1:] != key[:-1], True]
    key, px = key[last], px[last]
    if freq in ("M", "B"):
        now, following = _bucket(pd.DatetimeIndex([as_of, as_of + pd.offsets.BDay(1)]), freq)
        keep = (key >= 0) & ((key != now) | (now != following))
        key, px = key[keep], px[keep]
    return key, px


def interval_stats(s, bench, freq, as_of=None):
    """Descriptive statistics and beta of one window of closes at one return interval.

    Beta uses interval-matched pairs: if the stock did not trade in an interval, its next
    return and NEPSE's are both measured over the same longer gap."""
    as_of = as_of or s.index[-1]
    key, px = interval_closes(s, freq, as_of)
    x, ends = px[1:] / px[:-1] - 1.0, key[1:]
    if freq == "D":
        ok = np.abs(x) <= LIMIT
    elif freq == "W":
        ok = np.abs(x) <= 1.0
    else:                                      # months holding a data/corporate-action break
        v = s.to_numpy()
        jump = np.r_[False, np.abs(v[1:] / v[:-1] - 1.0) > LIMIT]
        ok = ~np.isin(ends, _bucket(s.index[jump], freq))
    x, ends = x[ok], ends[ok]
    out = {"n": len(x)}
    if len(x) < INTERVALS[freq]:
        return out
    mean, sd, z = x.mean(), x.std(ddof=1), pd.Series(x)
    out.update(mean=_pct(mean, 3), sd=_pct(sd, 3), var=_r(sd ** 2, 8), cv=_r(sd / mean) if mean else None,
               skew=_r(z.skew()) if sd else None, kurt=_r(z.kurt()) if sd else None,
               down=_pct(math.sqrt(np.mean(np.minimum(x, 0.0) ** 2)), 3), var95=_pct(np.percentile(x, 5)),
               var99=_pct(np.percentile(x, 1)) if len(x) >= MIN_VAR99 else None)
    if bench is None or not len(bench):
        return out
    b_key, b_px = interval_closes(bench, freq, as_of)
    both, i, j = np.intersect1d(key, b_key, assume_unique=True, return_indices=True)
    if len(both) < 2:
        return out
    ps, pb = px[i][1:] / px[i][:-1] - 1.0, b_px[j][1:] / b_px[j][:-1] - 1.0
    ok = np.isin(both[1:], ends)
    ps, pb = ps[ok], pb[ok]
    n = len(ps)
    if n < INTERVALS[freq]:
        return out
    vb, vs = pb.var(ddof=1), ps.var(ddof=1)
    if not vb or not vs or np.abs(ps - pb).max() < 1e-12:       # flat price, or NEPSE itself
        return out
    cov = float(np.cov(ps, pb, ddof=1)[0, 1])
    beta, r2 = cov / vb, cov ** 2 / (vb * vs)
    out.update(beta=_r(beta), cov=_r(cov, 8), var_b=_r(vb, 8), corr=_r(cov / math.sqrt(vb * vs)), r2=_pct(r2, 1),
               pairs=n, se=_r(math.sqrt(max(1 - r2, 0.0) * vs / vb / (n - 2))))
    return out


def slice_period(s, months, end=None):
    """Closes inside the window plus the last close on or before its start (the base)."""
    end = end or s.index[-1]
    if months is None:
        return s[s.index <= end], None
    start = end - pd.DateOffset(months=months)
    before = s.index[s.index <= start]
    return s[(s.index >= (before[-1] if len(before) else start)) & (s.index <= end)], start


def drawdown(s):
    return s / s.cummax() - 1.0


def trailing_returns(s, as_of=None):
    """Return from the last close on or before each start date to the latest close.
    ``as_of`` (the newest session) anchors the dates; blank if not listed back then."""
    last, end = float(s.iloc[-1]), as_of or s.index[-1]
    out = {}
    for key, off in TRAILING:
        if off is None:
            # A stock that did not trade in the newest session has no 1-day return.
            base = s.iloc[-2] if len(s) > 1 and s.index[-1] == end else None
        else:
            start = pd.Timestamp(end.year - 1, 12, 31) if off == "ytd" else end - off
            prev = s[s.index <= start]
            base = prev.iloc[-1] if len(prev) else None
        out[key] = _pct(last / float(base) - 1.0) if base else None
    return out


def risk_stats(s, bench, months, sessions_year, as_of=None):
    """All period statistics for one close series. Percent fields are in percent."""
    w, start = slice_period(s, months, as_of)
    out = {"n": max(len(w) - 1, 0)}
    if len(w) < 2:
        return out
    days = (w.index[-1] - w.index[0]).days
    out.update(start=w.index[0].date().isoformat(), end=w.index[-1].date().isoformat(),
               short=bool(start is not None and (w.index[-1] - start).days * FULL_WINDOW > days))
    total = float(w.iloc[-1] / w.iloc[0] - 1.0)
    out["ret"] = _pct(total)
    cagr = (1.0 + total) ** (365.25 / days) - 1.0 if days >= 350 else None
    out["cagr"] = _pct(cagr)

    r = w.pct_change().dropna()
    breaks = int((r.abs() > LIMIT).sum())
    r = r[r.abs() <= LIMIT]
    out["breaks"] = breaks
    dd = drawdown(w)
    out["mdd"], out["dd_now"] = _pct(dd.min()), _pct(dd.iloc[-1])
    out["mdd_date"] = dd.idxmin().date().isoformat()
    if len(r) < MIN_DAILY:
        return out

    x = r.to_numpy()
    sd = x.std(ddof=1)
    out["vol"] = _pct(sd * math.sqrt(sessions_year))
    var = float(np.percentile(x, 5))
    out["var95"], out["cvar95"] = _pct(var), _pct(x[x <= var].mean())
    out["var99"] = _pct(np.percentile(x, 1))
    z = pd.Series(x)
    out["skew"], out["kurt"] = (_r(z.skew()), _r(z.kurt())) if sd else (None, None)
    out["pos_days"] = _pct((x > 0).mean(), 1)
    out["best"], out["best_date"] = _pct(x.max()), r.idxmax().date().isoformat()
    out["worst"], out["worst_date"] = _pct(x.min()), r.idxmin().date().isoformat()
    if cagr is not None and dd.min() < 0:
        out["calmar"] = _r(cagr / abs(dd.min()))

    if bench is None or not len(bench):
        return out
    b = bench[(bench.index >= w.index[0]) & (bench.index <= w.index[-1])]
    sessions = len(b)
    out["traded"] = _pct(min(len(w) / sessions, 1.0), 1) if sessions else None
    p = weekly_pair(w, b)
    p = p[p["s"].abs() <= 1.0]
    if len(p) < MIN_WEEKLY_RETURNS:
        return out
    ws, wb, n = p["s"].to_numpy(), p["b"].to_numpy(), len(p)
    out["weeks"] = n
    a_s = float(np.prod(1 + ws) ** (WEEKS_YEAR / n) - 1.0)
    a_b = float(np.prod(1 + wb) ** (WEEKS_YEAR / n) - 1.0)
    v_s = ws.std(ddof=1) * math.sqrt(WEEKS_YEAR)
    rf = risk_free.rate(w.index[0], w.index[-1])          # 91-day T-bill averaged over the same dates
    out["rf"] = _pct(rf)
    rf_w = (1 + rf) ** (1 / WEEKS_YEAR) - 1
    down = math.sqrt(np.mean(np.minimum(ws - rf_w, 0.0) ** 2)) * math.sqrt(WEEKS_YEAR)
    full_year = days >= 350        # annualising a few months would invent extreme ratios
    if v_s and full_year:
        out["sharpe"] = _r((a_s - rf) / v_s)
    if down and full_year:
        out["sortino"] = _r((a_s - rf) / down)
    active = ws - wb
    te = active.std(ddof=1) * math.sqrt(WEEKS_YEAR)
    var_b = wb.var(ddof=1)
    if te < 1e-9 or not var_b or not v_s:            # the benchmark itself, or a flat price
        return out
    beta = float(np.cov(ws, wb, ddof=1)[0, 1] / var_b)
    corr = float(np.corrcoef(ws, wb)[0, 1])
    out.update(beta=_r(beta), corr=_r(corr), r2=_pct(corr ** 2, 1), te=_pct(te))
    if full_year:
        out.update(alpha=_pct(a_s - (rf + beta * (a_b - rf))), ir=_r((a_s - a_b) / te))
    up, dn = wb > 0, wb < 0
    if up.sum() >= 8 and dn.sum() >= 8:
        out["up_cap"] = _pct(ws[up].mean() / wb[up].mean(), 0)
        out["down_cap"] = _pct(ws[dn].mean() / wb[dn].mean(), 0)
    return out


def monthly_table(s):
    """[{year, months: [12], total}] of calendar-month (AD) returns, newest year first."""
    m = s.groupby([s.index.year, s.index.month]).last()
    r = m.pct_change()
    ye = s.groupby(s.index.year).last()
    yr = ye.pct_change()
    return [{"year": int(y), "months": [_pct(r.get((y, k)), 1) for k in range(1, 13)], "total": _pct(yr.get(y), 1)}
            for y in sorted(ye.index, reverse=True)]


def histogram(r, width=0.5):
    """Daily-return counts in ``width``-percent bins; the two end bins collect the tails."""
    x = r.to_numpy() * 100.0
    edge = 8.0
    edges = np.arange(-edge, edge + width, width)
    counts, _ = np.histogram(np.clip(x, -edge, edge - 1e-9), bins=edges)
    return [{"from": float(a), "to": float(a + width), "n": int(c)} for a, c in zip(edges[:-1], counts)]


# ── Data loading ───────────────────────────────────────────────────────────

def data_state():
    """(newest price date, ...) - changes whenever the prices or indices behind the figures change.

    ``build_adjusted_prices`` deletes and re-inserts rows, so a corrected close moves the
    newest id even though the dates stay the same.
    """
    from core_analysis.models import AdjustedPrice, NepseMarketIndex
    p = AdjustedPrice.objects.aggregate(d=Max("business_date"), i=Max("id"))
    day = NepseMarketIndex.objects.filter(sector_name=BENCHMARK).aggregate(m=Max("business_date"))["m"]
    recent = NepseMarketIndex.objects.filter(business_date__gte=day - pd.Timedelta(days=10)).aggregate(
        s=Sum("close_index"))["s"] if day else None
    return p["d"], p["i"], day, recent


def _key(kind, *parts):
    import hashlib
    raw = "|".join(str(p) for p in (VERSION, *data_state(), *parts))
    return f"quant_stats:{kind}:{hashlib.md5(raw.encode()).hexdigest()}"


def _to_series(rows):
    if not rows:
        return pd.Series(dtype=float)
    d, c = zip(*rows)
    return pd.Series(np.asarray(c, dtype=float), index=pd.to_datetime(list(d)))


def load_indices(names=None):
    from core_analysis.models import NepseMarketIndex
    qs = NepseMarketIndex.objects.filter(business_date__gte=INDEX_START.date())
    if names:
        qs = qs.filter(sector_name__in=names)
    groups = {}
    for name, d, c in qs.order_by("sector_name", "business_date").values_list("sector_name", "business_date", "close_index"):
        groups.setdefault(name, []).append((d, c))
    return {k: clean(_to_series(v)) for k, v in groups.items()}


def load_stocks(symbols=None):
    from core_analysis.models import AdjustedPrice
    qs = AdjustedPrice.objects.all()
    if symbols is not None:
        qs = qs.filter(symbol__in=symbols)
    groups = {}
    for sym, d, c in qs.order_by("symbol", "business_date").values_list("symbol", "business_date", "close_price_adj"):
        groups.setdefault(sym, []).append((d, c))
    return {k: clean(_to_series(v)) for k, v in groups.items()}


def sessions_per_year(bench):
    """NEPSE sessions per year, counted over the last 3 years (about 225-230)."""
    recent = bench[bench.index > bench.index[-1] - pd.DateOffset(years=3)]
    years = (recent.index[-1] - recent.index[0]).days / 365.25 if len(recent) > 1 else 0
    return len(recent) / years if years >= 0.5 else 230.0


def _index_name(name):
    return name.title().replace("Nepse", "NEPSE")


def _universe():
    """Ordinary shares and mutual funds (debentures, promoter and preference shares left out)."""
    from core_analysis.models import CompanyProfile
    return {p["symbol"]: p for p in CompanyProfile.objects.values("symbol", "security_name", "sector_name")
            if p["sector_name"] not in ("Non-Convertible Debentures", "Preference Shares")
            and "promot" not in (p["security_name"] or "").lower()}


# ── Payloads ───────────────────────────────────────────────────────────────

def _row(symbol, name, sector, kind, s, bench, months, spy, as_of):
    year = s[s.index > as_of - pd.DateOffset(years=1)]
    w, _ = slice_period(s, months, as_of)
    b = bench[(bench.index >= w.index[0]) & (bench.index <= w.index[-1])] if len(w) else None
    hi, lo, last = float(year.max()), float(year.min()), float(s.iloc[-1])
    return {"symbol": symbol, "name": name, "sector": sector, "kind": kind, "close": _r(last),
            "date": s.index[-1].date().isoformat(), "hi52": _r(hi), "lo52": _r(lo),
            "pos52": _pct((last - lo) / (hi - lo), 0) if hi > lo else None,
            "trail": trailing_returns(s, as_of),
            "f": {k: interval_stats(w, b, k, as_of) if len(w) > 1 else {"n": 0} for k in INTERVALS}, **risk_stats(s, bench, months, spy, as_of)}


def screen_slot(period):
    """(key, stamp) of the screener result saved in SQL."""
    return f"screen|{period}", saved_results.stamp(VERSION, *data_state())


def screen(period="1Y"):
    """One row per active stock, fund and index: from memory, else from SQL, else calculated and saved."""
    slot, stamp = screen_slot(period)
    key = f"quant_stats:{slot}:{stamp}"
    hit = cache.get(key) or saved_results.load(slot, stamp)
    if hit:
        cache.set(key, hit, CACHE_TTL)
        return hit
    idx = load_indices()
    bench = idx.get(BENCHMARK)
    if bench is None or len(bench) < 2:
        return {"rows": [], "period": period, "as_of": None}
    spy, as_of, months = sessions_per_year(bench), bench.index[-1], PERIODS[period]
    uni = _universe()
    stocks = load_stocks(list(uni))
    if stocks:
        as_of = max(as_of, max(s.index[-1] for s in stocks.values() if len(s)))
    floor = min((s.index[0] for s in stocks.values() if len(s)), default=bench.index[0])
    cutoff = as_of - pd.Timedelta(days=ACTIVE_DAYS)
    rows = []
    for name, s in idx.items():
        s = s[s.index >= floor] if months is None else s       # "ALL" = same span as the stocks
        if len(s) > 1 and s.index[-1] >= cutoff:
            rows.append(_row(name, _index_name(name), "Index", "index", s, bench, months, spy, as_of))
    for sym, s in stocks.items():
        if len(s) > 1 and s.index[-1] >= cutoff:
            p = uni[sym]
            kind = "fund" if p["sector_name"] == "Mutual Fund" else "stock"
            rows.append(_row(sym, p["security_name"], p["sector_name"] or "Others", kind, s, bench, months, spy, as_of))
    out = {"rows": rows, "period": period, "as_of": as_of.date().isoformat(), "floor": floor.date().isoformat(),
           "sessions_year": _r(spy, 0),
           "rf": _pct(risk_free.rate(floor if months is None else as_of - pd.DateOffset(months=months), as_of))}
    cache.set(key, out, CACHE_TTL)
    if rows:
        saved_results.save(slot, stamp, out, as_of.date())
    return out


def resolve(symbol):
    """(kind, canonical symbol, name, sector, closes) or None."""
    from core_analysis.models import CompanyProfile
    symbol = (symbol or "").strip().upper()
    if not symbol:
        return None
    s = load_indices([symbol]).get(symbol)
    if s is not None and len(s) > 1:
        return "index", symbol, _index_name(symbol), "Index", s
    s = load_stocks([symbol]).get(symbol)
    if s is None or len(s) < 2:
        return None
    p = CompanyProfile.objects.filter(symbol=symbol).values("security_name", "sector_name").first() or {}
    return "stock", symbol, p.get("security_name") or symbol, p.get("sector_name") or "", s


def profile(symbol, period="1Y"):
    """Everything the single-security page shows, or None for an unknown symbol."""
    key = _key("profile", symbol.upper(), period)
    hit = cache.get(key)
    if hit:
        return hit
    found = resolve(symbol)
    if not found:
        return None
    kind, sym, name, sector, s = found
    sec_idx = SECTOR_INDEX.get(sector)
    idx = load_indices([BENCHMARK] + ([sec_idx] if sec_idx else []))
    bench = idx.get(BENCHMARK, s)
    spy, months = sessions_per_year(bench), PERIODS[period]
    as_of = max(bench.index[-1], s.index[-1])
    row = _row(sym, name, sector, kind, s, bench, months, spy, as_of)
    w, _ = slice_period(s, months, as_of)
    if len(w) < 2:
        return {**row, "period": period, "series": None, "monthly": monthly_table(s)}

    b = bench[(bench.index >= w.index[0]) & (bench.index <= w.index[-1])]
    frame = pd.DataFrame({"s": w, "b": b}).sort_index().ffill().dropna()
    r = w.pct_change()
    r = r.where(r.abs() <= LIMIT)
    roll = (r.rolling(60, min_periods=45).std() * math.sqrt(spy) * 100).dropna()
    dates = lambda ix: [d.date().isoformat() for d in ix]
    same = sym == BENCHMARK
    payload = {
        **row, "period": period, "as_of": as_of.date().isoformat(), "sector_index": sec_idx,
        "history_from": s.index[0].date().isoformat(), "sessions_year": _r(spy, 0),
        "bench": risk_stats(bench, None, months, spy, as_of) if not same else None,
        "sector_stats": (risk_stats(idx[sec_idx], bench, months, spy, as_of)
                         if sec_idx and sec_idx in idx else None),
        "series": {
            "dates": dates(frame.index),
            "price": [_r(v) for v in frame["s"] / frame["s"].iloc[0] * 100] if len(frame) else [],
            "bench": None if same or not len(frame) else [_r(v) for v in frame["b"] / frame["b"].iloc[0] * 100],
            "dd": [_pct(v) for v in drawdown(frame["s"])],
            "vol_dates": dates(roll.index), "vol": [_r(v) for v in roll],
        },
        "hist": histogram(r.dropna()),
        "monthly": monthly_table(s),
    }
    # Sharpe/Sortino need the weekly pair; the benchmark against itself supplies it.
    if payload["bench"] is not None:
        payload["bench"].update({k: v for k, v in risk_stats(bench, bench, months, spy, as_of).items()
                                 if k in ("sharpe", "sortino")})
    cache.set(key, payload, CACHE_TTL)
    return payload


def correlation(symbols, period="1Y"):
    """Pairwise weekly-return correlation. Cells with too few shared weeks are None."""
    symbols = list(dict.fromkeys(x.strip().upper() for x in symbols if x.strip()))[:MAX_CORR]
    key = _key("corr", ",".join(symbols), period)
    hit = cache.get(key)
    if hit:
        return hit
    idx = load_indices(symbols + [BENCHMARK])
    data = {k: v for k, v in idx.items() if k in symbols}
    data.update(load_stocks([x for x in symbols if x not in data]))
    used = [x for x in symbols if len(data.get(x, ())) > 1]
    as_of = max([data[x].index[-1] for x in used] + [idx[BENCHMARK].index[-1]]) if used and BENCHMARK in idx else None
    win = {x: slice_period(data[x], PERIODS[period], as_of)[0] for x in used}
    n = len(used)
    m, weeks = [[None] * n for _ in used], [[0] * n for _ in used]
    for i in range(n):
        for j in range(i, n):
            p = weekly_pair(win[used[i]], win[used[j]]) if len(win[used[i]]) and len(win[used[j]]) else []
            c = None
            if len(p) >= MIN_WEEKLY_RETURNS and p["s"].std() and p["b"].std():
                c = 1.0 if i == j else _r(np.corrcoef(p["s"], p["b"])[0, 1])
            m[i][j] = m[j][i] = c
            weeks[i][j] = weeks[j][i] = len(p)
    out = {"symbols": used, "missing": [x for x in symbols if x not in used], "matrix": m, "weeks": weeks,
           "period": period, "as_of": as_of.date().isoformat() if as_of is not None else None}
    cache.set(key, out, CACHE_TTL)
    return out
