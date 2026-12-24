"""Price simulation with seven models, plus walk-forward backtesting. No Django in here.

Used by the Statistics desk (Forecast tab), ``scripts/stock_forecast.py`` and
``scripts/forecast_backtest.py``.

Conventions
  * Returns are daily LOG returns on the exchange calendar. A session in which the stock did
    not trade carries the last close forward (return 0), so one step is one NEPSE session.
  * Every model is fitted to demeaned returns and simulated around one shared daily drift
    ``m`` (the mean log return). Models therefore differ in how they describe risk, not in
    how optimistic they are. Mean reversion is the exception: its drift is the pull itself.
  * A simulated daily move is capped at the exchange limit unless the cap is switched off.

Model equations (z, w are standard normal; r is the log return)
  gbm       r = m + s z                                    constant volatility
  garch     r = m + sqrt(v) t_nu,  v' = w + a e^2 + b v     volatility clusters, fat tails
  bootstrap r = m + a block of past demeaned returns       no distribution assumed
  merton    r = m - l mj + s z + sum of N ~ Poisson(l) jumps N(mj, sj^2)
  heston    r = m + (th - v)/2 + sqrt(v) z,  v' = v + k (th - v) + x sqrt(v) w,  corr(z, w) = rho
  ou        x' = a + b x + s z,  x = log price, 0 < b < 1   pulled towards a/(1 - b)
  arima     ARIMA(p,1,q) on log price = ARMA(p,q) on r, order by AIC
"""
import math
import warnings

import numpy as np
import pandas as pd
from scipy import optimize, stats

MODELS = {"gbm": "Geometric Brownian Motion", "garch": "GARCH(1,1), Student-t", "bootstrap": "Historical bootstrap",
          "merton": "Merton jump diffusion", "heston": "Heston stochastic volatility", "ou": "Mean reversion (OU)",
          "arima": "ARIMA"}
HORIZONS = (21, 63, 126, 252)
PCTS = (5, 10, 25, 50, 75, 90, 95)
DRIFTS = {"zero": "No drift", "shrunk": "Cautious drift", "hist": "Historical drift"}
MIN_HISTORY = 250                  # sessions needed before anything is fitted
DAILY_LIMIT, INDEX_LIMIT = 0.15, 0.06
BLOCK = 10                         # average bootstrap block, sessions
DRIFT_PRIOR_SD = 0.10              # plausible spread of true yearly drifts, used to shrink the sample mean
SEED = 20832026


# ── Preparation ────────────────────────────────────────────────────────────

def align(close, sessions=None):
    """Closes on every exchange session from the first trade on (last close carried forward)."""
    close = close[close > 0].sort_index()
    close = close[~close.index.duplicated(keep="last")]
    if sessions is None:
        return close
    days = sessions[(sessions >= close.index[0]) & (sessions <= close.index[-1])].union(close.index)
    return close.reindex(days).ffill()


def log_returns(px, limit=DAILY_LIMIT):
    """Daily log returns. A move beyond the daily limit is a data break and becomes 0."""
    r = np.diff(np.log(np.asarray(px, float)))
    r[np.abs(np.expm1(r)) > limit + 0.005] = 0.0
    return r


def drift_of(r, kind, year=230.0):
    """Daily drift (mean log return). ``shrunk`` weights the sample mean by how well it is
    known: w = prior variance / (prior variance + variance of the sample mean)."""
    if kind == "zero":
        return 0.0
    m = float(np.mean(r))
    if kind == "hist":
        return m
    prior = (DRIFT_PRIOR_SD / year) ** 2
    return m * prior / (prior + np.var(r, ddof=1) / len(r))


# ── Fitting: each takes demeaned returns x (and log prices where needed) ────

def fit_gbm(x, logp=None):
    return {"s": float(x.std(ddof=1))}


