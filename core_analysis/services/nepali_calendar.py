"""Nepali (BS) and English (AD) calendar in our own database: BS 1992 to 2100.

Read once from https://nepalicalendar.rat32.com (one page per BS month), checked, and kept in
``data/nepali_calendar.json.gz``. ``import_nepali_calendar`` loads that file into two tables:

    nepali_calendar_days      one row per day: both dates, weekday, tithi, events, holiday
    nepali_calendar_periods   every whole month and quarter of both calendars, first to last day

The BS quarters are the ones Nepali companies report in: Q1 = Shrawan to Ashwin, and the fiscal
year 2083/84 starts in Shrawan 2083.

In BS 2096 and 2097 the website prints the English dates one day away from its own weekdays, so that
14 Apr 2039 comes twice and two days of April 2040 never do. Its weekdays and month lengths do form
one unbroken calendar: the English date follows those, and the month keeps a ``printed`` note.

Tithi and events exist only for the years the website has worked out (about 2070 to this year).
The government fixes the BS month lengths one year at a time, so later years are a forecast on
every website: see ``check_against``.
"""
from __future__ import annotations

import gzip
import json
import re
import time
from collections import defaultdict
from datetime import date, timedelta
from html import unescape
from pathlib import Path

import requests
from django.db import transaction

from core_analysis.services import bs_calendar
from core_analysis.services.doed_hydro import BS_MONTHS

SOURCE = "https://nepalicalendar.rat32.com"
DATA_FILE = Path(__file__).resolve().parent.parent / "data" / "nepali_calendar.json.gz"
FIRST_YEAR, LAST_YEAR = 1992, 2100
PAGE_NAMES = "baisakh jestha ashad shrawan bhadra ashwin kartik mangsir poush magh falgun chaitra".split()
BS_MONTHS_NP = ["", "वैशाख", "जेठ", "असार", "साउन", "भदौ", "असोज", "कात्तिक", "मंसिर", "पुस", "माघ", "फागुन", "चैत"]
WEEKDAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
WEEKDAYS_NP = ["आइतबार", "सोमबार", "मङ्गलबार", "बुधबार", "बिहीबार", "शुक्रबार", "शनिबार"]
_NP_DIGITS = str.maketrans("0123456789", "०१२३४५६७८९")


def nepali_digits(value):
    return str(value).translate(_NP_DIGITS)


def weekday(d):
    """0 = Sunday, as on a Nepali calendar."""
    return (d.weekday() + 1) % 7


