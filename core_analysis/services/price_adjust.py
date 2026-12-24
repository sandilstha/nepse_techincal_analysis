"""Bonus/rights-adjusted prices derived from NEPSE's own daily price rows.

The upstream adjusted-price feed (``nepse_todayprice_adj``) froze on
2026-07-10 when its host went offline, and every desk silently fell back to raw
closes — so any bonus or rights book-closure since then shows up as a fake crash.

NEPSE itself publishes the adjustment: on the ex-date the day's
``previous_close`` is the *adjusted* prior close. The ratio
``previous_close(t) / close(t-1)`` is therefore the adjustment factor for every
bar before ``t``. Checked against the upstream feed over 2022-11..2026-07: where
both record an event the factors are identical (NABIL 0.8439 on 2023-01-02,
UAIL 0.9091 on 2025-07-03 ...), and the derived series also catches events the
feed missed (SGIC 0.9524 = a 5% bonus on 2026-05-06).

Only DOWNWARD jumps of more than ``MIN_EVENT`` count: NEPSE does not adjust for
cash dividends, and small mismatches are post-session close revisions, which
the market-close sync already re-pulls.
"""
import numpy as np
import pandas as pd

MIN_EVENT = 0.02      # factor must be below 0.98 ...
MAX_EVENT = 0.20      # ... and above 0.20 (a data error, not a corporate action)

COLUMNS = ["business_date", "open_price_adj", "high_price_adj", "low_price_adj",
           "close_price_adj", "volume", "price_source"]


def adjustment_factors(raw: pd.DataFrame) -> pd.Series:
    """Per-row factor (1.0 = no event) from a date-sorted frame with
    ``close_price`` and ``previous_close``; the factor sits on the ex-date row."""
    prior = raw["close_price"].shift(1)
    f = (raw["previous_close"] / prior).replace([np.inf, -np.inf], np.nan).fillna(1.0)
    return f.where((f < 1 - MIN_EVENT) & (f > MAX_EVENT), 1.0)


def adjust(raw: pd.DataFrame) -> pd.DataFrame:
    """Adjusted OHLC for every row of ``raw`` (sorted by date, one symbol).

    The latest bar is the anchor (adjusted == traded price), matching the
    upstream convention; each event scales everything before it.
    """
    raw = raw.sort_values("business_date").reset_index(drop=True)
    f = adjustment_factors(raw)
    # cumulative product of the factors of all LATER rows
    cum = f[::-1].cumprod()[::-1].shift(-1).fillna(1.0)
    out = pd.DataFrame({"business_date": raw["business_date"]})
    for src, dst in (("open_price", "open_price_adj"), ("high_price", "high_price_adj"),
                     ("low_price", "low_price_adj"), ("close_price", "close_price_adj")):
        out[dst] = (raw[src] * cum).round(2)
    out["volume"] = raw.get("total_traded_quantity")
    out["price_source"] = np.where(cum < 1.0, "Adjusted (bonus/rights)", "Traded price")
    out["adjustment_factor"] = cum
    return out


def adjusted_ohlc(symbol, start_date, end_date):
    """Adjusted OHLC + volume for ``symbol`` between the two dates (inclusive).

    Served from our ``price_adjusted`` table when it is current for the symbol
    (built after every market-close sync); computed on the fly otherwise, so a
    session synced minutes ago is never missing from a chart.
    """
    from core_analysis.models import AdjustedPrice, NepseDailyStockPrice
    from django.db.models import Max

    stored_max = AdjustedPrice.objects.filter(symbol=symbol).aggregate(m=Max("business_date"))["m"]
    if stored_max is not None:
        raw_max = NepseDailyStockPrice.objects.filter(symbol=symbol).aggregate(m=Max("business_date"))["m"]
        if raw_max is not None and stored_max >= raw_max:
            rows = list(
                AdjustedPrice.objects.filter(symbol=symbol, business_date__gte=start_date,
                                             business_date__lte=end_date)
                .values("business_date", "open_price_adj", "high_price_adj", "low_price_adj",
                        "close_price_adj", "volume", "factor")
                .order_by("business_date")
            )
            if rows:
                out = pd.DataFrame(rows)
                for col in ("open_price_adj", "high_price_adj", "low_price_adj", "close_price_adj", "factor"):
                    out[col] = out[col].astype(float)
                out["business_date"] = pd.to_datetime(out["business_date"])
                out["price_source"] = np.where(out["factor"] < 1.0, "Adjusted (bonus/rights)", "Traded price")
                return out.drop(columns=["factor"])
    return _adjusted_ohlc_live(symbol, start_date, end_date)


