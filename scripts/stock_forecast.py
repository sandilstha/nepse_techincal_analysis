"""Forecast one NEPSE stock with seven models: charts, Excel file and PDF research report.

    venv\\Scripts\\python.exe scripts\\stock_forecast.py NABIL
    venv\\Scripts\\python.exe scripts\\stock_forecast.py UNHPL --target 450 --floor 330 --days 126 --paths 20000
    venv\\Scripts\\python.exe scripts\\stock_forecast.py ABC --csv my_prices.csv      (needs date and close columns)

Output goes to a folder on the Desktop unless --out is given. Reads MySQL only.
Simulated statistics, not price targets or investment advice.

The models are in core_analysis/services/price_forecast.py, the explanations, wording and Excel file in
forecast_desk.py. Validation figures come from scripts/forecast_backtest.py; a CSV is also backtested here.
"""
import argparse
import math
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from sklearn.metrics import mean_absolute_error, mean_squared_error

from core_analysis.services import forecast_desk as fd
from core_analysis.services import price_forecast as pf

BLUE, ORANGE, INK, GREY, GRID = "#2a78d6", "#eb6834", "#17345c", "#5b6b82", "#dfe5ee"
plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 9, "axes.edgecolor": GRID, "axes.grid": True, "grid.color": GRID, "axes.axisbelow": True,
                     "axes.spines.top": False, "axes.spines.right": False, "axes.titlesize": 11, "axes.titleweight": "bold", "axes.titlelocation": "left",
                     "text.color": INK, "axes.labelcolor": GREY, "xtick.color": GREY, "ytick.color": GREY, "figure.dpi": 150, "legend.frameon": False,
                     "mathtext.fontset": "dejavusans"})


def get_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("symbol", help="company ticker, e.g. NABIL")
    p.add_argument("--csv", help="use this file instead of the database (columns: date, close; prices already adjusted)")
    p.add_argument("--start", type=float, help="starting price (default: last close)")
    p.add_argument("--target", type=float, help="target price")
    p.add_argument("--floor", type=float, help="lower price")
    p.add_argument("--days", type=int, help="forecast length in sessions shown in the charts (5-504); 21, 63, 126 and 252 are always calculated")
    p.add_argument("--paths", type=int, default=10000, help="paths per model (1,000-200,000)")
    p.add_argument("--drift", choices=pf.DRIFTS, default="zero", help="assumed growth: zero (default), shrunk = cautious, hist = same as the past")
    p.add_argument("--limit", type=float, default=100 * pf.DAILY_LIMIT, help="daily price limit in %% (default 15)")
    p.add_argument("--no-limit", action="store_true", help="do not cap simulated daily moves")
    p.add_argument("--seed", type=int, default=pf.SEED)
    p.add_argument("--out", help="output folder")
    a = p.parse_args()
    a.symbol = a.symbol.upper()
    if not 1000 <= a.paths <= 200000:
        p.error("--paths must be between 1,000 and 200,000")
    if a.days and not 5 <= a.days <= 504:
        p.error("--days must be between 5 and 504")
    if any(v is not None and v <= 0 for v in (a.start, a.target, a.floor)) or not 0 < a.limit < 100:
        p.error("prices must be above 0 and --limit between 0 and 100")
    return a


def load(a):
    """(closes, exchange sessions or None, name, sector, sessions a year, volume or None, daily limit)"""
    if a.csv:
        df = pd.read_csv(a.csv)
        df.columns = [c.strip().lower() for c in df.columns]
        if not {"date", "close"} <= set(df.columns):
            sys.exit("The CSV needs the columns date and close.")
        s = pd.Series(pd.to_numeric(df["close"], errors="coerce").to_numpy(), index=pd.to_datetime(df["date"])).dropna().sort_index()
        years = (s.index[-1] - s.index[0]).days / 365.25
        return s, None, a.symbol, "", len(s) / years if years > 0.5 else 230.0, None, a.limit / 100
    import django
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nepse_project.settings")
    django.setup()
    from core_analysis.models import AdjustedPrice
    from core_analysis.services import quant_stats as q
    found = q.resolve(a.symbol)
    if not found:
        sys.exit(f"No price history for {a.symbol}.")
    kind, _, name, sector, s = found
    bench = q.load_indices([q.BENCHMARK])[q.BENCHMARK]
    rows = list(AdjustedPrice.objects.filter(symbol=a.symbol).values_list("business_date", "volume"))
    volume = pd.Series([float(v or 0) for _, v in rows], index=pd.to_datetime([d for d, _ in rows])) if rows else None
    limit = pf.INDEX_LIMIT if kind == "index" and a.limit == 100 * pf.DAILY_LIMIT else a.limit / 100
    return s, bench.index, name, sector, q.sessions_per_year(bench), volume, limit