def fit_garch(x, logp=None):
    from arch import arch_model
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        f = arch_model(x * 100, mean="Zero", vol="GARCH", p=1, q=1, dist="t").fit(disp="off", show_warning=False)
    p = f.params
    a, b, nu = float(p["alpha[1]"]), float(p["beta[1]"]), float(np.clip(p["nu"], 2.5, 200))
    target = float(x.var())
    if a + b > 0.995:                             # keep the variance finite over a year
        a, b = a * 0.995 / (a + b), b * 0.995 / (a + b)
    last = float(f.conditional_volatility[-1] / 100) ** 2
    long_run = float(np.clip(p["omega"] / 1e4 / (1 - a - b), 0.25 * target, 4 * target))
    w = long_run * (1 - a - b)
    return {"w": w, "a": a, "b": b, "nu": nu, "v0": w + a * float(x[-1]) ** 2 + b * last, "long_run": long_run}


def fit_bootstrap(x, logp=None):
    return {"x": x, "block": BLOCK}


def fit_merton(x, logp=None):
    sd = x.std(ddof=1)
    k = np.arange(8)
    lgk = np.array([math.lgamma(i + 1) for i in k])

    def nll(q):
        s, lam, mj, sj = math.exp(q[0]), math.exp(q[1]), q[2] * sd, math.exp(q[3])
        var = s * s + k * sj * sj
        logw = -lam + k * math.log(lam) - lgk - 0.5 * np.log(2 * np.pi * var)
        e = x[:, None] + lam * mj - k * mj
        z = logw - 0.5 * e * e / var
        top = z.max(1)
        return -float(np.sum(top + np.log(np.exp(z - top[:, None]).sum(1))))

    bounds = [(math.log(sd * 0.1), math.log(sd * 1.2)), (math.log(0.002), math.log(1.0)), (-3, 3),
              (math.log(sd * 0.3), math.log(sd * 6))]
    start = [math.log(sd * 0.7), math.log(0.1), 0.0, math.log(sd * 1.8)]
    q = optimize.minimize(nll, start, method="L-BFGS-B", bounds=bounds).x
    return {"s": math.exp(q[0]), "lam": math.exp(q[1]), "mj": float(q[2] * sd), "sj": math.exp(q[3])}