def _adjusted_ohlc_live(symbol, start_date, end_date):
    """On-the-fly version of :func:`adjusted_ohlc` (no stored table needed).

    Reads raw rows from ``start_date`` to the newest stored session so that
    corporate actions AFTER ``end_date`` still rescale the window — otherwise a
    back-dated chart and today's chart would disagree on the same day's price.
    """
    from core_analysis.models import NepseDailyStockPrice

    rows = list(
        NepseDailyStockPrice.objects.filter(symbol__exact=symbol, business_date__gte=start_date)
        .values("business_date", "open_price", "high_price", "low_price", "close_price",
                "previous_close", "total_traded_quantity")
        .order_by("business_date")
    )
    if not rows:
        return pd.DataFrame(columns=COLUMNS)
    raw = pd.DataFrame(rows).drop_duplicates("business_date", keep="last")
    for col in ("open_price", "high_price", "low_price", "close_price", "previous_close"):
        raw[col] = pd.to_numeric(raw[col], errors="coerce").astype(float)
    out = adjust(raw)
    out["business_date"] = pd.to_datetime(out["business_date"])
    end = pd.to_datetime(end_date)
    return out[out["business_date"] <= end].drop(columns=["adjustment_factor"]).reset_index(drop=True)


# ── Stored table: build / refresh ──────────────────────────────────────────
REFRESH_DAYS = 15          # always rewrite this tail: NEPSE revises closes after the session
_PRICE_FIELDS = ("open_price", "high_price", "low_price", "close_price")


def _event_key(factor):
    """Same rounding on both sides of the "did this symbol's events change?" test
    (the stored factor is a DECIMAL(12,8))."""
    return round(round(float(factor), 8), 6)


def _label(symbol, ex_date, factor, prior_close, dividends):
    """Name the corporate action behind an adjustment from the dividend history.

    NEPSE adjusts for the BONUS only — prior / (1 + bonus%) — and leaves cash
    dividends out (SHPC 2026-12-16: 10% bonus + 5% cash, factor 0.90908 = 1/1.10).
    A cash-adjusted form is tried second just in case. Returns
    (reason, bonus %, flagged).
    """
    near = [d for d in dividends.get(symbol, ())
            if -15 <= (pd.Timestamp(ex_date) - pd.Timestamp(d[0])).days <= 10]
    for _, bonus, cash in near:
        if bonus and abs(factor - 1.0 / (1.0 + bonus / 100.0)) < 0.002:
            return f"Bonus {bonus:g}%", bonus, False
    for _, bonus, cash in near:
        if cash and prior_close:
            expected = (prior_close - cash) / (1.0 + bonus / 100.0) / prior_close
            if abs(expected - factor) < 0.002:
                return f"Bonus {bonus:g}% + cash {cash:g}%" if bonus else f"Cash {cash:g}%", bonus or None, False
    bonus_near = [d for d in near if d[1]]
    if bonus_near:
        # A bonus was declared around this date but does not explain the factor
        # (rights issued at the same time, or a wrong record): flag it.
        return f"Bonus {bonus_near[0][1]:g}% + other", bonus_near[0][1], True
    return "Rights / other", None, False


