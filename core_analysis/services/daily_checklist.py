"""Daily checklist: Selected / Watch stock lists from our own data.

Modelled on the NEPSE Second Brain evening report (SOP 28 Nov 2026), using only what this platform
stores. Seven pass/fail checks per ordinary listed stock (mutual funds, debentures and promoter
shares are left out):

  1 trend      close above its 20-session average
  2 momentum   5-session return above 0
  3 smart      top-3 buying brokers − top-3 selling brokers >= 10% of shares traded (5 sessions)
  4 liquidity  average turnover >= Rs 1 crore over 20 sessions (non-trading days count as 0)
  5 clean      broker concentration (HHI, 5 sessions) not "high" — the broker desk's risk band
  6 valuation  P/E > 0 and <= 1.2 x its sector's median P/E (P/E from Sector Grading)
  7 lockin     no promoter lock-in ending within 90 days (promoter_lockins table)

Selected = all 7 passed. Watch = 6 passed, liquidity among them. Top picks = the BEST_N
strongest Selected stocks, ranked by a strength score: the average percentile rank, within the
Selected group, of smart money %, 5-session return, turnover and P/E discount to the sector
median. One short list a day instead of dozens of names.
The report's "1-month outlook" model and "fake wall" (market depth) check are not available here
yet. A short list to research, not a buy signal.

Prices: the bonus-adjusted table is not kept current, so the series is rebuilt from NEPSE's own
previous_close, which NEPSE adjusts on ex-dates — a bonus never reads as a crash in checks 1-2.

Also here: the market banner (NEPSE vs its 20/50-session averages + breadth + the long-term regime),
the pick snapshot (ChecklistPick: every Selected stock per session) and the track record (forward
5/10/20-session returns of past picks vs the NEPSE index).
"""
from __future__ import annotations

import logging
import statistics
from collections import defaultdict
from datetime import date, timedelta

from django.core.cache import cache

logger = logging.getLogger(__name__)

SMA_DAYS = 20
RET_DAYS = 5
FLOW_DAYS = 5
SMART_MIN_PCT = 10.0
TURNOVER_MIN = 1e7            # Rs 1 crore
PE_SECTOR_MULT = 1.2
LOCKIN_DAYS = 90
SELECT_MIN = 7
WATCH_MIN = 6
BEST_N = 5
STRENGTH_PARTS = ("smart", "ret5", "turnover_cr", "pe_discount")
EXCLUDED_SECTORS = {"Mutual Fund", "Non-Convertible Debentures", "Corporate Debenture", "Government Bond"}
CACHE_TTL = 900

CHECKS = [
    ("trend", "Trend", "Close above 20-session average"),
    ("momentum", "Momentum", "5-session return above 0"),
    ("smart", "Smart money", "Top-3 buyers − top-3 sellers ≥ 10% of shares (5 sessions)"),
    ("liquidity", "Liquidity", "Average turnover ≥ Rs 1 crore (20 sessions) — required for Watch too"),
    ("clean", "Clean book", "Broker concentration (HHI, 5 sessions) not high"),
    ("valuation", "Valuation", "P/E > 0 and ≤ 1.2 × sector median"),
    ("lockin", "No lock-in", "No promoter lock-in ending within 90 days"),
]


# ───────────────────────────────────────────────────────────── pure helpers
def adjusted_closes(obs):
    """obs = [(date, close, previous_close)] oldest first -> adjusted closes, newest = real close.

    NEPSE's previous_close on an ex-date is already adjusted, so the factor
    previous_close[t] / close[t-1] carries bonus / rights adjustments back in time."""
    if not obs:
        return []
    adj = [0.0] * len(obs)
    adj[-1] = float(obs[-1][1])
    for i in range(len(obs) - 1, 0, -1):
        c, pc = float(obs[i][1]), float(obs[i][2] or 0)
        base = pc if pc > 0 else float(obs[i - 1][1])     # yesterday's close as NEPSE adjusted it
        adj[i - 1] = adj[i] * base / c if c > 0 else float(obs[i - 1][1])
    return adj


