"""Forecast tab: one stock's simulations, validation figures, plain-language reading, Excel file.

The modelling is in ``price_forecast``; the validation figures come from
``core_analysis/data/forecast_backtest.json`` (written by ``scripts/forecast_backtest.py``).
Only ``for_symbol`` needs Django, so ``scripts/stock_forecast.py`` can also run from a CSV.
"""
import hashlib
import io
import json
import math
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from core_analysis.services import price_forecast as pf

BACKTEST = Path(__file__).resolve().parent.parent / "data" / "forecast_backtest.json"
PATHS = (10000, 20000)
MONTHS = {21: "1 month", 63: "3 months", 126: "6 months", 252: "12 months"}
CACHE_TTL = 1800
VERSION = 3

# One entry per model. "eq" is for the PDF (mathtext), "text" is the same formula for the web page.
NOTES = {
    "gbm": {
        "concept": "The log price takes independent normal steps of constant size. It is the model behind Black-Scholes and the baseline here.",
        "eq": [r"$\ln S_{t+1} = \ln S_t + m + \sigma z_t,\quad z_t \sim N(0,1)$", r"$E[S_T]=S_0\,e^{(m+\sigma^2/2)T},\quad \mathrm{median}=S_0\,e^{mT}$"],
        "text": "ln S(t+1) = ln S(t) + m + σ·z, with z ~ N(0, 1)",
        "how": "Estimate the standard deviation σ of daily log returns, then draw a normal shock for each day and add them up.",
        "data": "Daily closes. About one year gives a usable σ.",
        "assume": "Returns are normal, independent and equally volatile every day.",
        "good": "Simple, fast, few ways to go wrong.",
        "bad": "Misses fat tails, jumps and calm or stormy spells.",
        "use": "A baseline, and rough ranges for 6 to 12 months."},
    "garch": {
        "concept": "Today's variance depends on yesterday's shock and yesterday's variance, so large moves are followed by large moves.",
        "eq": [r"$r_t = m + \varepsilon_t,\quad \varepsilon_t=\sqrt{v_t}\,t_\nu,\quad v_{t+1} = \omega + \alpha\,\varepsilon_t^2 + \beta\,v_t$", r"$\mathrm{long\ run\ variance}=\omega/(1-\alpha-\beta)$"],
        "text": "r = m + √v·t(ν);  v(t+1) = ω + α·ε² + β·v(t)",
        "how": "Fit ω, α, β and the Student-t tail ν by maximum likelihood. Simulate variance and return together, starting from today's variance.",
        "data": "Daily closes, ideally two years or more.",
        "assume": "Volatility returns to a fixed long-run level. Up and down shocks count the same.",
        "good": "Reacts to current volatility and allows fat tails.",
        "bad": "The effect fades within weeks or months. Estimates are unstable on short or thinly traded histories.",
        "use": "Ranges and downside for 1 to 3 months."},
    "bootstrap": {
        "concept": "The future is assembled from pieces of the stock's own past, with no formula for the distribution.",
        "eq": [r"$r_{t+i} = m + (r^{*}_{\tau+i}-\bar r),\quad i=0,\ldots,L-1,\quad L\sim \mathrm{Geometric}(1/10)$"],
        "text": "r = m + (a past return − the average past return), drawn in runs of about 10 sessions",
        "how": "Pick a random past day, copy a run of consecutive returns (10 sessions on average), then jump to another day. Runs keep short-term clustering.",
        "data": "Daily closes, as long and as varied as possible.",
        "assume": "The future resembles the sample period. Nothing worse than the past can happen in a single day.",
        "good": "Keeps the real skew, fat tails and no-trade days.",
        "bad": "Ignores today's volatility. Most history here is from the 10% limit period.",
        "use": "A check on the formula-based models."},
    "merton": {
        "concept": "Normal daily steps plus occasional jumps that arrive at random.",
        "eq": [r"$r_t = m-\lambda\mu_J+\sigma z_t+\sum_{i=1}^{N_t}J_i,\quad N_t\sim \mathrm{Poisson}(\lambda),\ J_i\sim N(\mu_J,\sigma_J^2)$"],
        "text": "r = m − λ·μJ + σ·z + N jumps;  N ~ Poisson(λ), each jump ~ N(μJ, σJ²)",
        "how": "Fit the normal volatility, the jump rate and the jump size by maximum likelihood, then simulate both parts.",
        "data": "Daily closes with enough large moves: two years or more.",
        "assume": "Jumps are independent of each other and of volatility.",
        "good": "Describes sudden moves on news, results or bonus announcements.",
        "bad": "Over months the jumps average out, and it looks like GBM. Daily limits spread one jump over several days.",
        "use": "Short-term gap risk."},
    "heston": {
        "concept": "Volatility is itself random. It wanders around a long-run level and can move with the price.",
        "eq": [r"$d\ln S=(\mu-v/2)\,dt+\sqrt{v}\,dW_1,\quad dv=\kappa(\theta-v)\,dt+\xi\sqrt{v}\,dW_2$", r"$\mathrm{corr}(dW_1,dW_2)=\rho,\quad 2\kappa\theta\geq\xi^2$"],
        "text": "r = m + (θ − v)/2 + √v·z;  v(t+1) = v + κ(θ − v) + ξ√v·w;  corr(z, w) = ρ",
        "how": "NEPSE has no options, so κ, θ, ξ and ρ are matched to how squared returns fade over time and follow price moves. Simulated daily, starting from recent volatility.",
        "data": "Daily closes, three years or more.",
        "assume": "Volatility returns to one level. The shape of today's volatility can be read from past prices.",
        "good": "Starts from current volatility and produces both calm and stormy paths.",
        "bad": "Four parameters from price data alone are uncertain. No sudden jumps.",
        "use": "Ranges and downside at every horizon tested."},
    "ou": {
        "concept": "The log price is pulled back towards an average level, as if by a spring.",
        "eq": [r"$x_{t+1}=a+b\,x_t+\sigma z_t,\quad x=\ln S,\ 0<b<1$", r"$\mathrm{level}=e^{a/(1-b)},\quad \mathrm{half\ life}=-\ln 2/\ln b$"],
        "text": "x(t+1) = a + b·x(t) + σ·z, with x = ln S and 0 < b < 1",
        "how": "Regress each log price on the one before. The slope b gives the speed of the pull and a ÷ (1 − b) its level.",
        "data": "Daily closes over several full cycles, which four years does not provide.",
        "assume": "A stable average price exists.",
        "good": "Natural for spreads, ratios and interest rates.",
        "bad": "Share prices rarely have a fixed level, and short samples show a pull that is not there. Its long-term ranges are too narrow.",
        "use": "Only when the stationarity test supports it."},
    "arima": {
        "concept": "Tomorrow's return depends on recent returns and recent forecast errors.",
        "eq": [r"$y_t=\sum_{i=1}^{p}\phi_i y_{t-i}+e_t+\sum_{j=1}^{q}\theta_j e_{t-j},\quad y_t=r_t-m$"],
        "text": "y = φ1·y(t−1) + … + e + θ1·e(t−1) + …, with y = r − m",
        "how": "Try every order up to (2, 1, 2), keep the one with the lowest AIC, and simulate with normal errors.",
        "data": "Daily closes, one year or more.",
        "assume": "Volatility is constant and the link between returns is stable.",
        "good": "Uses short-term momentum or reversal if there is any.",
        "bad": "The effect is gone after a few days. Small spurious links widen long-term ranges.",
        "use": "The next few days, not months."},
}