def fit_heston(x, logp=None):
    """Moment calibration from prices alone (NEPSE has no options to calibrate to).
    cov(x2[t], x2[t+j]) = V exp(-k j) gives V = var(v) and k; x^2 = 2 k V / th; and
    cov(x[t], x2[t+1]) = rho x th gives rho."""
    x2 = x * x
    th = float(x2.mean())
    lags = np.arange(1, min(41, len(x) // 5))
    c = np.array([np.mean((x2[:-j] - th) * (x2[j:] - th)) for j in lags]) / th ** 2
    best = None
    for k in np.geomspace(0.01, 1.0, 40):
        g = np.exp(-k * lags)
        amp = float(np.clip(g @ c / (g @ g), 0.02, 0.95))       # 0.95 keeps the Feller condition
        sse = float(np.sum((c - amp * g) ** 2))
        if best is None or sse < best[0]:
            best = (sse, float(k), amp)
    _, k, amp = best
    xi = math.sqrt(2 * k * amp * th)
    rho = float(np.clip(np.mean(x[:-1] * (x2[1:] - th)) / (xi * th), -0.9, 0.9))
    w = 0.94 ** np.arange(len(x))[::-1]
    v0 = float(np.clip((w @ x2) / w.sum(), 0.2 * th, 5 * th))
    return {"k": k, "th": th, "xi": xi, "rho": rho, "v0": v0}


def fit_ou(x, logp):
    a0, a1 = logp[:-1], logp[1:]
    c = np.cov(a0, a1, ddof=1)
    b = float(c[0, 1] / c[0, 0])
    if not 0 < b < 0.9999:                       # no pull found: a random walk is left
        return {"b": 1.0, "a": 0.0, "s": float(x.std(ddof=1)), "level": None, "half_life": None}
    a = float(a1.mean() - b * a0.mean())
    s = float((a1 - a - b * a0).std(ddof=2))
    return {"b": b, "a": a, "s": s, "level": math.exp(a / (1 - b)), "half_life": -math.log(2) / math.log(b)}


def fit_arima(x, logp=None, order=None):
    from statsmodels.tsa.arima.model import ARIMA
    y, best = x * 100, None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for p, q in ([order] if order else [(i, j) for i in range(3) for j in range(3)]):
            try:
                f = ARIMA(y, order=(p, 0, q), trend="n").fit()
            except Exception:
                continue
            if math.isfinite(f.aic) and (best is None or f.aic < best[0]):
                best = (f.aic, p, q, f)
    if best is None:
        return {"p": 0, "q": 0, "ar": [], "ma": [], "s": float(x.std(ddof=1)), "y": [], "e": []}
    _, p, q, f = best
    e = np.asarray(f.resid) / 100
    return {"p": p, "q": q, "ar": [float(v) for v in f.arparams], "ma": [float(v) for v in f.maparams],
            "s": float(math.sqrt(f.params[-1]) / 100), "y": [float(v) for v in x[::-1][:p]],
            "e": [float(v) for v in e[::-1][:q]]}


FIT = {"gbm": fit_gbm, "garch": fit_garch, "bootstrap": fit_bootstrap, "merton": fit_merton, "heston": fit_heston,
       "ou": fit_ou, "arima": fit_arima}


# ── Simulation: (paths, days) of daily log returns ─────────────────────────

def simulate(model, p, days, n, rng, m=0.0, log0=0.0):
    z = rng.standard_normal((days, n))
    if model == "gbm":
        r = m + p["s"] * z
    elif model == "garch":
        t = rng.standard_t(p["nu"], (days, n)) * math.sqrt((p["nu"] - 2) / p["nu"])
        v, r = np.full(n, p["v0"]), np.empty((days, n))
        for i in range(days):
            e = np.sqrt(v) * t[i]
            r[i] = m + e
            v = np.minimum(p["w"] + p["a"] * e * e + p["b"] * v, 25 * p["long_run"])
    elif model == "bootstrap":
        x, size = p["x"], len(p["x"])
        at, r = rng.integers(0, size, n), np.empty((days, n))
        for i in range(days):
            r[i] = m + x[at]
            at = np.where(rng.random(n) < 1 / p["block"], rng.integers(0, size, n), (at + 1) % size)
    elif model == "merton":
        k = rng.poisson(p["lam"], (days, n))
        r = m - p["lam"] * p["mj"] + p["s"] * z + k * p["mj"] + np.sqrt(k) * p["sj"] * rng.standard_normal((days, n))
    elif model == "heston":
        w = p["rho"] * z + math.sqrt(1 - p["rho"] ** 2) * rng.standard_normal((days, n))
        v, r = np.full(n, p["v0"]), np.empty((days, n))
        for i in range(days):                     # Euler scheme, full truncation
            vp = np.maximum(v, 0.0)
            r[i] = m + (p["th"] - vp) / 2 + np.sqrt(vp) * z[i]
            v = v + p["k"] * (p["th"] - vp) + p["xi"] * np.sqrt(vp) * w[i]
    elif model == "ou":
        x, r = np.full(n, log0), np.empty((days, n))
        for i in range(days):
            new = p["a"] + p["b"] * x + p["s"] * z[i]
            r[i], x = new - x, new
    elif model == "arima":
        ys, es, r = [np.full(n, v) for v in p["y"]], [np.full(n, v) for v in p["e"]], np.empty((days, n))
        for i in range(days):
            e = p["s"] * z[i]
            y = e + sum(c * v for c, v in zip(p["ar"], ys)) + sum(c * v for c, v in zip(p["ma"], es))
            r[i] = m + y
            ys, es = ([y] + ys)[:p["p"]], ([e] + es)[:p["q"]]
    else:
        raise ValueError(model)
    return r.T


def apply_limit(r, limit):
    """(capped returns, share of simulated days that hit the cap)."""
    lo, hi = math.log(1 - limit), math.log(1 + limit)
    return np.clip(r, lo, hi), float(np.mean((r < lo) | (r > hi)))


def summarise(prices, start, days, target=None, floor=None):
    """Forecast figures at ``days`` sessions from a (paths, sessions) price array."""
    p, end = prices[:, :days], prices[:, days - 1]
    q = np.percentile(end, PCTS)
    peak = np.maximum(np.maximum.accumulate(p, axis=1), start)
    dd = np.minimum((p / peak).min(1) - 1.0, 0.0)
    out = {"days": days, "pct": [float(v) for v in q], "mean": float(end.mean()), "median": float(q[3]),
           "up": float((end > start).mean()), "down": float((end < start).mean()),
           "upside": float(q[6] / start - 1), "downside": float(q[0] / start - 1),
           "shortfall": float(end[end <= q[0]].mean() / start - 1),
           "mdd": [float(v) for v in np.percentile(dd, (5, 25, 50, 75, 95))]}
    # "touch" = at any close on the way; "end" = on the last day. Already past the level counts as reached.
    if target:
        above = target >= start
        out["target"] = {"touch": float(((p.max(1) >= target) if above else (p.min(1) <= target)).mean()),
                         "end": float((end >= target).mean())}
    if floor:
        out["floor"] = {"touch": float((p.min(1) < floor).mean()), "end": float((end < floor).mean())}
    return out, end, dd


def run_models(px, start=None, days=HORIZONS, n=10000, drift="zero", limit=DAILY_LIMIT, cap=True, seed=SEED,
               target=None, floor=None, models=None, year=230.0):
    """Fit and simulate. ``px``: closes on the exchange calendar (see ``align``).
    Returns {model: {params, hit, horizons, fan, sample, ends, dds}}."""
    px = np.asarray(px, float)
    r = log_returns(px, limit)
    x, logp = r - r.mean(), np.log(px)
    start, m, longest = float(start or px[-1]), drift_of(r, drift, year), max(days)
    out = {}
    for i, key in enumerate(MODELS):
        if models and key not in models:
            continue
        rng = np.random.default_rng([seed, i])    # each model has its own repeatable stream
        p = FIT[key](x, logp)
        raw = simulate(key, p, longest, n, rng, m, math.log(start))
        sim, hit = apply_limit(raw, limit)
        prices = start * np.exp(np.cumsum(sim if cap else raw, axis=1))
        rows, ends, dds = {}, {}, {}
        for d in days:
            rows[d], ends[d], dds[d] = summarise(prices, start, d, target, floor)
        out[key] = {"params": {k: v for k, v in p.items() if k != "x"}, "hit": hit, "horizons": rows,
                    "fan": np.percentile(prices, PCTS, axis=0), "sample": prices[:40].copy(), "ends": ends, "dds": dds}
    return out, m


# ── History ────────────────────────────────────────────────────────────────

def describe(px, year=230.0, limit=DAILY_LIMIT):
    """Return statistics and the tests that show which model features the data support."""
    from statsmodels.stats.diagnostic import acorr_ljungbox, het_arch
    from statsmodels.tsa.stattools import acf, adfuller, kpss
    px = np.asarray(px, float)
    r = log_returns(px, limit)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        tests = {"jb": float(stats.jarque_bera(r).pvalue),
                 "lb": float(acorr_ljungbox(r, lags=[10])["lb_pvalue"].iloc[0]),
                 "lb2": float(acorr_ljungbox(r ** 2, lags=[10])["lb_pvalue"].iloc[0]),
                 "arch": float(het_arch(r, nlags=10)[1]),
                 "adf_price": float(adfuller(np.log(px), autolag="AIC")[1]), "adf_ret": float(adfuller(r, autolag="AIC")[1]),
                 "kpss_ret": float(kpss(r, regression="c", nlags="auto")[1])}
        ac, ac2 = acf(r, nlags=20)[1:], acf(r ** 2, nlags=20)[1:]
    peak = np.maximum.accumulate(px)
    sd = r.std(ddof=1)
    return {"n": len(r), "mean": float(r.mean()), "sd": float(sd), "ann_ret": float(math.expm1(r.mean() * year)),
            "ann_vol": float(sd * math.sqrt(year)), "drift_se": float(sd / math.sqrt(len(r)) * year),
            "skew": float(stats.skew(r, bias=False)), "kurt": float(stats.kurtosis(r, bias=False)),
            "mdd": float((px / peak - 1).min()), "zero": float((r == 0).mean()), "tests": tests,
            "acf": [float(v) for v in ac], "acf2": [float(v) for v in ac2]}


# ── Walk-forward backtest ──────────────────────────────────────────────────

def backtest(px, dates, min_train=400, step=21, n=2000, limit=DAILY_LIMIT, horizons=HORIZONS, seed=SEED, year=230.0):
    """Every ``step`` sessions, refit on the past only, simulate, and compare with what followed.

    Returns a list of rows: (date, horizon, model, actual log return, seven simulated log-return
    percentiles with no drift, {drift kind: daily drift}). Percentiles for another drift are the same
    numbers plus drift x horizon, so one run scores all three drift choices."""
    px = np.asarray(px, float)
    logp, rows, order = np.log(px), [], None
    hmin = min(horizons)
    # counted back from the newest session, so every stock is tested on the same dates
    origins = range(len(px) - 1 - hmin, min_train - 1, -step)[::-1]
    for count, i in enumerate(origins):
        past = px[:i + 1]
        r = log_returns(past, limit)
        if r.std() < 1e-4:
            continue
        x = r - r.mean()
        hs = [h for h in horizons if i + h < len(px)]
        drifts = {k: drift_of(r, k, year) for k in DRIFTS}
        for j, key in enumerate(MODELS):
            if key == "arima":                     # order re-chosen about twice a year
                p = fit_arima(x, order=None if count % 6 == 0 or order is None else order)
                order = (p["p"], p["q"])
            else:
                p = FIT[key](x, logp[:i + 1])
            rng = np.random.default_rng([seed, i, j])
            sim, _ = apply_limit(simulate(key, p, max(hs), n, rng, 0.0, logp[i]), limit)
            cum = np.cumsum(sim, axis=1)
            for h in hs:
                rows.append((dates[i], h, key, logp[i + h] - logp[i], np.percentile(cum[:, h - 1], PCTS), drifts))
    return rows


def score(rows, drift="zero"):
    """DataFrame of per-forecast scores. Errors are in % of the starting price.

    loss = mean pinball loss over the seven percentiles: it rewards ranges that are both
    narrow and honest, so it is the score used to rank models. MAE and RMSE only judge the median."""
    taus, out = np.array(PCTS) / 100.0, []
    for date, h, key, actual, q, drifts in rows:
        ratio = np.exp(q + (0.0 if key == "ou" else drifts[drift] * h))
        a = math.exp(actual)
        d = a - ratio
        view = ratio[3] - 1.0
        out.append((date, h, key, 100 * abs(d[3]), (100 * d[3]) ** 2,
                    np.nan if abs(view) < 0.002 or actual == 0 else float((view > 0) == (a > 1)),
                    float(ratio[0] <= a <= ratio[6]), float(ratio[2] <= a <= ratio[4]),
                    100 * float(np.mean(np.maximum(taus * d, (taus - 1) * d))), 100 * abs(a - 1), float(a > 1),
                    float(a < ratio[0])))
    return pd.DataFrame(out, columns=["date", "h", "model", "ae", "se", "dir", "in90", "in50", "loss", "naive", "up", "below5"])