def own_backtest(close, limit):
    """The same table as by_stock in the stored backtest, for prices that came from a CSV."""
    if len(close) < 450:
        return None
    df = pf.score(pf.backtest(close.to_numpy(), list(close.index), limit=limit))
    out = {}
    for (m, h), g in df.groupby(["model", "h"]):
        zero, direction = np.zeros(len(g)), g["dir"].dropna()
        out.setdefault(m, {})[str(h)] = [mean_absolute_error(zero, g.ae), math.sqrt(mean_squared_error(zero, np.sqrt(g.se))),
                                         100 * direction.mean() if len(direction) >= 5 else None, 100 * g.in90.mean(), 100 * g.in50.mean(), g.loss.mean(), len(g)]
    return out


# ── Charts ─────────────────────────────────────────────────────────────────

def charts(d, close, runs, h, out):
    best, start, n = d["best"], d["start"], d["n"]
    r = pd.Series(pf.log_returns(close.to_numpy(), d["limit"] / 100), index=close.index[1:])
    files = []

    def save(fig, name):
        fig.tight_layout()
        fig.savefig(out / f"{name}.png")
        plt.close(fig)
        files.append(out / f"{name}.png")

    def levels(ax, vertical=False):
        for v, text in ((d["target"], "Target"), (d["floor"], "Lower price")):
            if v:
                (ax.axvline if vertical else ax.axhline)(v, color=ORANGE, lw=1.2, ls="--")
                ax.annotate(text, (v, 0.97) if vertical else (0.01, v), xycoords=("data", "axes fraction") if vertical else ("axes fraction", "data"),
                            xytext=(3, 3), textcoords="offset points", color=INK, fontsize=8)

    fig, ax = plt.subplots(figsize=(9, 3.8))
    ax.plot(close.index, close, color=BLUE, lw=1.4)
    ax.set(title=f"{d['symbol']}: adjusted closing price", ylabel="Price")
    save(fig, "1_price_history")

    fig, ax = plt.subplots(figsize=(9, 3.8))
    x = 100 * r
    ax.hist(x, bins=np.arange(math.floor(x.min()), math.ceil(x.max()) + 0.5, 0.5), color=BLUE, alpha=0.8, density=True, rwidth=0.92)
    g = np.linspace(x.min(), x.max(), 300)
    ax.plot(g, np.exp(-0.5 * ((g - x.mean()) / x.std()) ** 2) / x.std() / math.sqrt(2 * math.pi), color=ORANGE, lw=1.8, label="Normal curve, same mean and spread")
    ax.set(title="Daily log returns", xlabel="Return, %", ylabel="Density")
    ax.legend()
    save(fig, "2_return_distribution")

    fig, ax = plt.subplots(figsize=(9, 3.8))
    k = math.sqrt(d["year"]) * 100
    ax.plot(r.index, r.rolling(21, min_periods=15).std() * k, color=BLUE, lw=0.9, alpha=0.45, label="21 sessions")
    ax.plot(r.index, r.rolling(63, min_periods=45).std() * k, color=BLUE, lw=1.8, label="63 sessions")
    ax.axhline(r.std() * k, color=ORANGE, lw=1.2, ls="--", label="Whole period")
    ax.set(title="Rolling volatility, as a yearly rate", ylabel="%", ylim=(0, ax.get_ylim()[1] * 1.15))
    ax.legend(ncols=3, loc="upper left")
    save(fig, "3_rolling_volatility")

    t = np.arange(1, h + 1)
    fig, ax = plt.subplots(figsize=(9, 3.8))
    for p in runs[best]["sample"]:
        ax.plot(np.r_[0, t], np.r_[start, p[:h]], color=BLUE, lw=0.7, alpha=0.5)
    levels(ax)
    ax.set(title=f"{len(runs[best]['sample'])} of {n:,} simulated paths, {pf.MODELS[best]}", xlabel="Sessions from today", ylabel="Price", xlim=(0, h))
    save(fig, "4_simulated_paths")

    fig, ax = plt.subplots(figsize=(9, 4.2))
    tail = close.to_numpy()[-(h + 1):]
    f = np.c_[np.full(7, start), runs[best]["fan"][:, :h]]
    ax.plot(np.arange(-len(tail) + 1, 1), tail, color=GREY, lw=1.4, label="Past price")
    for lo, hi, al, lab in ((0, 6, 0.16, "P5–P95"), (1, 5, 0.22, "P10–P90"), (2, 4, 0.34, "P25–P75")):
        ax.fill_between(np.r_[0, t], f[lo], f[hi], color=BLUE, alpha=al, lw=0, label=lab)
    ax.plot(np.r_[0, t], f[3], color=ORANGE, lw=1.8, label="Median")
    levels(ax)
    lo, hi = ax.get_ylim()
    ax.set(title=f"Range of future prices, {pf.MODELS[best]}", xlabel="Sessions from today", ylabel="Price", ylim=(lo, hi + 0.1 * (hi - lo)))
    ax.legend(ncols=5, loc="upper left", fontsize=8)
    save(fig, "5_fan_chart")

    fig, ax = plt.subplots(figsize=(9, 3.8))
    for i, (key, m) in enumerate(reversed(runs.items())):
        p = m["horizons"][h]["pct"]
        ax.plot([p[0], p[6]], [i, i], color=BLUE, lw=3, alpha=0.35, solid_capstyle="butt")
        ax.plot([p[2], p[4]], [i, i], color=BLUE, lw=10, alpha=0.75, solid_capstyle="butt")
        ax.plot([p[3]] * 2, [i - 0.3, i + 0.3], color=INK, lw=2.2)
    ax.axvline(start, color=GREY, lw=1)
    ax.set_yticks(range(len(runs)), [pf.MODELS[k] for k in reversed(runs)])
    ax.grid(axis="y", visible=False)
    ax.set(title=f"Seven models after {fd.label(h)}: P5–P95 (thin), P25–P75 (thick), median (mark)", xlabel="Price; vertical line = starting price")
    save(fig, "6_model_comparison")

    fig, ax = plt.subplots(figsize=(9, 3.8))
    e = runs[best]["ends"][h]
    lo, hi = np.percentile(e, (0.2, 99.5))
    bins = np.linspace(lo, hi, 60)
    c, _ = np.histogram(e, bins)
    mid = (bins[1:] + bins[:-1]) / 2
    ax.bar(mid, 100 * c / n, width=0.9 * (bins[1] - bins[0]), color=np.where(mid >= start, BLUE, ORANGE))
    ax.axvline(start, color=INK, lw=1.2)
    levels(ax, True)
    up = d["models"][best]["h"][str(h)]["up"]
    ax.set_ylim(0, ax.get_ylim()[1] * 1.08)
    ax.set(title=f"Price after {fd.label(h)}: {100 * up:.0f}% of paths end above the start (blue), {100 - 100 * up:.0f}% at or below (orange)", xlabel="Price", ylabel="Share of paths, %")
    save(fig, "7_price_probability")

    fig, (a1, a2) = plt.subplots(1, 2, figsize=(9, 3.8))
    c = close.to_numpy()
    a1.fill_between(close.index, 100 * (c / np.maximum.accumulate(c) - 1), 0, color=BLUE, alpha=0.3, lw=0)
    a1.plot(close.index, 100 * (c / np.maximum.accumulate(c) - 1), color=BLUE, lw=1)
    a1.set(title="Past drawdown", ylabel="Below earlier peak, %")
    a1.tick_params(axis="x", rotation=30)
    dd = 100 * runs[best]["dds"][h]
    a2.hist(dd, bins=40, color=BLUE, alpha=0.8, weights=np.full(len(dd), 100 / len(dd)), rwidth=0.92)
    a2.axvline(np.percentile(dd, 5), color=ORANGE, lw=1.4, ls="--", label=f"1 path in 20 falls {abs(np.percentile(dd, 5)):.0f}% or more")
    a2.set(title=f"Simulated worst fall, {fd.label(h)}", xlabel="%", ylabel="Share of paths, %")
    a2.set_ylim(0, a2.get_ylim()[1] * 1.15)
    a2.legend(fontsize=8, loc="upper left")
    save(fig, "8_drawdown")
    return files


