"""Market calendar (/calendar/): what happens on each day, past and coming.

    Holidays          NEPSE's own holiday list
    AGM / SGM         the notices companies file with NEPSE; ShareSansar's AGM list adds the
                      venue, time and agenda, and companies that file nothing with NEPSE
    Book closures     our proposed_dividends table, and the meeting notices for the rest
    Other dates       lock-ins, maturities, bonus listings (our tables) and BS quarter ends
    Tithi, festivals  our nepali_calendar_days table. They never close the market: only NEPSE's list does

Things the notices get wrong, handled in ``read_date`` and ``merge``:
  * many companies type the Nepali date into NEPSE's form (9/30/2083 = 14 Jan 2027);
  * some type day/month instead of month/day;
  * a later notice can move the meeting. Minutes filed afterwards never do.

Last day to buy: NEPSE takes the bonus off the price after the last session BEFORE the book
closes, so that session is the last one with the dividend. Checked in Dec 2026 against NEPSE's
own price adjustment notices: the same day in 247 of 258 cases.
"""
from __future__ import annotations

import re
import time
from collections import defaultdict
from datetime import date, timedelta
from html import unescape
from urllib.parse import quote

import requests
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from core_analysis.management.commands.market_close_sync import CLOSED_WEEKDAYS, NPT
from core_analysis.services import proposed_dividend
from core_analysis.services.bs_calendar import to_ad, to_bs
from core_analysis.services.doed_hydro import BS_MONTHS
from core_analysis.services.live_floorsheet import API

SS_URL = "https://www.sharesansar.com/agm-list"
PDF_URL = "https://www.nepalstock.com/api/nots/security/fetchFiles?fileLocation="
SAME_MEETING = 45          # days: two dates this close are one meeting
NOTICE_PAGES = 10          # newest 1,000 notices, about half a year
FRESH_HOURS = 3            # the close sync runs three times; once is enough here

def nepal_today():
    """settings.TIME_ZONE is UTC, which is still yesterday until 05:45 in Nepal."""
    return timezone.now().astimezone(NPT).date()


# ── reading the notices ────────────────────────────────────────────────────

_DAY = r"(\d{1,2})/(\d{1,2})/(\d{4})"
_MEETING = re.compile(r"\b(?:AGM|SGM) Date ?: ?" + _DAY)
_BOOK = re.compile(r"Book Close Date ?: ?" + _DAY)
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}")


def _readings(m):
    """The dates a typed a/b/year can mean: month first, then day first; BS years converted."""
    a, b, y = (int(x) for x in m.groups())
    out = []
    for mo, d in ((a, b), (b, a)):
        try:
            v = to_ad(y, mo, d) if y > 2060 else date(y, mo, d)
        except ValueError:
            v = None
        if v and v not in out:
            out.append(v)
    return out


def read_date(m, published, held=False):
    """The meeting date. ``held``: the text is minutes, so the date is already past."""
    c = _readings(m)
    near = [v for v in c if -60 <= (v - published).days <= 120]
    if len(near) == 2 and not held:
        near = [v for v in near if v >= published] or near
    return (near or c or [None])[0]


def read_book_close(m, published, meeting, held=False):
    """The book close, or None when no reading falls between the notice and the meeting."""
    for v in _readings(m):
        if 0 <= (meeting - v).days <= 60 and (held or v >= published):
            return v
    return None


def ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def parse_notice(x):
    """A NEPSE disclosure -> MeetingNotice fields, or None when it gives no meeting date."""
    body, title = x.get("body") or "", x.get("title") or ""
    m = _MEETING.search(body)
    if not m or not x.get("publishedAt") or not x.get("symbol"):
        return None
    published = date.fromisoformat(x["publishedAt"][:10])
    held = "minute" in (title + body).lower()
    day = read_date(m, published, held)
    if not day:
        return None
    typ = re.search(r"AGM Type ?: ?(AGM|SGM)", body)
    kind = typ[1] if typ else "SGM" if re.search(r"SGM Date|Special General", body) else "AGM"
    no = re.search(r"AGM No ?: ?(\d{1,3})(?=\s|$)", body)
    fy = re.search(r"Fiscal Year ?: ?(.*?) ?AGM Type", body)
    bc = _BOOK.search(body)
    return {
        "source": "nepse", "source_key": str(x["id"]), "symbol": x["symbol"].upper()[:20],
        "company_name": (x.get("companyName") or "")[:255], "kind": kind,
        "label": f"{ordinal(int(no[1]))} {kind}" if no and int(no[1]) else kind,
        "fiscal_year": (fy[1].strip() if fy else "")[:30], "meeting_date": day,
        "bookclose_date": read_book_close(bc, published, day, held) if bc else None,
        "published": published, "is_minutes": held, "file_path": (x.get("filePath") or "")[:400],
    }


def _plain(v):
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", v or ""))).strip()


def parse_sharesansar(row, year):
    """A row of ShareSansar's AGM list -> MeetingNotice fields, or None without a date."""
    sym, label = _plain(row.get("symbol")).upper(), _plain(row.get("agm"))
    day, bc = _ISO.search(row.get("meeting_date") or ""), _ISO.search(row.get("bookclose_date") or "")
    if not sym or not day:
        return None
    label = re.sub(r"(\d)(ST|ND|RD|TH)\b", lambda m: m[1] + m[2].lower(), label).replace(" AND ", " and ")
    return {
        "source": "sharesansar", "source_key": f"{sym}|{label}|{year}"[:80], "symbol": sym[:20],
        "company_name": _plain(row.get("companyname"))[:255],
        "kind": "SGM" if "SGM" in label.upper() else "AGM", "label": label[:60], "fiscal_year": year[:30],
        "meeting_date": date.fromisoformat(day[0]),
        "bookclose_date": date.fromisoformat(bc[0]) if bc else None,
        "venue": _plain(row.get("venue_time"))[:255], "agenda": _plain(row.get("agenda")),
    }


# ── fetching ───────────────────────────────────────────────────────────────

def _api(path, **params):
    r = requests.get(API + path, params=params, timeout=60)
    r.raise_for_status()
    return r.json()


def save_holidays(rows, year):
    """Replace one AD year with NEPSE's list. An empty list changes nothing."""
    from core_analysis.models import MarketHoliday

    names = defaultdict(list)
    for r in rows:
        d, name = _ISO.search(r.get("holidayDate") or ""), (r.get("holidayDescription") or "").strip()
        if d and d[0][:4] == str(year) and name not in names[d[0]]:
            names[d[0]].append(name)
    if names:
        with transaction.atomic():
            MarketHoliday.objects.filter(date__year=year).delete()
            MarketHoliday.objects.bulk_create(MarketHoliday(date=date.fromisoformat(d), name=", ".join(v)[:120])
                                              for d, v in names.items())
    return len(names)


def _save(rows):
    from django.db import connection

    from core_analysis.models import MeetingNotice as M

    fields = ["symbol", "company_name", "kind", "label", "fiscal_year", "meeting_date", "bookclose_date",
              "venue", "agenda", "published", "is_minutes", "file_path", "synced_at"]
    now = timezone.now()
    objs = [M(**r, synced_at=now) for r in {(r["source"], r["source_key"]): r for r in rows}.values()]
    kw = {} if connection.vendor == "mysql" else {"unique_fields": ["source", "source_key"]}
    M.objects.bulk_create(objs, batch_size=500, update_conflicts=True, update_fields=fields, **kw)
    return len(objs)


def sync_notices(pages=NOTICE_PAGES):
    """NEPSE's company disclosures, newest first. ``pages=None`` reads all of them (since 2019)."""
    rows, page = [], 0
    while pages is None or page < pages:
        got = _api("/CorporateDisclosure", page=page, size=100)
        rows += filter(None, map(parse_notice, got["content"]))
        page += 1
        if got["isLast"]:
            break
    return _save(rows)