def smart_money_pct(buy_cells, sell_cells):
    """Top-3 buying brokers' shares minus top-3 selling brokers' shares, as % of shares traded.

    cells = {broker: (qty, amount)}."""
    bq = sorted((q for q, _a in buy_cells.values()), reverse=True)
    sq = sorted((q for q, _a in sell_cells.values()), reverse=True)
    total = max(sum(bq), sum(sq))
    if total <= 0:
        return None
    return 100.0 * (sum(bq[:3]) - sum(sq[:3])) / total


def concentration(buy_cells, sell_cells):
    """(HHI 0..10000, risk band) — the same formula and bands as the broker desk."""
    from core_analysis.services.broker_analytics import HHI_HIGH, HHI_MODERATE

    buy_q = sum(q for q, _a in buy_cells.values())
    sell_q = sum(q for q, _a in sell_cells.values())
    cells, total = (buy_cells, buy_q) if buy_q >= sell_q else (sell_cells, sell_q)
    if total <= 0:
        return None, None
    hhi = 10000.0 * sum((q / total) ** 2 for q, _a in cells.values())
    return hhi, ("high" if hhi >= HHI_HIGH else "moderate" if hhi >= HHI_MODERATE else "low")


def verdict(passed: dict) -> str:
    n = sum(1 for v in passed.values() if v)
    if n >= SELECT_MIN and passed.get("liquidity"):
        return "Selected"
    if n >= WATCH_MIN and passed.get("liquidity"):
        return "Watch"
    return ""


def rank_strength(rows, best_n=BEST_N):
    """Give each Selected row a 0-100 strength score and mark the top best_n as best=True.

    Score = mean percentile rank (within the Selected group) of STRENGTH_PARTS; higher is
    better for each part. Returns the best rows, strongest first."""
    sel = [r for r in rows if r["verdict"] == "Selected"]
    for r in rows:
        r["strength"], r["best"], r["best_rank"] = None, False, None
    if not sel:
        return []
    for r in sel:
        r["pe_discount"] = (1 - r["pe"] / r["sector_pe"]) if r.get("pe") and r["pe"] > 0 and r.get("sector_pe") else 0.0
    n = len(sel)
    pct = {id(r): [] for r in sel}
    for part in STRENGTH_PARTS:
        ordered = sorted(sel, key=lambda r: (r.get(part) is None, r.get(part) or 0))
        for i, r in enumerate(ordered):
            pct[id(r)].append(100.0 * (i + 1) / n if n > 1 else 100.0)
    for r in sel:
        r["strength"] = round(sum(pct[id(r)]) / len(STRENGTH_PARTS), 1)
        r.pop("pe_discount", None)
    best = sorted(sel, key=lambda r: (-r["strength"], -r["turnover_cr"]))[:best_n]
    for i, r in enumerate(best, 1):
        r["best"], r["best_rank"] = True, i
    return best


# ───────────────────────────────────────────────────────────── data loading
def _sessions(n, as_of=None):
    from core_analysis.models import NepseDailyStockPrice as P

    qs = P.objects.order_by("-business_date").values_list("business_date", flat=True).distinct()
    if as_of:
        qs = qs.filter(business_date__lte=as_of)
    return list(qs[:n])


def _universe(latest):
    """{symbol: (name, sector)} for ordinary stocks that traded on `latest`."""
    from core_analysis.models import CompanyProfile, NepseDailyStockPrice as P

    traded = dict(P.objects.filter(business_date=latest).values_list("symbol", "security_name"))
    prof = {s.upper(): (n, sec) for s, n, sec in
            CompanyProfile.objects.values_list("symbol", "security_name", "sector_name")}
    out = {}
    for sym, pname in traded.items():
        name, sector = prof.get(sym.upper(), (pname, None))
        name = name or pname or sym
        if sector in EXCLUDED_SECTORS or "promoter" in (name or "").lower():
            continue
        out[sym] = (name, sector or "—")
    return out