def formula(tex):
    """A formula as PNG bytes."""
    import io
    fig = plt.figure(figsize=(7, 0.42))
    fig.text(0.0, 0.5, tex, fontsize=11, va="center", color=INK)
    buf = io.BytesIO()
    fig.savefig(buf, dpi=220, facecolor="white", bbox_inches="tight", pad_inches=0.05)
    plt.close(fig)
    return buf.getvalue()


# ── Report ─────────────────────────────────────────────────────────────────

def report(d, files, h, out):
    from fpdf import FPDF
    W = 178
    fonts = Path(matplotlib.get_data_path()) / "fonts" / "ttf"

    class Pdf(FPDF):
        def footer(self):
            self.set_y(-12)
            self.set_font("D", "", 7)
            self.set_text_color(110)
            self.cell(0, 5, f"{d['symbol']} forecast, data to {d['date']}. Simulated statistics, not price targets or investment advice.")
            self.cell(0, 5, str(self.page_no()), align="R")

        def h1(self, t):
            self.add_page()
            self.start_section(t)
            self.head(t, 15)

        def head(self, t, size=11, room=40):
            if self.get_y() > 281 - room:
                self.add_page()
            self.ln(2)
            self.set_font("D", "B", size)
            self.set_text_color(23, 52, 92)
            self.multi_cell(0, size * 0.55, t, new_x="LMARGIN", new_y="NEXT")
            self.ln(1.5)

        def para(self, t, size=9):
            self.set_font("D", "", size)
            self.set_text_color(30)
            self.multi_cell(0, size * 0.55, t, new_x="LMARGIN", new_y="NEXT", align="L")
            self.ln(1.5)

        def items(self, xs):
            for i, x in enumerate(xs, 1):
                self.set_font("D", "", 9)
                self.set_text_color(30)
                self.cell(7, 5, f"{i}.")
                self.multi_cell(0, 5, x, new_x="LMARGIN", new_y="NEXT", align="L")
            self.ln(1.5)

        def grid(self, header, rows, widths, size=7.5, mark=None, left=1):
            from fpdf.fonts import FontFace
            self.set_font("D", "", size)
            self.set_text_color(30)
            self.set_draw_color(215, 224, 238)
            widths = widths or ([50] + [22] * (left - 1) + [(W - 50 - 22 * (left - 1)) / (len(header) - left)] * (len(header) - left))
            with self.table(col_widths=widths, line_height=size * 0.62, text_align=["LEFT"] * left + ["RIGHT"] * (len(header) - left), borders_layout="HORIZONTAL_LINES",
                            headings_style=FontFace(emphasis="BOLD", fill_color=(237, 242, 250)), padding=0.8) as tb:
                tb.row(header)
                for r in rows:
                    tb.row([str(x) for x in r], style=FontFace(emphasis="BOLD") if mark and r[0] == mark else None)
            self.ln(3)

    pdf = Pdf()
    pdf.add_font("D", "", str(fonts / "DejaVuSans.ttf"))
    pdf.add_font("D", "B", str(fonts / "DejaVuSans-Bold.ttf"))
    pdf.set_margins(16, 14, 16)
    pdf.set_auto_page_break(True, 16)
    best, B, v, key = d["best"], d["models"][d["best"]], d["validation"], str(h)
    n1, n0 = (lambda x: "–" if x is None else f"{x:,.1f}"), (lambda x: "–" if x is None else f"{100 * x:.0f}%")
    x = B["h"][key]

    pdf.add_page()
    pdf.start_section("Summary")
    pdf.head(f"{d['symbol']}: range of possible prices", 18)
    pdf.para(f"{d['name']}{', ' + d['sector'] if d['sector'] else ''}. Last adjusted close {n1(d['last'])} on {d['date']}; simulation starts at {n1(d['start'])}. "
             f"{d['n']:,} paths for each of seven models. Growth assumed: {'none' if d['drift'] == 'zero' else str(d['drift_year']) + '% a year'}.", 9.5)
    pdf.grid(["Horizon", "P5", "P25", "Median", "P75", "P95", "Mean", "Chance up"] + (["Hits target"] if d["target"] else []) + (["Hits lower"] if d["floor"] else []),
             [[fd.label(i), *(n1(B["h"][str(i)]["pct"][j]) for j in (0, 2, 3, 4, 6)), n1(B["h"][str(i)]["mean"]), n0(B["h"][str(i)]["up"])]
              + ([n0(B["h"][str(i)]["target"]["touch"])] if d["target"] else []) + ([n0(B["h"][str(i)]["floor"]["touch"])] if d["floor"] else []) for i in d["horizons"]],
             [24] + [(W - 24) / (7 + bool(d["target"]) + bool(d["floor"]))] * (7 + bool(d["target"]) + bool(d["floor"])), 7.5, fd.label(h))
    pdf.para(f"Table: {B['name']}, the model with the best backtest score. 90% of simulated prices fall between P5 and P95. The mean is the expected price; it is above the median because prices can rise "
             "without limit but cannot fall below zero.", 8)
    for a, b in d["reading"][key]:
        pdf.head(a, 9.5, 20)
        pdf.para(b, 8.5)

    pdf.h1("1. Method")
    pdf.para("The aim is to describe the range of prices that is plausible for this stock, with probabilities, and to check each method against what really happened. The steps are the same for every model.")
    pdf.items(["Use adjusted daily closes on every NEPSE session. If the stock did not trade, the last close is carried forward and the return is zero, so one step is always one session.",
               "Calculate daily log returns r = ln(S today ÷ S yesterday). Log returns add up over time, so a simulated price is the starting price × e^(sum of returns).",
               "Remove the average return and fit each model to the rest. Risk can be measured from a few years of data; growth mostly cannot.",
               f"Simulate {d['n']:,} paths per model, with random numbers from a fixed seed ({d['seed']}), so the result can be repeated exactly.",
               f"Daily limit: {'moves beyond ±' + format(d['limit'], '.0f') + '% are cut back to the limit.' if d['cap'] else 'not applied in this run.'}",
               "Sort the simulated prices to get percentiles, probabilities and drawdowns.",
               "Judge the models by a walk-forward backtest, not by how attractive their results look."])
    pdf.head("Assumed growth")
    pdf.para(f"The stock's past return was {100 * d['history']['ann_ret']:.0f}% a year, but this figure is uncertain by about ±{200 * d['history']['drift_se']:.0f} percentage points, so it says little about the future."
             + (f" In the backtest, carrying past growth forward made the 12-month forecast score {100 * (v['drifts']['hist']['252'][0] / v['drifts']['zero']['252'][0] - 1):.0f}% worse than assuming none. No growth is therefore the default." if v else ""))
    pdf.head("Horizons")
    pdf.para(f"1 month = 21 sessions, 3 months = 63, 6 months = 126, 12 months = 252. This history has about {d['year']:.0f} sessions a year, which is also the figure used to turn daily volatility into a yearly rate.")

    pdf.h1("2. The seven models")
    pdf.para("S is the price, r the daily log return, m the assumed daily growth, z a standard normal draw and v the daily variance. “Fitted” lists the values found for this stock.")
    import io
    from PIL import Image
    for i, (k, t) in enumerate(fd.NOTES.items(), 1):
        if pdf.get_y() > 185:
            pdf.add_page()
        pdf.head(f"2.{i} {pf.MODELS[k]}")
        pdf.para(t["concept"])
        for tex in t["eq"]:
            im = Image.open(io.BytesIO(formula(tex)))
            pdf.image(im, w=min(W, im.width / 220 * 25.4))
            pdf.ln(1)
        fitted = ", ".join(f"{GREEK.get(a, a) if k == 'garch' else NAMES.get(a, a)} = {('[' + ', '.join(f'{z:.3f}' for z in b) + ']') if isinstance(b, list) else 'none' if b is None else f'{b:.4g}'}" for a, b in d["models"][k]["params"].items())
        pdf.grid(["Aspect", "Detail"], [["How it works", t["how"]], ["Data needed", t["data"]], ["Assumptions", t["assume"]], ["Strengths", t["good"]], ["Weaknesses", t["bad"]],
                                        ["Suitable for", t["use"]], ["Fitted", fitted]], (26, 152), 8, left=2)

    H, T = d["history"], d["history"]["tests"]
    p = lambda z: "below 0.001" if z < 0.001 else f"{z:.3f}"
    pdf.h1("3. What the history shows")
    pdf.para(f"{H['from']} to {d['date']}, {H['sessions']} sessions; the stock traded on {H['traded']:.0f}% of them.")
    pdf.image(str(files[0]), w=W)
    pdf.grid(["Statistic", "Value"], [["Mean daily log return", f"{100 * H['mean']:.3f}%"], ["Annualised return", f"{100 * H['ann_ret']:.1f}%"], ["Annualised volatility", f"{100 * H['ann_vol']:.1f}%"],
                                      ["Skewness", f"{H['skew']:.2f}"], ["Excess kurtosis (normal = 0)", f"{H['kurt']:.2f}"], ["Maximum drawdown", f"{100 * H['mdd']:.1f}%"],
                                      ["Sessions with zero return", f"{100 * H['zero']:.1f}%"]], (110, 68), 8)
    pdf.grid(["Test", "p-value", "Reading"], [
        ["Jarque-Bera", p(T["jb"]), "Returns are not normal" if T["jb"] < 0.05 else "Normality not rejected"],
        ["Ljung-Box on returns, 10 lags", p(T["lb"]), "Some autocorrelation" if T["lb"] < 0.05 else "No autocorrelation found"],
        ["Ljung-Box on squared returns", p(T["lb2"]), "Volatility clusters" if T["lb2"] < 0.05 else "No clustering found"],
        ["ARCH-LM", p(T["arch"]), "Volatility changes over time" if T["arch"] < 0.05 else "No ARCH effect found"],
        ["ADF on log price", p(T["adf_price"]), "Price returns to a level" if T["adf_price"] < 0.05 else "No evidence of a fixed price level"],
        ["ADF on returns", p(T["adf_ret"]), "Returns are stationary" if T["adf_ret"] < 0.05 else "Stationarity not shown"],
        ["KPSS on returns", p(T["kpss_ret"]), "Returns are stationary" if T["kpss_ret"] >= 0.05 else "Stationarity rejected"]], (66, 30, 82), 8, left=3)
    pdf.image(str(files[1]), w=W)
    pdf.image(str(files[2]), w=W)

    pdf.h1("4. Simulation results")
    pdf.para("P5 to P95 are percentiles of the simulated price; “Worst 5%” is the average change in the worst 5% of paths. The model with the best backtest score is in bold.")
    for i in d["horizons"]:
        pdf.head(fd.label(i), room=62)
        pdf.grid(["Model", *(f"P{q}" for q in d["pcts"]), "Mean", "Up", "Down", "Worst 5%"],
                 [[m["name"], *(n1(q) for q in m["h"][str(i)]["pct"]), n1(m["h"][str(i)]["mean"]), n0(m["h"][str(i)]["up"]), n0(m["h"][str(i)]["down"]), n0(m["h"][str(i)]["shortfall"])] for m in d["models"].values()],
                 (46, 14, 14, 14, 14, 14, 14, 14, 14, 12, 12, 16), 6.8, B["name"])
    if d["target"] or d["floor"]:
        pdf.head("Chance of reaching your price levels")
        c = lambda m, i, a, b: n0((m["h"][str(i)].get(a) or {}).get(b))
        hd = ["Model", "Horizon"] + ([f"Reaches {n1(d['target'])}", "Ends at or above"] if d["target"] else []) + ([f"Falls below {n1(d['floor'])}", "Ends below"] if d["floor"] else [])
        pdf.grid(hd, [[m["name"], fd.label(i)] + ([c(m, i, "target", "touch"), c(m, i, "target", "end")] if d["target"] else []) + ([c(m, i, "floor", "touch"), c(m, i, "floor", "end")] if d["floor"] else [])
                      for i in d["horizons"] for m in d["models"].values()], None, 7.2, left=2)
    pdf.head(f"Maximum drawdown within {fd.label(h)}")
    pdf.grid(["Model", "Worst 5%", "Worst 25%", "Median", "Mildest 25%", "Mildest 5%"], [[m["name"], *(n0(q) for q in m["h"][key]["mdd"])] for m in d["models"].values()], None, 8, B["name"])
    for f in (4, 5, 6, 3, 7):
        if pdf.get_y() > 195:
            pdf.add_page()
        pdf.image(str(files[f]), w=W)
        pdf.ln(2)

    if v:
        pdf.h1("5. Model comparison and validation")
        pdf.para(f"Walk-forward test: {v['stocks']} stocks, forecast dates every 21 sessions from {v['first']} to {v['made']}. At each date every model was refitted on earlier data only (at least 400 sessions) and compared with what followed. "
                 "The score is the pinball loss averaged over the seven percentiles. It rewards ranges that are narrow and still contain the result.")
        rel = sorted(v["relative"].items(), key=lambda z: z[1][0])
        pdf.grid(["Model", "Score against GBM", "Likely range (90%)"], [[pf.MODELS[k], "baseline" if k == "gbm" else f"{abs(z[0]):.1f}% {'better' if z[0] < 0 else 'worse'}", "–" if k == "gbm" else f"{z[1]:+.1f}% to {z[2]:+.1f}%"] for k, z in rel], None, 8, B["name"])
        pdf.para("In the likely range, minus means better than GBM. Average of the four horizons. If the range includes 0, the model is not clearly different from GBM.", 8)
        for i in pf.HORIZONS:
            t = v["pooled"]
            pdf.head(fd.label(i), room=66)
            pdf.grid(["Model", "MAE", "RMSE", "Direction right", "Inside P5–P95", "Inside P25–P75"],
                     [[pf.MODELS[k], *(f"{z:.1f}%" if j < 2 else "–" if z is None else f"{z:.0f}%" for j, z in enumerate(t[k][str(i)][:5]))] for k in pf.MODELS]
                     + [["No change (benchmark)", f"{v['naive'][str(i)][0]:.1f}%", "–", "–", "–", "–"]], None, 7.5, B["name"])
        pdf.para("MAE and RMSE are in % of the price on the forecast date. Prices rose in only "
                 + ", ".join(f"{v['naive'][str(i)][1]:.0f}% ({fd.label(i)})" for i in pf.HORIZONS) + " of cases, so a model that always said “down” would score 100% minus these figures on direction. No model has a proven skill in direction.")
        if v.get("own"):
            pdf.head(f"{d['symbol']} alone")
            pdf.grid(["Model", "Horizon", "MAE", "RMSE", "Inside P5–P95", "Windows"], [[pf.MODELS[k], fd.label(i), f"{z[0]:.1f}%", f"{z[1]:.1f}%", f"{z[3]:.0f}%", z[6]] for i in pf.HORIZONS for k in pf.MODELS if (z := v["own"].get(k, {}).get(str(i)))], None, 7, left=2)
            pdf.para(f"These windows overlap and are too few to rank models for one stock. Across all stocks, picking each stock's own past winner did {v['own_vs_common']}% worse than using one model for all.", 8)

    pdf.h1("6. NEPSE adjustments and limits")
    tr = d["trading"]
    pdf.grid(["Exchange rule or market fact", "Value"], [[a, b] for a, b in (
        ("Next session can trade between", f"{n1(tr['low'])} and {n1(tr['high'])} ({d['limit']:.0f}% limit)"),
        ("Fewest sessions to reach the target", None if tr["to_target"] is None else f"{tr['to_target']} (limit move every session)"),
        ("Fewest sessions to reach the lower price", None if tr["to_floor"] is None else f"{tr['to_floor']} (limit move every session)"),
        ("Sessions with a trade", f"{H['traded']:.0f}%"), ("Typical value traded a day, last 60 sessions", None if tr["value60"] is None else f"Rs {tr['value60']:,.0f}"),
        ("Simulated days beyond the limit, best model", f"{B['hit']:.2f}%")) if b], (110, 68), 8)
    pdf.items(["These are facts about trading. The simulation is statistics: it assumes you can trade at any simulated price. At the daily limit there may be no buyers or no sellers.",
               "NEPSE's daily limit was 10% until April 2026 and is 15% now. The history holds few moves above 10%, so single-day risk may be understated.",
               "Prices are adjusted for bonus and rights shares. Cash dividends are not included. A future bonus or rights issue lowers the market price, so adjust before comparing it with this report.",
               "The test covers about two years in which most prices fell. The 12-month results rest on very few independent periods.",
               "Heston cannot be calibrated to option prices here because NEPSE has no options. Its parameters come from past prices only and are uncertain.",
               "Company results, regulation and news are not in any model.",
               "Nothing here is a price target or investment advice."])
    path = out / f"{d['symbol'].replace(' ', '_')}_forecast_report.pdf"
    pdf.output(str(path))
    return path