def sync_sharesansar(years=2):
    """Completed, today's and upcoming meetings of the newest fiscal years."""
    from core_analysis.models import MeetingNotice as M

    s = proposed_dividend._session()
    s.headers["Referer"] = SS_URL
    page = s.get(SS_URL, timeout=30, headers={"X-Requested-With": None, "Accept": "text/html"})
    page.raise_for_status()
    block = proposed_dividend._YEAR_SELECT_RE.search(page.text)
    if not block:
        raise RuntimeError("ShareSansar's AGM page has changed: no year list.")
    total = 0
    for year_id, year in proposed_dividend._YEAR_OPTION_RE.findall(block[0])[:years]:
        rows = []
        for status in (1, 0, -1):                      # completed, today, upcoming
            start = 0
            while True:
                time.sleep(proposed_dividend.THROTTLE_SECONDS)
                r = s.get(SS_URL, timeout=30, params={"year": year_id, "sector": 0, "listby": "AGM_DATE",
                                                      "status": status, "draw": 1, "start": start, "length": 50})
                r.raise_for_status()
                got = r.json()
                rows += got.get("data") or []
                start += 50
                if start >= (got.get("recordsFiltered") or 0):
                    break
                if not got.get("data"):
                    raise RuntimeError("ShareSansar stopped sending AGM rows part way.")
        rows = [r for r in (parse_sharesansar(x, year) for x in rows) if r]
        if rows:
            total += _save(rows)
            # A meeting that left the list was cancelled or renamed there.
            M.objects.filter(source="sharesansar", fiscal_year=year).exclude(
                source_key__in={r["source_key"] for r in rows}).delete()
    return total


def is_fresh():
    from core_analysis.models import MeetingNotice as M

    last = M.objects.filter(source="nepse").aggregate(m=Max("synced_at"))["m"]
    return bool(last and timezone.now() - last < timedelta(hours=FRESH_HOURS))


# ── putting the notices together ───────────────────────────────────────────

def merge(notices):
    """MeetingNotice rows -> one dict per meeting. NEPSE's date wins; differences are kept."""
    groups = defaultdict(list)
    for n in notices:
        groups[n.symbol, n.kind].append(n)
    out = []
    for (sym, kind), rows in groups.items():
        found = []

        def match(n):
            near = [m for m in found if abs((m["date"] - n.meeting_date).days) <= SAME_MEETING]
            if near:
                return min(near, key=lambda m: abs((m["date"] - n.meeting_date).days))
            if n.published and n.fiscal_year:           # moved by more than SAME_MEETING days
                return next((m for m in found if m["fy"] == n.fiscal_year and n.published <= m["date"]), None)

        def new(n):
            m = {"symbol": sym, "kind": kind, "name": n.company_name, "date": n.meeting_date, "label": n.label,
                 "fy": n.fiscal_year, "book": n.bookclose_date, "venue": "", "agenda": "", "pdf": "",
                 "moved_from": None, "other_date": None, "nepse": n.source == "nepse"}
            found.append(m)
            return m

        for n in sorted((n for n in rows if n.source == "nepse"), key=lambda n: (n.published, int(n.source_key))):
            m = match(n) or new(n)
            if n.is_minutes:
                m["pdf"] = m["pdf"] or n.file_path
                continue
            if n.meeting_date != m["date"]:
                m["moved_from"], m["date"] = m["date"], n.meeting_date
            m["book"], m["pdf"] = n.bookclose_date or m["book"], n.file_path or m["pdf"]
            if n.label != kind:
                m["label"] = n.label
        for n in (n for n in rows if n.source == "sharesansar"):
            m = match(n) or new(n)
            m["venue"], m["agenda"] = n.venue, n.agenda
            m["name"] = m["name"] or n.company_name
            if n.label not in ("", kind):
                m["label"] = n.label
            m["book"] = n.bookclose_date or m["book"]     # it corrects dates mistyped at NEPSE
            if n.meeting_date != m["date"]:
                m["other_date"] = n.meeting_date
        out += found
    return out