@lru_cache(maxsize=2)
def _read(path, mtime):
    return json.loads(Path(path).read_text(encoding="utf8"))


def validation():
    return _read(str(BACKTEST), BACKTEST.stat().st_mtime) if BACKTEST.exists() else None


@lru_cache(maxsize=2)
def _digest(path, mtime):
    return hashlib.md5(Path(path).read_bytes()).hexdigest()


def _n(v, nd=4):
    return round(float(v), nd) if v is not None and math.isfinite(float(v)) else None


def label(days):
    return MONTHS.get(days, f"{days} sessions")


def build(close, sessions=None, symbol="", name="", sector="", start=None, target=None, floor=None, n=10000,
          drift="zero", cap=True, days=None, limit=pf.DAILY_LIMIT, year=230.0, seed=pf.SEED, volume=None, raw=False):
    """Everything the page, the Excel file and the report show. None when the history is too short."""
    traded = int((close > 0).sum())
    s = pf.align(close, sessions)
    if len(s) <= pf.MIN_HISTORY:
        return None
    px = s.to_numpy()
    last = float(px[-1])
    start = float(start) if start else last
    horizons = tuple(sorted(set(pf.HORIZONS) | ({int(days)} if days else set())))
    runs, m = pf.run_models(px, start, horizons, n, drift, limit, cap, seed, target, floor, year=year)
    hist = pf.describe(px, year, limit)
    longest = max(horizons)
    keep = sorted(set(range(0, longest, max(1, longest // 63))) | {h - 1 for h in horizons})
    models = {}
    edges = {}
    for h in horizons:                       # shared bins per horizon, so the models can be compared
        e = np.concatenate([r["ends"][h] for r in runs.values()])
        lo, hi = np.percentile(e, (0.3, 99.5))
        edges[h] = np.linspace(min(lo, start * 0.97), max(hi, start * 1.03), 41)
    dd_edges = np.linspace(-1, 0, 41)
    for k, r in runs.items():
        models[k] = {
            "name": pf.MODELS[k], "params": {a: (_n(v, 8) if isinstance(v, (int, float)) else v) for a, v in r["params"].items() if a not in ("y", "e")},
            "hit": _n(100 * r["hit"], 3),
            "h": {str(h): {a: ([_n(x) for x in v] if isinstance(v, list) else {b: _n(x) for b, x in v.items()} if isinstance(v, dict) else _n(v))
                           for a, v in row.items()} for h, row in r["horizons"].items()},
            "fan": [[_n(r["fan"][i, t], 2) for t in keep] for i in range(len(pf.PCTS))],
            "paths": [[_n(v, 1) for v in row[keep]] for row in r["sample"][:25]],
            "hist": {str(h): [_n(100 * c / n, 2) for c in np.histogram(r["ends"][h], edges[h])[0]] for h in horizons},
            "dd": {str(h): [_n(100 * c / n, 2) for c in np.histogram(r["dds"][h], dd_edges)[0]] for h in horizons}}
    val = validation()
    out = {
        "symbol": symbol, "name": name, "sector": sector, "date": s.index[-1].date().isoformat(), "last": _n(last, 2), "start": _n(start, 2),
        "target": target, "floor": floor, "n": n, "seed": seed, "drift": drift, "drift_name": pf.DRIFTS[drift],
        "drift_year": _n(100 * math.expm1(m * year), 1), "cap": cap, "limit": _n(100 * limit, 0), "year": _n(year, 0), "pcts": list(pf.PCTS),
        "horizons": list(horizons), "steps": [k + 1 for k in keep], "models": models,
        "bins": {str(h): [_n(v, 2) for v in e] for h, e in edges.items()},
        "history": {"from": s.index[0].date().isoformat(), "sessions": len(s), "traded": _n(100 * traded / len(s), 1),
                    "tail": [_n(v, 2) for v in px[-253:]],
                    **{k: (v if isinstance(v, (dict, list)) else _n(v, 6)) for k, v in hist.items()}},
        "trading": {"low": _n(last * (1 - limit), 1), "high": _n(last * (1 + limit), 1),
                    "to_target": _limit_days(start, target, limit), "to_floor": _limit_days(start, floor, limit),
                    "value60": _n(float(np.median((s * volume.reindex(s.index).fillna(0)).to_numpy()[-60:])), 0) if volume is not None else None},
        "validation": None if not val else {k: v for k, v in val.items() if k != "by_stock"} | {"own": val["by_stock"].get(symbol)},
    }
    out["best"] = val["winner"] if val else "gbm"
    out["reading"] = {str(h): reading(out, h) for h in horizons}
    if raw:
        out["_raw"] = {"close": s, "runs": runs}
    return out


def _limit_days(start, level, limit):
    """Fewest sessions in which the daily limit allows the price to get from start to level."""
    if not level or level <= 0:
        return None
    step = math.log(1 + limit) if level > start else -math.log(1 - limit)
    return max(0, math.ceil(abs(math.log(level / start)) / step - 1e-9))


def reading(d, h):
    """Answers to the research questions, as [question, answer], written from the figures only."""
    v, best, k = d["validation"], d["best"], str(h)
    b = d["models"][best]["h"][k]
    q = b["pct"]
    unit = "" if d["sector"] == "Index" else "Rs "
    money = lambda x: f"{unit}{x:,.1f}"
    pv = lambda p: "below 0.001" if p < 0.001 else f"{p:.3f}"
    near = min(pf.HORIZONS, key=lambda x: abs(x - h))
    out = [["What does the distribution say?",
            f"By the best-scoring model ({pf.MODELS[best]}), half of the {d['n']:,} simulated prices after {label(h)} fall between {money(q[2])} and {money(q[4])}, "
            f"and 90% between {money(q[0])} and {money(q[6])}. The middle value is {money(b['median'])}. The chance of ending higher than {money(d['start'])} is {100 * b['up']:.0f}%."
            + (" That is close to a coin flip because no growth is assumed." if d["drift"] == "zero" else
               f" This assumes growth of {d['drift_year']}% a year, so the chance depends mostly on that assumption.")]]
    tf = []
    if b.get("target"):
        tf.append(f"reaching {money(d['target'])} at any close: {100 * b['target']['touch']:.0f}% (ending at or above it: {100 * b['target']['end']:.0f}%)")
    if b.get("floor"):
        tf.append(f"closing below {money(d['floor'])} at any time: {100 * b['floor']['touch']:.0f}% (ending below it: {100 * b['floor']['end']:.0f}%)")
    if tf:
        out.append(["What about your price levels?", f"Simulated chances within {label(h)}: " + "; ".join(tf) + "."])
    meds = [m["h"][k]["median"] for a, m in d["models"].items()]
    lows = [m["h"][k]["pct"][0] for m in d["models"].values()]
    out.append(["How much uncertainty is there?",
                f"A lot. The 90% range runs from {100 * b['downside']:+.0f}% to {100 * b['upside']:+.0f}%. The seven models put the middle price between {money(min(meds))} and {money(max(meds))}, "
                f"and the 5% worst-case price between {money(min(lows))} and {money(max(lows))}."
                + (f" In the backtest, the middle forecast missed by {v['pooled'][best][str(near)][0]:.1f}% on average after {label(near)}; simply assuming no price change missed by {v['naive'][str(near)][0]:.1f}%." if v else "")])
    out.append(["What is the downside?",
                f"In the worst 5% of simulations the average loss after {label(h)} is {100 * abs(b['shortfall']):.0f}%. On the way there, the typical (median) deepest fall from a peak is {100 * abs(b['mdd'][2]):.0f}%, "
                f"and 1 path in 20 falls {100 * abs(b['mdd'][0]):.0f}% or more."])
    if v:
        rel, hs = v["relative"], [str(x) for x in pf.HORIZONS]
        second = sorted(rel, key=lambda m: rel[m][0])[1]
        real = min(v["below5"], key=lambda m: np.mean([abs(v["below5"][m][x] - 5) for x in hs]))
        out.append(["Which model performs best, and why?",
                    f"{pf.MODELS[best]}. Over {v['stocks']} stocks its forecast score was {abs(rel[best][0]):.1f}% better than GBM (likely {abs(rel[best][2]):.1f}% to {abs(rel[best][1]):.1f}%), "
                    f"followed by {pf.MODELS[second]} ({abs(rel[second][0]):.1f}%). Both start from current volatility instead of the long-run average. The advantage is real but small."])
        out.append(["Which model has the most realistic downside?",
                    f"{pf.MODELS[real]}. Prices should end below the 5% level in 5% of cases; they did in {v['below5'][real]['21']:.1f}% after 1 month and {v['below5'][real]['252']:.1f}% after 12 months. "
                    f"GBM's low levels were too pessimistic ({v['below5']['gbm']['21']:.1f}% and {v['below5']['gbm']['252']:.1f}%). Mean reversion was too optimistic over 12 months ({v['below5']['ou']['252']:.1f}%)."])
    g, he, t = d["models"]["garch"]["params"], d["models"]["heston"]["params"], d["history"]["tests"]
    yr = math.sqrt(d["year"]) * 100
    # "Usual" is the volatility of the whole history. GARCH's own long-run level is not used
    # in the sentence: with fat tails and persistence near 1 it is often far above anything
    # the stock has shown (about 1 stock in 5 sits at the 2x cap in ``fit_garch``).
    now, usual = math.sqrt(g["v0"]) * yr, 100 * d["history"]["ann_vol"]
    out.append(["Does it capture changing volatility?",
                (f"Yes, and it matters here: large moves do cluster (test p {pv(t['lb2'])})." if t["lb2"] < 0.05 else f"This stock shows no clear clustering of large moves (test p = {t['lb2']:.2f}), so GARCH and Heston add little here.")
                + f" GARCH puts volatility at {now:.0f}% a year now against {usual:.0f}% over the whole history, so its near-term range is {'narrower' if now < usual * 0.97 else 'wider' if now > usual * 1.03 else 'about as wide as'} "
                + ("than usual." if abs(now / usual - 1) > 0.03 else "usual.") + " GBM, Merton, the bootstrap and ARIMA use one average volatility."])
    if d["models"]["ou"]["params"].get("half_life"):
        o = d["models"]["ou"]["params"]
        ok = t["adf_price"] < 0.05
        out.append(["Is the price pulled back to a level?",
                    f"The mean-reversion fit gives a level of {money(o['level'])} and a half-life of {o['half_life']:.0f} sessions. The stationarity test {'supports' if ok else 'does not support'} this (p = {t['adf_price']:.2f})"
                    + ("." if ok else ", so treat that model's median as unproven.")])
    return out


# ── Django side ────────────────────────────────────────────────────────────

# Only the page's default view is saved in SQL; a chosen price, target or horizon is calculated.
DEFAULTS = {"start": None, "target": None, "floor": None, "n": PATHS[0], "days": None, "drift": "zero", "cap": True}


def saved_stamp():
    from core_analysis.services import quant_stats as q, saved_results
    # file contents, not its date: the date differs between this PC and the Docker image
    check = _digest(str(BACKTEST), BACKTEST.stat().st_mtime) if BACKTEST.exists() else ""
    return saved_results.stamp(VERSION, q.VERSION, *q.data_state(), check)


def for_symbol(symbol, **opt):
    """Payload for a stored stock or index; None if unknown, {"short": n} if its history is too short."""
    from django.core.cache import cache
    from core_analysis.models import AdjustedPrice
    from core_analysis.services import quant_stats as q, saved_results
    stamp, opt = saved_stamp(), {**DEFAULTS, **opt}
    default = opt == DEFAULTS
    key = "forecast:" + saved_results.stamp(stamp, symbol.upper(), sorted(opt.items()))
    hit = cache.get(key) or (saved_results.load(f"forecast|{symbol.upper()}", stamp) if default else None)
    if hit:
        cache.set(key, hit, CACHE_TTL)
        return hit
    found = q.resolve(symbol)
    if not found:
        return None
    kind, sym, name, sector, s = found
    bench = q.load_indices([q.BENCHMARK]).get(q.BENCHMARK, s)
    volume = None
    if kind == "stock":
        rows = list(AdjustedPrice.objects.filter(symbol=sym).values_list("business_date", "volume"))
        volume = pd.Series([float(v or 0) for _, v in rows], index=pd.to_datetime([d for d, _ in rows]))
    else:
        s = s[s.index >= bench.index[-1] - pd.DateOffset(years=5)]
    data = build(s, bench.index, sym, name, sector, limit=pf.INDEX_LIMIT if kind == "index" else pf.DAILY_LIMIT,
                 year=q.sessions_per_year(bench), volume=volume, **opt)
    if data is None:
        return {"short": len(s), "symbol": sym}
    data["kind"] = kind
    cache.set(key, data, CACHE_TTL)
    if default:
        saved_results.save(f"forecast|{sym.upper()}", stamp, data, data["date"])
    return data


# ── Excel ──────────────────────────────────────────────────────────────────

def excel(d, close=None):
    """The payload as an .xlsx file (bytes)."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    head, fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="17345C")

    def sheet(title, header, rows, widths=None, fmt=None):
        ws = wb.create_sheet(title)
        ws.append(header)
        for c in ws[1]:
            c.font, c.fill, c.alignment = head, fill, Alignment(wrap_text=True, vertical="center")
        for r in rows:
            ws.append(r)
        ws.freeze_panes = "B2"
        for i in range(1, len(header) + 1):
            ws.column_dimensions[get_column_letter(i)].width = (widths or {}).get(i, 14)
        for col, f in (fmt or {}).items():
            for c in ws[get_column_letter(col)][1:]:
                c.number_format = f
        return ws

    wb.remove(wb.active)
    info = [["Symbol", d["symbol"]], ["Name", d["name"]], ["Last session", d["date"]], ["Last close (adjusted)", d["last"]], ["Starting price", d["start"]],
            ["Target price", d["target"]], ["Lower price", d["floor"]], ["Simulated paths per model", d["n"]], ["Drift", d["drift_name"]],
            ["Drift used, % a year", d["drift_year"]], ["Daily limit applied", f"{d['limit']:.0f}%" if d["cap"] else "No"], ["Random seed", d["seed"]],
            ["History used from", d["history"]["from"]], ["Best-scoring model", pf.MODELS[d["best"]]]]
    for a, b in d["reading"][str(63 if 63 in d["horizons"] else d["horizons"][0])]:
        info.append([a, b])
    info.append(["Note", "Simulated statistics, not price targets or investment advice."])
    ws = sheet("Summary", ["Item", "Value"], info, {1: 38, 2: 110})
    for c in ws["B"]:
        c.alignment = Alignment(wrap_text=True, vertical="top", horizontal="left")

    rows = []
    for h in d["horizons"]:
        for m in d["models"].values():
            x = m["h"][str(h)]
            g = lambda a, b: (x.get(a) or {}).get(b)
            rows.append([m["name"], label(h), h, *x["pct"], x["mean"], x["median"], x["up"], x["down"], x["upside"], x["downside"], x["shortfall"],
                         g("target", "touch"), g("target", "end"), g("floor", "touch"), g("floor", "end"), *x["mdd"]])
    sheet("Forecast", ["Model", "Horizon", "Sessions", *(f"P{p}" for p in d["pcts"]), "Expected price", "Median price", "Chance up", "Chance down",
                       "Upside (P95)", "Downside (P5)", "Average of worst 5%", "Target reached at any close", "Ends at or above target", "Closes below lower price",
                       "Ends below lower price", "Drawdown, worst 5%", "Drawdown, worst 25%", "Median drawdown", "Drawdown, mildest 25%", "Drawdown, mildest 5%"],
          rows, {1: 30}, {**{i: "#,##0.00" for i in range(4, 13)}, **{i: "0.0%" for i in range(13, 27)}})
    sheet("Fan", ["Model", "Session", *(f"P{p}" for p in d["pcts"])],
          [[m["name"], t, *(m["fan"][i][j] for i in range(len(d["pcts"])))] for m in d["models"].values() for j, t in enumerate(d["steps"])],
          {1: 30}, {i: "#,##0.00" for i in range(3, 10)})
    sheet("Parameters", ["Model", "Parameter", "Value"],
          [[m["name"], a, ", ".join(f"{z:.4f}" for z in v) if isinstance(v, list) else v] for m in d["models"].values() for a, v in m["params"].items()], {1: 30, 3: 18})
    H = d["history"]
    names = {"sessions": "Sessions", "traded": "Sessions with a trade, %", "mean": "Mean daily log return", "sd": "Daily standard deviation", "ann_ret": "Annualised return",
             "ann_vol": "Annualised volatility", "drift_se": "Standard error of yearly return", "skew": "Skewness", "kurt": "Excess kurtosis", "mdd": "Maximum drawdown", "zero": "Share of zero-return sessions"}
    tests = {"jb": "Jarque-Bera: normal returns?", "lb": "Ljung-Box (10): no autocorrelation?", "lb2": "Ljung-Box on squared returns: no clustering?", "arch": "ARCH-LM: constant volatility?",
             "adf_price": "ADF: log price has a unit root?", "adf_ret": "ADF: returns have a unit root?", "kpss_ret": "KPSS: returns stationary?"}
    sheet("History statistics", ["Statistic", "Value"], [[names[k], H[k]] for k in names] + [[tests[k] + " (p-value)", H["tests"][k]] for k in tests], {1: 52})
    v = d["validation"]
    if v:
        rows = []
        for who, tab in (("All stocks", v["pooled"]), (d["symbol"], v["own"] or {})):
            for k, hs in tab.items():
                for h, x in hs.items():
                    rows.append([who, pf.MODELS[k], label(int(h)), *x])
        for h, x in v["naive"].items():
            rows.append(["All stocks", "No change (benchmark)", label(int(h)), x[0]])
        sheet("Backtest", ["Sample", "Model", "Horizon", "MAE, % of price", "RMSE, % of price", "Direction right, %", "Inside P5-P95, %", "Inside P25-P75, %", "Forecast loss", "Forecasts"], rows, {1: 14, 2: 30})
    if close is not None:
        r = np.r_[np.nan, np.diff(np.log(close.to_numpy()))]
        vol = pd.Series(r).rolling(60, min_periods=45).std() * math.sqrt(d["year"])
        sheet("Prices", ["Date", "Adjusted close", "Log return", "60-session volatility, yearly"],
              [[t.date(), float(c), None if math.isnan(a) else float(a), None if math.isnan(b) else float(b)] for t, c, a, b in zip(close.index, close, r, vol)],
              None, {2: "#,##0.00", 3: "0.00%", 4: "0.0%"})
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