def bs_quarter(year, month):
    """(first year of the fiscal year, quarter) of a BS month."""
    return (year, (month - 1) // 3) if month > 3 else (year - 1, 4)


def fiscal_year(start):
    return f"{start}/{(start + 1) % 100:02d}"


# ── reading the website ────────────────────────────────────────────────────

_CELL = re.compile(r'<div class="cells"\s+id="Cell\w*"[^>]*>(.*?)(?=<div class="cells"|<!--end|$)', re.S)
_LISTED = re.compile(r"\s*(\d{1,2})\s+(\S.*)", re.S)


def _text(fragment):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def _box(name, html):
    m = re.search(rf'<div id="{name}"[^>]*>(.*?)</div>', html, re.S)
    return m.group(1) if m else ""


def _listed_events(html, length):
    """The "Festivals and Holidays" list under the calendar: {day: text}.

    Newer pages use a table; older ones a line per day, sometimes "5 First, 6 Second" on one line.
    """
    part = html[html.find('id="festivals"'):html.find("<!--end holi")]
    rows = re.findall(r"<td class='rightBorder[^>]*>\s*(\d+)\s*</td>\s*<td class='leftSpace'>(.*?)</td>", part, re.S)
    if not rows:
        lines = re.split(r"<br\s*/?>", re.sub(r"<style.*?</style>|<a style.*", "", part, flags=re.S))
        rows = [m.groups() for line in lines for piece in re.split(r",\s*(?=\d{1,2} [A-Z])", _text(line))
                if (m := _LISTED.fullmatch(piece))]
    out = {}
    for day, text in rows:
        day, text = int(day), _text(text)
        if 1 <= day <= length and text:
            out[day] = f"{out[day]}, {text}" if day in out else text
    return out


def _listed_days(name, html, length):
    text = _text(_box(name, html)).partition(":")[2]
    return sorted({n for n in map(int, re.findall(r"\d+", text)) if 1 <= n <= length})


def parse_month(html, year, month):
    """One month page: {"start": AD date, "days": n, "info": {day: {...}}}. ValueError if it makes no sense.

    When the printed English dates are one day off the weekdays, the weekdays win (see the top of this
    file) and "printed" keeps the first date as printed.
    """
    where = f"{year}-{month:02d}"
    title = _text((re.search(r'<h1 id="yren"[^>]*>(.*?)</h1>', html, re.S) or [0, ""])[1])
    english = _text((re.search(r'<h2 id="entarikYr"[^>]*>(.*?)</h2>', html, re.S) or [0, ""])[1])
    if not title.endswith(str(year)):
        raise ValueError(f"{where}: the page shows {title!r}")
    m = re.match(r"([A-Z][a-z]{2})/[A-Z][a-z]{2} (\d{4})", english)
    if not m:
        raise ValueError(f"{where}: no English month in {english!r}")
    cells = [(i % 7, c, _text(_box("nday", c)), _text(_box("eday", c))) for i, c in enumerate(_CELL.findall(html))]
    # The grid has five rows: a day 30 or 31 that needs a sixth is printed in the empty cells of the first.
    cells = sorted((c for c in cells if c[2]), key=lambda c: int(c[2]))
    if [int(c[2]) for c in cells] != list(range(1, len(cells) + 1)) or not 29 <= len(cells) <= 32:
        raise ValueError(f"{where}: the days do not run from 1 to the end of the month")
    printed = date(int(m[2]), "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split().index(m[1]) + 1, int(cells[0][3]))
    start = next((printed + timedelta(days=n) for n in (0, 1, -1) if weekday(printed + timedelta(days=n)) == cells[0][0]), None)
    if not start:
        raise ValueError(f"{where}-01: the page has {printed:%d %b %Y} under {WEEKDAYS[cells[0][0]]}, not {printed:%A}")
    listed = _listed_events(html, len(cells))
    marriage, bratabandha = (set(_listed_days(n, html, len(cells))) for n in ("bibah", "bratabandha"))
    info = {}
    for i, (column, cell, _, english_day) in enumerate(cells):
        n = i + 1
        if (printed + timedelta(days=i)).day != int(english_day) or weekday(start + timedelta(days=i)) != column:
            raise ValueError(f"{where}-{n:02d}: the page has {english_day} under {WEEKDAYS[column]}, out of step with day 1")
        event = _text(_box("fest", cell))
        row = {"tithi": _text(_box("dashi", cell)), "event": event,
               "details": listed.get(n, "") if listed.get(n, "") != event else "",
               "holiday": column != 6 and "color='red'" in _box("nday", cell),      # Saturdays are always red
               "marriage": n in marriage, "bratabandha": n in bratabandha}
        row = {k: v for k, v in row.items() if v}
        if row:
            info[n] = row
    return {"start": start, "days": len(cells), "info": info, **({"printed": printed} if printed != start else {})}


def fetch_month(year, month, folder=None, pause=0.7):
    """The page of one month, from ``folder`` when it was saved there before."""
    saved = Path(folder) / f"{year}_{month:02d}.html" if folder else None
    if saved and saved.exists():
        return saved.read_text(encoding="utf-8", errors="replace")
    r = requests.get(f"{SOURCE}/{year}/{PAGE_NAMES[month - 1]}", timeout=40,
                     headers={"User-Agent": "Mozilla/5.0 (compatible; calendar-import/1.0)"})
    r.raise_for_status()
    r.encoding = "utf-8"
    time.sleep(pause)                                      # one small site: go slowly
    if saved:
        saved.write_text(r.text, encoding="utf-8")
    return r.text


# ── the data file ──────────────────────────────────────────────────────────

def read_file(path=DATA_FILE):
    """{(year, month): month} as ``parse_month`` gives it."""
    with gzip.open(path, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    return {tuple(map(int, k.split("-"))): {"start": date.fromisoformat(m["start"]), "days": m["days"],
                                            "info": {int(d): row for d, row in m.get("info", {}).items()},
                                            **({"printed": date.fromisoformat(m["printed"])} if "printed" in m else {})}
            for k, m in raw["months"].items()}


def write_file(months, path=DATA_FILE):
    raw = {"source": SOURCE, "months": {
        f"{y}-{m:02d}": {"start": v["start"].isoformat(), "days": v["days"], **({"info": v["info"]} if v["info"] else {}),
                         **({"printed": v["printed"].isoformat()} if "printed" in v else {})}
        for (y, m), v in sorted(months.items())}}
    body = json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode()
    Path(path).write_bytes(gzip.compress(body, mtime=0))   # same data, same bytes


# ── checks ─────────────────────────────────────────────────────────────────

def check(months):
    """Every reason the months do not form one unbroken calendar; empty when all is well."""
    wrong, keys = [], sorted(months)
    for a, b in zip(keys, keys[1:]):
        if b != ((a[0], a[1] + 1) if a[1] < 12 else (a[0] + 1, 1)):
            wrong.append(f"months missing between {a} and {b}")
        elif months[a]["start"] + timedelta(days=months[a]["days"]) != months[b]["start"]:
            wrong.append(f"{b[0]}-{b[1]:02d} starts {months[b]['start']}, but {a[0]}-{a[1]:02d} ends "
                         f"{months[a]['start'] + timedelta(days=months[a]['days'] - 1)}")
    return wrong


def check_against(months):
    """Months whose first day differs from the table our pages use (services/bs_calendar)."""
    return [(k, v["start"], bs_calendar.to_ad(*k)) for k, v in sorted(months.items())
            if bs_calendar.to_ad(*k) not in (None, v["start"])]


# ── into the database ──────────────────────────────────────────────────────

def _days(months):
    from core_analysis.models import NepaliCalendarDay
    for (y, m), month in sorted(months.items()):
        fy, q = bs_quarter(y, m)
        for i in range(month["days"]):
            d = month["start"] + timedelta(days=i)
            row = month["info"].get(i + 1, {})
            yield NepaliCalendarDay(
                ad_date=d, bs_year=y, bs_month=m, bs_day=i + 1, bs_fiscal_year=fy, bs_quarter=q,
                ad_year=d.year, ad_month=d.month, ad_quarter=(d.month + 2) // 3, weekday=weekday(d),
                tithi=row.get("tithi", ""), event=row.get("event", ""), details=row.get("details", ""),
                is_holiday=row.get("holiday", False), is_marriage_date=row.get("marriage", False),
                is_bratabandha_date=row.get("bratabandha", False))


def _periods(days):
    """Whole months and quarters of both calendars, from the days themselves."""
    from core_analysis.models import NepaliCalendarPeriod as P
    spans = defaultdict(list)
    for d in days:
        spans[P.BS_MONTH, d.bs_year, d.bs_month].append(d.ad_date)
        spans[P.BS_QUARTER, d.bs_fiscal_year, d.bs_quarter].append(d.ad_date)
        spans[P.AD_MONTH, d.ad_year, d.ad_month].append(d.ad_date)
        spans[P.AD_QUARTER, d.ad_year, d.ad_quarter].append(d.ad_date)
    after = lambda d: d + timedelta(days=1)
    # The table starts and ends inside an English month, and inside a fiscal year: leave those parts out.
    whole = {
        P.BS_MONTH: lambda n, a, b: True,
        P.BS_QUARTER: lambda n, a, b: (b - a).days > 80,   # two months are at most 64 days
        P.AD_MONTH: lambda n, a, b: a.day == 1 and after(b).day == 1,
        P.AD_QUARTER: lambda n, a, b: a.day == 1 and after(b).day == 1 and (a.month, b.month) == (3 * n - 2, 3 * n),
    }
    label = {
        P.BS_MONTH: lambda y, n: f"{BS_MONTHS[n]} {y}", P.BS_QUARTER: lambda y, n: f"{fiscal_year(y)} Q{n}",
        P.AD_MONTH: lambda y, n: f"{date(y, n, 1):%B %Y}", P.AD_QUARTER: lambda y, n: f"{y} Q{n}",
    }
    for (kind, y, n), span in spans.items():
        if whole[kind](n, span[0], span[-1]):
            yield P(kind=kind, year=y, number=n, label=label[kind](y, n), starts=span[0], ends=span[-1], days=len(span))


def load(months):
    """Replace both tables with ``months``, all or nothing. Returns (days, periods)."""
    from core_analysis.models import NepaliCalendarDay, NepaliCalendarPeriod
    wrong = check(months)
    if wrong:
        raise ValueError("; ".join(wrong[:5]))
    days = list(_days(months))
    periods = list(_periods(days))
    with transaction.atomic():
        NepaliCalendarDay.objects.all().delete()
        NepaliCalendarPeriod.objects.all().delete()
        NepaliCalendarDay.objects.bulk_create(days, batch_size=2000)
        NepaliCalendarPeriod.objects.bulk_create(periods, batch_size=2000)
    return len(days), len(periods)