# ── days ───────────────────────────────────────────────────────────────────

class Days:
    """Which days NEPSE trades: real sessions in the past, the weekday and holiday list ahead."""

    def __init__(self, start, end):
        from core_analysis.models import MarketHoliday, NepseMarketIndex

        lo = start - timedelta(days=40)
        self.holidays = dict(MarketHoliday.objects.filter(date__gte=lo, date__lte=end).values_list("date", "name"))
        self.sessions = set(NepseMarketIndex.objects.filter(business_date__gte=lo, business_date__lte=end)
                            .values_list("business_date", flat=True).distinct())
        self.last = NepseMarketIndex.objects.aggregate(m=Max("business_date"))["m"] or date.min

    def is_open(self, d):
        if d <= self.last:
            return d in self.sessions
        return d.weekday() not in CLOSED_WEEKDAYS and d not in self.holidays

    def why_closed(self, d):
        if self.is_open(d):
            return ""
        return self.holidays.get(d) or ("Weekend" if d.weekday() in CLOSED_WEEKDAYS else "No trading")

    def session_before(self, d):
        for _ in range(30):
            d -= timedelta(days=1)
            if self.is_open(d):
                return d
        return None


def bs_label(d, year=True):
    bs = to_bs(d)
    return f"{bs[2]} {BS_MONTHS[bs[1]]}" + (f" {bs[0]}" if year else "") if bs else ""


def quarter_ends(start, end):
    """{date: text}: the last day of each quarter of the BS fiscal year (Shrawan to Ashadh)."""
    out = {}
    for y in range(to_bs(start)[0], to_bs(end)[0] + 1):
        for q, month in ((1, 6), (2, 9), (3, 12), (4, 3)):
            nxt = to_ad(y + (month == 12), month % 12 + 1)
            if nxt and start <= nxt - timedelta(days=1) <= end:
                fy = y if month in (6, 9, 12) else y - 1
                out[nxt - timedelta(days=1)] = (f"Fiscal year {fy}/{(fy + 1) % 100:02d} ends" if q == 4
                                                else f"Quarter {q} of {fy}/{(fy + 1) % 100:02d} ends")
    return out


def _num(v):
    return float(v) if v else 0.0