def _price_obs(symbols, first, last):
    """Price rows from `first` to `last` (inclusive) — `last` keeps a backfill from seeing later days."""
    from core_analysis.models import NepseDailyStockPrice as P

    obs = defaultdict(list)
    turnover = defaultdict(float)
    for sym, d, c, pc, tv in (P.objects.filter(symbol__in=symbols, business_date__gte=first,
                                               business_date__lte=last)
                              .order_by("business_date")
                              .values_list("symbol", "business_date", "close_price",
                                           "previous_close", "total_traded_value")):
        obs[sym].append((d, c, pc))
        turnover[sym] += float(tv or 0)
    return obs, turnover


def _sector_pe():
    """({ticker: pe or None}, {sector: median pe}) from every Sector Grading model."""
    from core_analysis.services.sector_grading import SENTINEL, available_sectors, build_sector_grading

    pe, medians, sector_of = {}, {}, {}
    for sector in available_sectors():
        g = build_sector_grading(sector)
        if not g.get("ok"):
            continue
        vals = []
        for r in g["rows"]:
            v = (r.get("metrics") or {}).get("pe")
            ok = v is not None and 0 < v < SENTINEL
            pe[r["ticker"].upper()] = v if ok else (-1.0 if v is not None else None)
            sector_of[r["ticker"].upper()] = sector
            if ok:
                vals.append(v)
        if vals:
            medians[sector] = statistics.median(vals)
    return pe, medians, sector_of


def _lockins(today):
    from core_analysis.models import PromoterLockIn

    return dict(PromoterLockIn.objects
                .filter(promoter_lockin_till__gte=today,
                        promoter_lockin_till__lte=today + timedelta(days=LOCKIN_DAYS))
                .values_list("symbol", "promoter_lockin_till"))


# ───────────────────────────────────────────────────────────── build
def build_checklist(force=False, today=None):
    today = today or date.today()
    key = f"daily_checklist_v2_{today.isoformat()}"
    if not force:
        hit = cache.get(key)
        if hit is not None:
            return hit
    try:
        payload = _compute(today)
    except Exception:  # pragma: no cover - never break the desk
        logger.exception("daily checklist failed")
        payload = {"ok": False, "error": "Checklist engine error."}
    if payload.get("ok"):
        try:
            save_snapshot(payload)
        except Exception:  # pragma: no cover - the list still shows if the write fails
            logger.exception("checklist snapshot failed")
        from django.conf import settings
        payload["whatsapp"] = getattr(settings, "CHECKLIST_WHATSAPP", "")
    cache.set(key, payload, CACHE_TTL if payload.get("ok") else 60)
    return payload


