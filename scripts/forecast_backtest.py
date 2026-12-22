"""Walk-forward backtest of the seven forecast models on every NEPSE share with enough history.

    venv\\Scripts\\python.exe scripts\\forecast_backtest.py [--jobs 20] [--limit 10]

Writes core_analysis/data/forecast_backtest.json, which the Forecast tab and
scripts/stock_forecast.py read. Run it again every month or so; reads MySQL only.

Why pooled: one stock gives about 25 overlapping test windows, too few to rank seven models.
All stocks together give thousands, but they share the same dates, so the uncertainty of each
comparison is measured by resampling whole test DATES, not single forecasts.
"""
import argparse
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np
import pandas as pd

from core_analysis.services import price_forecast as pf

OUT = ROOT / "core_analysis" / "data" / "forecast_backtest.json"
MIN_SESSIONS, MIN_TRADED = 500, 0.90


def job(args):
    sym, px, dates = args
    try:
        return sym, pf.backtest(px, dates)
    except Exception as e:
        return sym, f"{type(e).__name__}: {e}"


def load():
    import django
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nepse_project.settings")
    django.setup()
    from core_analysis.services import quant_stats as q
    uni = q._universe()
    bench = q.load_indices([q.BENCHMARK])[q.BENCHMARK]
    out = []
    for sym, s in q.load_stocks([k for k, p in uni.items() if p["sector_name"] != "Mutual Fund"]).items():
        if len(s) < 2 or s.index[-1] < bench.index[-1] - pd.Timedelta(days=30):
            continue
        a = pf.align(s, bench.index)
        if len(a) >= MIN_SESSIONS and len(s) / len(a) >= MIN_TRADED:
            out.append((sym, a.to_numpy(), [d.date().isoformat() for d in a.index]))
    return out


def table(df):
    """{model: {horizon: [mae, rmse, direction %, in 90% range, in 50% range, loss, forecasts]}}"""
    out = {}
    for (m, h), g in df.groupby(["model", "h"]):
        d = g["dir"].dropna()
        out.setdefault(m, {})[str(h)] = [round(g.ae.mean(), 2), round(float(np.sqrt(g.se.mean())), 2),
                                         round(100 * d.mean(), 1) if len(d) >= 5 else None, round(100 * g.in90.mean(), 1),
                                         round(100 * g.in50.mean(), 1), round(g.loss.mean(), 3), len(g)]
    return out


def relative(df, base="gbm", draws=2000):
    """Loss relative to ``base`` in %, averaged over horizons, with a 90% range from resampled dates."""
    t = df.groupby(["h", "model", "date"]).loss.agg(["sum", "count"])
    rng, res = np.random.default_rng(1), {}
    for m in pf.MODELS:
        sims, point = [], []
        for h in pf.HORIZONS:
            a, b = t.loc[(h, m)], t.loc[(h, base)]
            a, b = a["sum"].to_numpy(), b.loc[a.index, "sum"].to_numpy()
            # neighbouring dates overlap in their outcome window, so draw runs of dates
            k = max(1, h // 21)
            at = (rng.integers(0, len(a), (draws, -(-len(a) // k)))[:, :, None] + np.arange(k)).reshape(draws, -1)[:, :len(a)] % len(a)
            sims.append(a[at].sum(1) / b[at].sum(1) - 1)
            point.append(a.sum() / b.sum() - 1)
        s = np.mean(sims, axis=0)
        res[m] = [round(100 * float(v), 1) for v in (np.mean(point), *np.percentile(s, (5, 95)))]
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 4) - 4))
    ap.add_argument("--limit", type=int, help="first N stocks only (for a quick try; nothing is saved)")
    a = ap.parse_args()
    work, t0 = load(), time.time()
    work = work[:a.limit] if a.limit else work
    print(len(work), "stocks")
    rows, bad = {}, {}
    with ProcessPoolExecutor(a.jobs) as ex:
        for i, (sym, r) in enumerate(ex.map(job, work)):
            (bad if isinstance(r, str) else rows)[sym] = r
            if i % 50 == 49:
                print(i + 1, round(time.time() - t0), "s", flush=True)
    if bad:
        print("failed:", bad)
    all_rows = [r for v in rows.values() for r in v]
    drift_loss = {}
    for d in pf.DRIFTS:
        x = pf.score(all_rows, d)
        x = x[x.model != "ou"]
        drift_loss[d] = {str(h): [round(g.loss.mean(), 3), round(g.ae.mean(), 2), round(100 * g["dir"].mean(), 1) if g["dir"].notna().any() else None]
                         for h, g in x.groupby("h")}
    best_drift = min(drift_loss, key=lambda d: np.mean([v[0] / drift_loss["zero"][h][0] for h, v in drift_loss[d].items()]))
    df = pf.score(all_rows, best_drift)
    base = df[df.model == "gbm"]
    # Does picking each stock's own past winner beat using one model for all? First half picks, second half judges.
    parts = {s: pf.score(v, best_drift) for s, v in rows.items()}
    mid = sorted(df.date.unique())[df.date.nunique() // 2]
    one = df[(df.h == 21)]
    pooled_pick = one[one.date < mid].groupby("model").loss.mean().idxmin()
    own = common = 0.0
    for p in parts.values():
        p = p[p.h == 21]
        early, late = p[p.date < mid].groupby("model").loss.mean(), p[p.date >= mid].groupby("model").loss.mean()
        if len(early) and len(late):
            own += late[early.idxmin()]
            common += late[pooled_pick]
    rel = relative(df)
    out = {"made": max(df.date), "first": min(df.date), "data_to": max(w[2][-1] for w in work), "stocks": len(rows), "drift": best_drift,
           "dates": {str(h): int(g.date.nunique()) for h, g in df.groupby("h")},
           "pooled": table(df), "relative": rel, "drifts": drift_loss,
           "naive": {str(h): [round(g.naive.mean(), 2), round(100 * g.up.mean(), 1)] for h, g in base.groupby("h")},
           "below5": {m: {str(h): round(100 * g.below5.mean(), 1) for h, g in x.groupby("h")} for m, x in df.groupby("model")},
           "own_vs_common": round(100 * (own / common - 1), 1), "winner": min(rel, key=lambda m: rel[m][0]),
           "by_stock": {s: table(p) for s, p in parts.items()}}
    print(json.dumps({k: v for k, v in out.items() if k != "by_stock"}, indent=1))
    if not a.limit:
        OUT.parent.mkdir(exist_ok=True)
        OUT.write_text(json.dumps(out, separators=(",", ":")), encoding="utf8")
        print("saved", OUT, OUT.stat().st_size // 1024, "KB", round(time.time() - t0), "s")


if __name__ == "__main__":
    main()