def events(start, end, today=None):
    """[{date, kind, …}] for start..end, in order. kind: holiday, last, book, agm, sgm, other.

    ``last`` is the last day to buy for a dividend whose book closes on ``book``.
    """
    from core_analysis.models import (BondValuation, CompanyProfile, MarketHoliday, MeetingNotice,
                                      MutualFundProfile, PromoterLockIn, ProposedDividend)

    today = today or nepal_today()
    names = dict(CompanyProfile.objects.values_list("symbol", "security_name"))
    ahead = end + timedelta(days=30)                     # a book close after ``end`` can have its last day inside
    days = Days(start, ahead)
    out = []

    def add(d, kind, symbol="", **kw):
        if d and start <= d <= end:
            name = names.get(symbol) or kw.pop("name", "")
            kw.pop("name", None)
            out.append({"date": d.isoformat(), "kind": kind, "symbol": symbol, "name": name,
                        "listed": symbol in names, **kw})

    for d, name in MarketHoliday.objects.filter(date__range=(start, end)).values_list("date", "name"):
        add(d, "holiday", text=name)

    pad = timedelta(days=75)
    meetings = merge(MeetingNotice.objects.filter(meeting_date__range=(start - pad, end + pad)))
    for m in meetings:
        add(m["date"], m["kind"].lower(), m["symbol"], name=m["name"], label=m["label"], fy=m["fy"],
            venue=m["venue"], agenda=m["agenda"], pdf=PDF_URL + quote(m["pdf"]) if m["pdf"] else "",
            book=m["book"].isoformat() if m["book"] else "",
            moved_from=m["moved_from"].isoformat() if m["moved_from"] else "",
            other_date=m["other_date"].isoformat() if m["other_date"] else "", nepse=m["nepse"])

    def closure(d, symbol, name, bonus, cash, fy, meeting):
        """The book close, and the last day to buy when there is a dividend to buy for."""
        last = days.session_before(d) if bonus or cash else None
        div = {"name": name, "bonus": bonus, "cash": cash, "fy": fy}
        add(d, "book", symbol, meeting=meeting, last_buy=last.isoformat() if last else "",
            late=bool(last and last < today), **div)
        add(last, "last", symbol, book=d.isoformat(), **div)

    dividends = defaultdict(list)
    for p in ProposedDividend.objects.filter(bookclose_date__range=(start - pad, end + pad)):
        dividends[p.symbol].append(p.bookclose_date)
        held = [m for m in meetings if m["symbol"] == p.symbol and 0 <= (m["date"] - p.bookclose_date).days <= 60]
        meeting = min(held, key=lambda m: m["date"])["date"].isoformat() if held else ""
        if start <= p.bookclose_date <= ahead:
            closure(p.bookclose_date, p.symbol, p.company_name, _num(p.bonus_percent), _num(p.cash_percent),
                    p.fiscal_year, meeting)
    # Closures only the meeting notice gives: a dividend whose own date is still blank, or none.
    undated = {(p.symbol, p.fiscal_year[:4]): p for p in ProposedDividend.objects.filter(bookclose_date=None)}
    for m in meetings:
        b = m["book"]
        if b and start <= b <= ahead and not any(abs((b - d).days) <= SAME_MEETING for d in dividends[m["symbol"]]):
            p = undated.get((m["symbol"], m["fy"][:4]))
            bonus, cash = (_num(p.bonus_percent), _num(p.cash_percent)) if p else (0.0, 0.0)
            closure(b, m["symbol"], m["name"], bonus, cash, m["fy"], m["date"].isoformat())

    for p in ProposedDividend.objects.filter(bonus_listing_date__range=(start, end)):
        add(p.bonus_listing_date, "other", p.symbol, name=p.company_name,
            text=f"Bonus shares listed ({_num(p.bonus_percent):g}%, {p.fiscal_year})")
    for p in ProposedDividend.objects.filter(distribution_date__range=(start, end), cash_percent__gt=0):
        add(p.distribution_date, "other", p.symbol, name=p.company_name,
            text=f"Cash dividend paid ({_num(p.cash_percent):g}%, {p.fiscal_year})")
    for p in PromoterLockIn.objects.filter(promoter_lockin_till__range=(start, end)):
        add(p.promoter_lockin_till, "other", p.symbol, text="Promoter lock-in ends")
    for p in PromoterLockIn.objects.filter(mf_lockin_till__range=(start, end)):
        add(p.mf_lockin_till, "other", p.symbol, text="Mutual funds' lock-in ends")
    for b in BondValuation.objects.filter(maturity_date__range=(start, end)):
        add(b.maturity_date, "other", b.symbol, name=b.security_name, text="Debenture matures")
    for f in MutualFundProfile.objects.filter(maturity_date__range=(start, end)):
        add(f.maturity_date, "other", f.symbol, text="Mutual fund matures")
    for d, text in quarter_ends(start, end).items():
        add(d, "other", text=text)

    order = {"holiday": 0, "last": 1, "book": 2, "agm": 3, "sgm": 4, "other": 5}
    out.sort(key=lambda e: (e["date"], order[e["kind"]], e["kind"] == "book" and not e["last_buy"], e["symbol"]))
    return out


# ── what the page asks for ─────────────────────────────────────────────────

def _nepali_days(start, end, holidays):
    """({date: tithi}, the festivals as events) from the Nepali calendar.

    ``find`` is what a search looks in: NEPSE often spells the same festival differently (Lhosar, Lhochar).
    """
    from core_analysis.models import NepaliCalendarDay

    rows = list(NepaliCalendarDay.objects.filter(ad_date__range=(start, end)))
    festivals = [{"date": r.ad_date.isoformat(), "kind": "festival", "symbol": "", "name": "", "listed": False,
                  "text": r.event or r.details, "all": r.details or r.event,
                  "find": f"{r.event}, {r.details}, {holidays.get(r.ad_date, '')}"} for r in rows if r.event or r.details]
    return {r.ad_date: r.tithi for r in rows}, festivals