def build(symbols=None, full=False):
    """Refresh ``price_adjusted`` and ``price_adjustment_event``.

    A symbol is rewritten in full when its set of events changed (a new
    book-closure moves every earlier adjusted price) or when ``full``; else
    only its newest ``REFRESH_DAYS`` are rewritten. Returns a stats dict.
    """
    from django.db import transaction
    from django.db.models import Max
    from core_analysis.models import (AdjustedPrice, NepseDailyStockPrice,
                                      PriceAdjustmentEvent, ProposedDividend)

    qs = NepseDailyStockPrice.objects.all()
    if symbols:
        qs = qs.filter(symbol__in=list(symbols))
    raw_all = pd.DataFrame(list(qs.values(
        "symbol", "business_date", *_PRICE_FIELDS, "previous_close", "total_traded_quantity")))
    stats = {"symbols": 0, "rewritten": 0, "rows_written": 0, "new_events": 0, "flagged": 0}
    if raw_all.empty:
        return stats
    for col in (*_PRICE_FIELDS, "previous_close"):
        raw_all[col] = pd.to_numeric(raw_all[col], errors="coerce").astype(float)

    dividends = {}
    for sym, bc, bonus, cash in ProposedDividend.objects.filter(
            bookclose_date__isnull=False).values_list(
            "symbol", "bookclose_date", "bonus_percent", "cash_percent"):
        dividends.setdefault(sym, []).append((bc, float(bonus or 0), float(cash or 0)))
    stored_events = {}
    for sym, d, f in PriceAdjustmentEvent.objects.values_list("symbol", "ex_date", "factor"):
        stored_events.setdefault(sym, set()).add((d, _event_key(f)))
    stored_max = dict(AdjustedPrice.objects.values("symbol").annotate(m=Max("business_date"))
                      .values_list("symbol", "m"))

    for sym, raw in raw_all.groupby("symbol", sort=False):
        raw = raw.drop_duplicates("business_date", keep="last").sort_values("business_date").reset_index(drop=True)
        f = adjustment_factors(raw)
        adj = adjust(raw)
        events = {(raw.at[i, "business_date"], _event_key(f[i])) for i in raw.index[f < 1.0]}
        rewrite = full or sym not in stored_max or events != stored_events.get(sym, set())
        if rewrite:
            keep = adj.index
        else:
            cutoff = stored_max[sym] - pd.Timedelta(days=REFRESH_DAYS)
            keep = adj.index[pd.to_datetime(adj["business_date"]) > pd.Timestamp(cutoff)]
        objs = [
            AdjustedPrice(
                symbol=sym, business_date=raw.at[i, "business_date"],
                open_price=raw.at[i, "open_price"], high_price=raw.at[i, "high_price"],
                low_price=raw.at[i, "low_price"], close_price=raw.at[i, "close_price"],
                open_price_adj=adj.at[i, "open_price_adj"], high_price_adj=adj.at[i, "high_price_adj"],
                low_price_adj=adj.at[i, "low_price_adj"], close_price_adj=adj.at[i, "close_price_adj"],
                factor=round(float(adj.at[i, "adjustment_factor"]), 10),
                volume=None if pd.isna(raw.at[i, "total_traded_quantity"]) else int(raw.at[i, "total_traded_quantity"]),
            )
            for i in keep
        ]
        with transaction.atomic():
            doomed = AdjustedPrice.objects.filter(symbol=sym)
            if not rewrite:
                doomed = doomed.filter(business_date__gt=cutoff)
            doomed.delete()
            AdjustedPrice.objects.bulk_create(objs, batch_size=2000)
            if rewrite:
                PriceAdjustmentEvent.objects.filter(symbol=sym).delete()
                new = []
                for i in raw.index[f < 1.0]:
                    reason, pct, flagged = _label(sym, raw.at[i, "business_date"], float(f[i]),
                                                  float(raw.at[i - 1, "close_price"]), dividends)
                    new.append(PriceAdjustmentEvent(
                        symbol=sym, ex_date=raw.at[i, "business_date"], factor=round(float(f[i]), 8),
                        prior_close=raw.at[i - 1, "close_price"],
                        adjusted_prior_close=raw.at[i, "previous_close"],
                        reason=reason, bonus_percent=pct, flagged=flagged))
                    stats["flagged"] += int(flagged)
                PriceAdjustmentEvent.objects.bulk_create(new)
                stats["new_events"] += len(events - stored_events.get(sym, set()))
                stats["rewritten"] += 1
        stats["symbols"] += 1
        stats["rows_written"] += len(objs)
    return stats


def health():
    """Newest adjusted date vs newest raw session, and event totals."""
    from django.db.models import Max
    from core_analysis.models import AdjustedPrice, NepseDailyStockPrice, PriceAdjustmentEvent
    return {
        "adjusted_latest": AdjustedPrice.objects.aggregate(m=Max("business_date"))["m"],
        "raw_latest": NepseDailyStockPrice.objects.aggregate(m=Max("business_date"))["m"],
        "events": PriceAdjustmentEvent.objects.count(),
        "flagged": PriceAdjustmentEvent.objects.filter(flagged=True).count(),
    }