def _compute(today, as_of=None, with_regime=True):
    """One checklist run. as_of = a past session for backfill (today is then that session)."""
    from core_analysis.services.broker_analytics import get_custom_range_aggregate

    sessions = _sessions(SMA_DAYS + 5, as_of)
    if len(sessions) < SMA_DAYS:
        return {"ok": False, "error": "Not enough daily price history."}
    latest = sessions[0]
    uni = _universe(latest)
    obs, turnover = _price_obs(list(uni), sessions[SMA_DAYS - 1], latest)
    flow_start, flow_end = sessions[FLOW_DAYS - 1], latest
    agg = get_custom_range_aggregate(flow_start, flow_end) or {}
    buy, sell = agg.get("buy", {}), agg.get("sell", {})
    pe, medians, pe_sector = _sector_pe()
    locks = _lockins(today)
    ret_anchor = sessions[RET_DAYS]

    rows = []
    for sym, (name, sector) in uni.items():
        o = obs.get(sym) or []
        if not o or o[-1][0] != latest:
            continue
        adj = adjusted_closes(o)
        close = float(o[-1][1])
        pc = float(o[-1][2] or 0)
        sma = sum(adj[-SMA_DAYS:]) / SMA_DAYS if len(adj) >= SMA_DAYS else None
        base = [a for (d, _c, _p), a in zip(o, adj) if d <= ret_anchor]
        ret5 = (100.0 * (adj[-1] / base[-1] - 1)) if base and base[-1] > 0 else None
        avg_to = turnover.get(sym, 0.0) / SMA_DAYS
        smart = smart_money_pct(buy.get(sym, {}), sell.get(sym, {}))
        hhi, risk = concentration(buy.get(sym, {}), sell.get(sym, {}))
        spe = pe.get(sym.upper())
        gsec = pe_sector.get(sym.upper())
        med = medians.get(gsec)
        lock_end = locks.get(sym) or locks.get(sym.upper())

        passed = {
            "trend": sma is not None and close > sma,
            "momentum": ret5 is not None and ret5 > 0,
            "smart": smart is not None and smart >= SMART_MIN_PCT,
            "liquidity": avg_to >= TURNOVER_MIN,
            "clean": risk is not None and risk != "high",
            "valuation": spe is not None and spe > 0 and med is not None and spe <= PE_SECTOR_MULT * med,
            "lockin": lock_end is None,
        }
        rows.append({
            "symbol": sym, "name": name, "sector": sector,
            "close": round(close, 2), "chg": round(100 * (close / pc - 1), 2) if pc > 0 else None,
            "sma20": round(sma, 2) if sma else None, "ret5": round(ret5, 2) if ret5 is not None else None,
            "turnover_cr": round(avg_to / 1e7, 2), "smart": round(smart, 1) if smart is not None else None,
            "hhi": round(hhi) if hhi is not None else None, "risk": risk,
            "pe": round(spe, 1) if spe and spe > 0 else (None if spe is None else -1),
            "sector_pe": round(med, 1) if med else None,
            "lockin_till": lock_end.isoformat() if lock_end else None,
            "lockin_days": (lock_end - today).days if lock_end else None,
            "checks": passed, "score": sum(1 for v in passed.values() if v),
            "verdict": verdict(passed),
        })
    best = rank_strength(rows)
    breadth = 100.0 * sum(1 for r in rows if r["checks"]["trend"]) / len(rows) if rows else None
    rows.sort(key=lambda r: (r["best_rank"] or 99, {"Selected": 0, "Watch": 1}.get(r["verdict"], 2),
                             -(r["strength"] or 0), -r["score"], -r["turnover_cr"]))
    return {
        "ok": True, "as_of": latest.isoformat(), "today": today.isoformat(),
        "flow_window": [flow_start.isoformat(), flow_end.isoformat()],
        "checks": [{"key": k, "label": l, "rule": d} for k, l, d in CHECKS],
        "rules": {"select_min": SELECT_MIN, "watch_min": WATCH_MIN, "total": len(CHECKS), "best_n": BEST_N},
        "kpis": {
            "universe": len(rows),
            "best": len(best),
            "selected": sum(1 for r in rows if r["verdict"] == "Selected"),
            "watch": sum(1 for r in rows if r["verdict"] == "Watch"),
            "pe_coverage": sum(1 for r in rows if r["pe"] is not None),
            "flow_ok": bool(buy),
            "lockins": len(locks),
        },
        "market": market_state(latest, breadth, with_regime=with_regime),
        "rows": rows,
    }


# ───────────────────────────────────────────────────────────── market banner
def _index_closes(until, n):
    """NEPSE index (date, close) pairs, oldest first, for the n sessions up to `until`."""
    from core_analysis.models import NepseMarketIndex

    rows = list(NepseMarketIndex.objects.filter(sector_name__iexact="NEPSE INDEX", business_date__lte=until)
                .order_by("-business_date").values_list("business_date", "close_index")[:n])
    return [(d, float(c)) for d, c in reversed(rows) if c is not None]