def _day(d, days, today, tithi):
    bs = to_bs(d)
    return {"date": d.isoformat(), "bs_day": bs[2] if bs else None, "bs": bs_label(d), "tithi": tithi.get(d, ""),
            "open": days.is_open(d), "why": days.why_closed(d), "today": d == today}


def month(key="", nepali=False, today=None, day=None):
    """One calendar month in whole weeks (Sunday first).

    ``key``: 2026-12, or 2083-09 in BS; without it, the month ``day`` (or today) falls in.
    """
    today = today or nepal_today()
    day = day if day and to_bs(day) else today
    try:
        y, m = (int(x) for x in key.split("-"))
        first = to_ad(y, m) if nepali else date(y, m, 1)
    except ValueError:
        first = None
    if not first or not to_bs(first) or not to_bs(first + timedelta(days=45)):
        y, m = to_bs(day)[:2] if nepali else (day.year, day.month)
        first = to_ad(y, m) if nepali else date(y, m, 1)
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
    last = (to_ad(ny, nm) if nepali else date(ny, nm, 1)) - timedelta(days=1)
    start = first - timedelta(days=(first.weekday() + 1) % 7)
    end = last + timedelta(days=(5 - last.weekday()) % 7)
    days = Days(start, end)
    a, b = to_bs(first), to_bs(last)
    if nepali:
        title = f"{BS_MONTHS[m]} {y}"
        sub = f"{first:%B}{'' if first.year == last.year else f' {first.year}'} – {last:%B %Y}"
    else:
        title = f"{first:%B %Y}"
        sub = f"{BS_MONTHS[a[1]]}{'' if a[0] == b[0] else f' {a[0]}'} – {BS_MONTHS[b[1]]} {b[0]}"
    tithi, festivals = _nepali_days(start, end, days.holidays)
    cells, d = [], start
    while d <= end:
        cells.append({**_day(d, days, today, tithi), "in": first <= d <= last})
        d += timedelta(days=1)
    return {"key": f"{y}-{m:02d}", "prev": f"{py}-{pm:02d}", "next": f"{ny}-{nm:02d}", "nepali": nepali,
            "title": title, "sub": sub, "today": today.isoformat(), "days": cells,
            "events": events(start, end, today) + festivals, "tithi": bool(tithi.get(last)), **status(last)}


def status(shown_to=None):
    """How far NEPSE's holiday list reaches, and when the notices were last read."""
    from core_analysis.models import MarketHoliday, MeetingNotice

    last = MarketHoliday.objects.aggregate(m=Max("date"))["m"]
    read = MeetingNotice.objects.aggregate(m=Max("synced_at"))["m"]
    return {"holidays_to": last.isoformat() if last else "",
            "past_holidays": bool(shown_to and last and shown_to > last),
            "read_at": read.astimezone(NPT).strftime("%d %b %Y, %H:%M") if read else ""}


def undated_dividends(today=None):
    """Companies that declared a dividend in the last half year without a book close date yet."""
    from core_analysis.models import ProposedDividend

    today = today or nepal_today()
    return (ProposedDividend.objects.filter(bookclose_date=None, announcement_date__gte=today - timedelta(days=180))
            .exclude(bookclose_status="Closed").count())


def coming(n=7, today=None):
    """Every event from today for ``n`` days, with the days they fall on."""
    today = today or nepal_today()
    end = today + timedelta(days=n)
    days = Days(today, end)
    tithi, festivals = _nepali_days(today, end, days.holidays)
    got = events(today, end, today) + festivals
    return {"days": [_day(date.fromisoformat(d), days, today, tithi) for d in sorted({e["date"] for e in got})],
            "events": got, "undated": undated_dividends(today)}