NAMES = {"s": "σ (daily)", "nu": "ν", "v0": "variance now", "long_run": "long-run variance", "block": "average block", "lam": "λ", "mj": "μJ", "sj": "σJ",
         "k": "κ", "th": "θ", "xi": "ξ", "rho": "ρ", "level": "level", "half_life": "half-life, sessions", "p": "p", "q": "q", "ar": "φ", "ma": "θ"}
GREEK = {**NAMES, "w": "ω", "a": "α", "b": "β"}


def main():
    a = get_args()
    close, sessions, name, sector, year, volume, limit = load(a)
    d = fd.build(close, sessions, a.symbol, name, sector, a.start, a.target, a.floor, a.paths, a.drift, not a.no_limit, a.days, limit, year, a.seed, volume, raw=True)
    if d is None:
        sys.exit(f"{a.symbol} has {len(close)} closes; more than {pf.MIN_HISTORY} are needed.")
    raw = d.pop("_raw")
    if a.csv and d["validation"]:
        print("Backtesting this file (about half a minute)...")
        d["validation"]["own"] = own_backtest(raw["close"], limit)
    out = Path(a.out) if a.out else Path.home() / "Desktop" / f"{a.symbol.replace(' ', '_')}_forecast_{d['date']}"
    out.mkdir(parents=True, exist_ok=True)
    h = a.days or 63
    files = charts(d, raw["close"], raw["runs"], h, out)
    xlsx = out / f"{a.symbol.replace(' ', '_')}_forecast.xlsx"
    xlsx.write_bytes(fd.excel(d, raw["close"]))
    pdf = report(d, files, h, out)
    for q, ans in d["reading"][str(h)]:
        print(f"\n{q}\n  {ans}")
    print(f"\nSaved in {out}:\n  {pdf.name}\n  {xlsx.name}\n  {len(files)} charts (PNG)")


if __name__ == "__main__":
    main()