def market_state(latest, breadth, with_regime=True):
    """Healthy / Mixed / Weak from 3 points: NEPSE above its 20- and 50-session averages, and
    at least half the checked stocks above their own 20-session average (breadth)."""
    closes = [c for _d, c in _index_closes(latest, 50)]
    if len(closes) < 50 or breadth is None:
        return {"level": "unknown", "label": "Market data incomplete", "points": None}
    close, sma20, sma50 = closes[-1], sum(closes[-20:]) / 20, sum(closes) / 50
    pts = int(close > sma20) + int(close > sma50) + int(breadth >= 50)
    level = {3: "healthy", 2: "mixed"}.get(pts, "weak")
    label = {"healthy": "Market healthy",
             "mixed": "Market mixed — be selective",
             "weak": "Market weak — be careful, consider smaller positions"}[level]
    regime = None
    if with_regime:
        try:
            from core_analysis.services.market_regimes import build_market_regimes
            st = (build_market_regimes() or {}).get("state") or {}
            if st.get("label"):
                regime = st["label"]
                if st.get("anchor_kind") == "BULL" and st.get("from_ref_label"):
                    regime += f" ({st['from_ref_label']} from the {st.get('since_label', '')} peak)"
        except Exception:  # pragma: no cover
            regime = None
    return {
        "level": level, "label": label, "points": pts,
        "nepse": round(close, 2), "sma20": round(sma20, 2), "sma50": round(sma50, 2),
        "above20": close > sma20, "above50": close > sma50, "breadth": round(breadth),
        "regime": regime,
    }


# ───────────────────────────────────────────────────────────── track record
TRACK_KEY = "daily_checklist_track_v1"
HORIZONS = (5, 10, 20)


def save_snapshot(payload, source="live"):
    """Upsert the session's Selected stocks (incl. Top 5). Stocks that dropped out on a re-run of
    the same session are removed. A backfill never overwrites a session that has live rows."""
    from django.db import transaction
    from core_analysis.models import ChecklistPick

    session = date.fromisoformat(payload["as_of"])
    existing = ChecklistPick.objects.filter(session=session)
    if source == "backfill" and existing.filter(source="live").exists():
        return 0
    picks = [r for r in payload["rows"] if r["verdict"] == "Selected"]
    with transaction.atomic():
        existing.exclude(symbol__in=[r["symbol"] for r in picks]).delete()
        for r in picks:
            ChecklistPick.objects.update_or_create(session=session, symbol=r["symbol"], defaults={
                "best_rank": r.get("best_rank"), "verdict": r["verdict"], "strength": r.get("strength"),
                "score": r["score"], "close": r["close"], "sector": r.get("sector") or "", "source": source})
    cache.delete(TRACK_KEY)
    return len(picks)


def backfill(days=60, log=print):
    """Re-run the checklist for the last `days` past sessions (not the latest) and store the picks.
    P/E and lock-ins are today's data, so it estimates what the list would have shown."""
    sessions = _sessions(days + 1)[1:]
    stored = 0
    for s in reversed(sessions):
        payload = _compute(s, as_of=s, with_regime=False)
        if not payload.get("ok"):
            log(f"{s}: skipped ({payload.get('error')})")
            continue
        stored += save_snapshot(payload, source="backfill")
        log(f"{s}: {payload['kpis']['selected']} selected, top: "
            + ", ".join(r["symbol"] for r in payload["rows"] if r.get("best")))
    return stored


