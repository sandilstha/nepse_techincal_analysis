"""Exact Bikram Sambat (BS) month boundaries, for grouping prices by Nepali month.

``doed_hydro.bs_to_ad`` is only approximate (a few days out), which is fine for the energy
register but would put closes near a month end into the wrong month.

Month lengths are the published calendar for 2066-2090 (as in the nepali-datetime package).
They agree with every AD/BS pair we store except some ``promoter_lockins`` dates in Kartik and
Mangsir 2083, where that source is a day out: Hamro Patro has 1 Kartik 2083 on 18 Oct 2026, as here.
"""
from datetime import date, timedelta

import numpy as np
import pandas as pd

FIRST_YEAR, FIRST_DAY = 2066, date(2009, 4, 14)        # 1 Baisakh 2066
_LENGTHS = """
31 31 31 32 31 31 29 30 30 29 29 31|31 31 32 31 31 31 30 29 30 29 30 30|31 31 32 32 31 30 30 29 30 29 30 30
31 32 31 32 31 30 30 30 29 29 30 31|31 31 31 32 31 31 29 30 30 29 30 30|31 31 32 31 31 31 30 29 30 29 30 30
31 32 31 32 31 30 30 29 30 29 30 30|31 32 31 32 31 30 30 30 29 29 30 31|31 31 31 32 31 31 30 29 30 29 30 30
31 31 32 31 31 31 30 29 30 29 30 30|31 32 31 32 31 30 30 30 29 29 30 30|31 32 31 32 31 30 30 30 29 30 29 31
31 31 31 32 31 31 30 29 30 29 30 30|31 31 32 31 31 31 30 29 30 29 30 30|31 32 31 32 31 30 30 30 29 29 30 30
31 32 31 32 31 30 30 30 29 30 29 31|31 31 32 31 31 31 30 29 30 29 30 30|31 31 32 31 31 31 30 29 30 29 30 30
31 31 32 31 31 30 30 30 29 30 30 30|31 32 31 32 30 31 30 30 29 30 30 30|30 32 31 32 31 30 30 30 29 30 30 30
31 31 32 31 31 31 30 29 30 30 30 30|30 31 32 32 30 31 30 30 29 30 30 30|30 32 31 32 31 30 30 30 29 30 30 30
30 32 31 32 31 30 30 30 29 30 30 30"""
MONTH_DAYS = [[int(x) for x in y.split()] for y in _LENGTHS.strip().replace("\n", "|").split("|")]

_starts = [FIRST_DAY]
for _n in (d for y in MONTH_DAYS for d in y):
    _starts.append(_starts[-1] + timedelta(days=_n))
_STARTS = pd.DatetimeIndex(_starts).to_numpy()         # one extra entry marks the end of the table


def month_number(index):
    """Running BS month number (0 = Baisakh 2066) for each date; -1 outside 2066-2090."""
    pos = np.searchsorted(_STARTS, pd.DatetimeIndex(index).to_numpy(), side="right") - 1
    return np.where(pos >= len(_STARTS) - 1, -1, pos)


def to_bs(day):
    """(year, month, day) in BS, or None outside the table."""
    ts = pd.Timestamp(day)
    n = int(month_number([ts])[0])
    if n < 0:
        return None
    return FIRST_YEAR + n // 12, n % 12 + 1, (ts - pd.Timestamp(_STARTS[n])).days + 1


def to_ad(year, month, day=1):
    """The AD date of a BS date, or None when there is no such day in the table."""
    y = year - FIRST_YEAR
    if not (0 <= y < len(MONTH_DAYS) and 1 <= month <= 12 and 1 <= day <= MONTH_DAYS[y][month - 1]):
        return None
    return _starts[y * 12 + month - 1] + timedelta(days=day - 1)
