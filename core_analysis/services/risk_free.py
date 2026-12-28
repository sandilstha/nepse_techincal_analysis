"""The risk-free rate for Sharpe, Sortino, Treynor, M² and alpha: NRB's 91-day Treasury bill.

The rate has ranged from under 1% to 9% a year, so one fixed figure misstates every ratio.
``rate(start, end)`` is the average bill rate over the same dates as the returns it is set
against. Each auction's rate holds until the next auction; days before the first reading use
the first one. ``FALLBACK`` is used only when no reading is stored.
"""
import pandas as pd
from django.core.cache import cache

TBILL_91 = 59             # NRB's id for "91 Days" in Treasury bills (services/nrb_rates)
FALLBACK = 0.03
CACHE_KEY, CACHE_TTL = "risk_free:tbill91", 1800


def _daily():
    """The bill rate for every calendar day (a fraction, 0.025 = 2.5%), or None with no data."""
    hit = cache.get(CACHE_KEY)
    if hit is not None:
        return hit if len(hit) else None
    from core_analysis.models import NrbRateValue
    rows = (NrbRateValue.objects.filter(rate_id=TBILL_91, value__gt=0)       # 0 = no auction that day
            .order_by("date", "seq").values_list("date", "value"))
    s = pd.Series({pd.Timestamp(d): float(v) / 100.0 for d, v in rows}, dtype=float)   # last seq wins
    if len(s):
        s = s.resample("D").ffill()
    cache.set(CACHE_KEY, s, CACHE_TTL)
    return s if len(s) else None


def rate(start=None, end=None):
    """Average yearly rate between two dates (default: the last 12 months)."""
    s = _daily()
    if s is None:
        return FALLBACK
    end = pd.Timestamp(end) if end is not None else pd.Timestamp.today().normalize()
    start = pd.Timestamp(start) if start is not None else end - pd.DateOffset(years=1)
    if start > end:
        start = end
    first, last = s.index[0], s.index[-1]
    days = (end - start).days + 1
    inside = s[(s.index >= start) & (s.index <= end)]
    before = max(min((first - start).days, days), 0)              # days earlier than the first reading
    after = max(min((end - last).days, days), 0)                  # days later than the latest reading
    total = float(inside.sum()) + before * float(s.iloc[0]) + after * float(s.iloc[-1])
    return total / days