def forward_returns(picks, horizons=HORIZONS):
    """Add r{h} (stock return %) and x{h} (stock minus NEPSE, % points) to each pick dict
    {session, symbol, ...}. None where the horizon has not passed yet."""
    from bisect import bisect_right
    from core_analysis.models import NepseDailyStockPrice as P

    if not picks:
        return picks
    first = min(p["session"] for p in picks)
    days = sorted(set(P.objects.filter(business_date__gte=first).values_list("business_date", flat=True)))
    pos = {d: i for i, d in enumerate(days)}
    series = defaultdict(list)
    for sym, d, c, pc in (P.objects.filter(symbol__in={p["symbol"] for p in picks}, business_date__gte=first)
                          .order_by("business_date")
                          .values_list("symbol", "business_date", "close_price", "previous_close")):
        series[sym].append((d, c, pc))
    adj = {sym: ([d for d, _c, _p in o], adjusted_closes(o)) for sym, o in series.items()}
    idx_pairs = _index_closes(days[-1], len(days) + 5) if days else []
    idx = ([d for d, _c in idx_pairs], [c for _d, c in idx_pairs])

    def at(dv, d):
        """Value on day d, or the last one before it (a stock may skip a session)."""
        dates, vals = dv
        i = bisect_right(dates, d) - 1
        return vals[i] if i >= 0 else None

    for p in picks:
        i = pos.get(p["session"])
        a = adj.get(p["symbol"], ([], []))
        for h in horizons:
            p[f"r{h}"] = p[f"x{h}"] = None
            if i is None or i + h >= len(days):
                continue
            d0, d1 = p["session"], days[i + h]
            s0, s1, n0, n1 = at(a, d0), at(a, d1), at(idx, d0), at(idx, d1)
            if s0 and s1:
                p[f"r{h}"] = round(100 * (s1 / s0 - 1), 2)
                if n0 and n1:
                    p[f"x{h}"] = round(p[f"r{h}"] - 100 * (n1 / n0 - 1), 2)
    return picks


def _summary(picks, horizons=HORIZONS):
    out = {"n": len(picks), "sessions": len({p["session"] for p in picks})}
    for h in horizons:
        done = [p for p in picks if p[f"r{h}"] is not None]
        xs = [p[f"x{h}"] for p in done if p[f"x{h}"] is not None]
        out[f"h{h}"] = {
            "n": len(done),
            "avg": round(statistics.mean(p[f"r{h}"] for p in done), 2) if done else None,
            "excess": round(statistics.mean(xs), 2) if xs else None,
            "beat": round(100 * sum(1 for x in xs if x > 0) / len(xs)) if xs else None,
            "up": round(100 * sum(1 for p in done if p[f"r{h}"] > 0) / len(done)) if done else None,
        }
    return out


def track_record(force=False):
    """How past picks did: Top 5 vs all Selected at 5/10/20 sessions, plus recent Top 5 rows."""
    from core_analysis.models import ChecklistPick

    if not force:
        hit = cache.get(TRACK_KEY)
        if hit is not None:
            return hit
    picks = [dict(session=s, symbol=y, best_rank=b, strength=st, close=c, sector=sec, source=src)
             for s, y, b, st, c, sec, src in ChecklistPick.objects.values_list(
                 "session", "symbol", "best_rank", "strength", "close", "sector", "source")]
    if not picks:
        payload = {"ok": False, "error": "No picks recorded yet — they are saved every trading day."}
        cache.set(TRACK_KEY, payload, 60)
        return payload
    forward_returns(picks)
    top = [p for p in picks if p["best_rank"]]
    recent_sessions = sorted({p["session"] for p in top}, reverse=True)[:15]
    recent = sorted((p for p in top if p["session"] in recent_sessions),
                    key=lambda p: (p["session"], -p["best_rank"]), reverse=True)
    live = [p["session"] for p in picks if p["source"] == "live"]
    payload = {
        "ok": True,
        "horizons": list(HORIZONS),
        "top": _summary(top), "selected": _summary(picks),
        "first": min(p["session"] for p in picks).isoformat(),
        "last": max(p["session"] for p in picks).isoformat(),
        "live_from": min(live).isoformat() if live else None,
        "backfill_sessions": len({p["session"] for p in picks if p["source"] == "backfill"}),
        "recent": [{k: (v.isoformat() if isinstance(v, date) else v) for k, v in p.items()} for p in recent],
    }
    cache.set(TRACK_KEY, payload, CACHE_TTL)
    return payload
