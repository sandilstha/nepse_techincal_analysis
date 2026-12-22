"""NRB interest rates with history: T-bills, interbank, repo, deposit auctions, policy and bank rates.

Source: https://www.nrb.org.np/cmfm_rates/short_term_rates (also policy_rates, lending_rates).
Each "View More" page there has a graph form; the form's own request (action=get_rates) returns
a rate's readings between two dates, back to July 2007. Values are stored as published.

  sync()    download and store: full history for a rate we do not have, else the last 60 days
  report()  rows + chart for NEPSE Data -> NRB Data
"""
import html
import re
import time
from datetime import date, datetime, timedelta

import requests
from django.db import transaction
from django.utils import timezone

BASE = "https://www.nrb.org.np"
HEADERS = {"User-Agent": "Mozilla/5.0 (nepse-analytics rates sync)"}
TIMEOUT, PAUSE, TRIES = 60, 1.0, 4        # NRB drops the connection when asked too quickly
RECENT_DAYS = 60
PAGES = ("short_term_rates/57", "policy_rates/97", "lending_rates/87")   # each form lists every rate of its type

# section -> (label, NRB rate ids). A tenor NRB adds later ("40 Days") is a new deposit auction.
SECTIONS = {
    "tbill": ("Treasury bills", (58, 59, 60, 61)),
    "interbank": ("Interbank rate", (62, 92)),
    "corridor": ("Policy rate corridor", (99, 98, 100)),
    "bank_rate": ("Bank rate and SLF", (80, 86)),
    "crr": ("Cash reserve ratio (CRR)", (77, 78, 79)),
    "deposit": ("Deposit rates of banks", (87, 88, 89)),
    "lending": ("Lending and base rate of banks", (90, 91)),
    "auction": ("Deposit auction", (73,)),
    "repo": ("Repo", (93, 64, 106, 101, 74, 107)),
    "reverse_repo": ("Reverse repo", (66, 108, 103, 96, 109, 95)),
    "refinance": ("Refinance rates", (82, 102, 83, 85)),
    "other": ("Other", ()),
}
HEADINGS = {63, 65, 67, 72, 76, 81}       # options that are only section titles on NRB's form
NAMES = {                                  # where NRB's own label is unclear without its page
    62: "Weighted average interbank rate (daily)", 92: "Weighted average interbank rate (monthly)",
    99: "Policy rate (overnight repo)", 98: "Ceiling rate (standing liquidity facility)",
    100: "Floor rate (standing deposit facility)", 86: "Standing liquidity facility (SLF) rate",
    73: "14 Days (2016-2018)", 74: "14 Days (2016-2019)", 93: "Overnight",
    87: "Average deposit rate", 88: "Saving deposit", 89: "Fixed deposit",
    90: "Average lending rate", 91: "Base rate (commercial banks)",
    85: "Export credit in foreign currency (margin over the benchmark rate)",
}
STEPPED = {"corridor", "bank_rate", "crr", "refinance"}     # set by decision, so flat until changed
KEY_RATES = (59, 62, 99)                   # chart on the overview
MAX_LINES = 4


class NrbRatesError(Exception):
    pass


# ── Download ───────────────────────────────────────────────────────────────

def _ask(fn):
    for attempt in range(TRIES):
        try:
            r = fn()
            r.raise_for_status()
            return r
        except requests.RequestException as exc:
            if attempt == TRIES - 1:
                raise NrbRatesError(str(exc)) from exc
            time.sleep(PAUSE * 5 * (attempt + 1))


def parse_options(page):
    """(rate_type, [(id, NRB label)]) from a "View More" page."""
    kind = re.search(r'name="rate_type"\s+value="(\w+)"', page)
    return (kind.group(1) if kind else None,
            [(int(i), html.unescape(n).strip()) for i, n in re.findall(r'<option value="(\d+)">(.*?)</option>', page)])


def classify(rate_id, label):
    """(section, name, position) of a rate."""
    section = next((s for s, (_, ids) in SECTIONS.items() if rate_id in ids), None)
    days = re.match(r"(\d+)\s*days", label, re.I)
    if section is None:
        section = "auction" if days else "other"
    name = NAMES.get(rate_id) or (f"{days.group(1)} Days" if days else label)
    ids = SECTIONS[section][1]
    within = ids.index(rate_id) if rate_id in ids and section != "auction" else int(days.group(1)) if days else 900
    return section, name, 1000 * list(SECTIONS).index(section) + within


def parse_values(data):
    """{date: [distinct values in NRB's order, current one last]}; 1970 is NRB's "no date"."""
    out = {}
    for label, v in zip(data.get("label") or [], data.get("values") or []):
        d = datetime.strptime(label, "%B %d, %Y").date()
        if d.year < 1990 or v is None:
            continue
        seen, v = out.setdefault(d, []), round(float(v), 4)
        if v in seen:
            seen.remove(v)
        seen.append(v)
    return out


def store(rate, values):
    """Write the dates whose values differ from ours; dates NRB no longer lists are kept."""
    from core_analysis.models import NrbRateValue
    if not values:
        return 0
    have = {}
    for d, v in (NrbRateValue.objects.filter(rate=rate, date__gte=min(values), date__lte=max(values))
                 .order_by("date", "seq").values_list("date", "value")):
        have.setdefault(d, []).append(float(v))
    changed = [d for d, v in values.items() if have.get(d) != v]
    with transaction.atomic():
        NrbRateValue.objects.filter(rate=rate, date__in=changed).delete()
        NrbRateValue.objects.bulk_create(
            [NrbRateValue(rate=rate, date=d, seq=i, value=v) for d in changed for i, v in enumerate(values[d])],
            batch_size=2000)
    return len(changed)


def sync(full=False, log=lambda s: None):
    from core_analysis.models import NrbRate
    today = timezone.localdate() + timedelta(days=1)
    stats = {"rates": 0, "dates": 0, "errors": []}
    with requests.Session() as s:
        s.headers.update(HEADERS)
        for page in PAGES:
            kind, options = parse_options(_ask(lambda: s.get(f"{BASE}/cmfm_rates/{page}", timeout=TIMEOUT)).text)
            if not kind or not options:
                raise NrbRatesError(f"{page}: the rate list was not found, NRB may have changed the page")
            for rid, label in options:
                if rid in HEADINGS:
                    continue
                section, name, pos = classify(rid, label)
                rate, _ = NrbRate.objects.update_or_create(
                    rate_id=rid, defaults={"rate_type": kind, "section": section, "name": name, "position": pos})
                start = date(1990, 1, 1) if full or not rate.values.exists() else today - timedelta(days=RECENT_DAYS)
                try:
                    time.sleep(PAUSE)
                    reply = _ask(lambda: s.post(f"{BASE}/wp-admin/admin-ajax.php", timeout=TIMEOUT, data={
                        "action": "get_rates", "rate_type": kind, "rate_id": rid,
                        "date_from": start.isoformat(), "date_to": today.isoformat()})).json()
                    if not reply.get("success"):
                        raise NrbRatesError("NRB refused the request")
                    n = store(rate, parse_values(reply["data"]))
                except (NrbRatesError, ValueError, KeyError) as exc:
                    stats["errors"].append(f"{section} {name}: {exc}")
                    continue
                NrbRate.objects.filter(pk=rid).update(checked_at=timezone.now())
                stats["rates"] += 1
                stats["dates"] += n
                if n:
                    log(f"  {SECTIONS[section][0]}, {name}: {n} date(s) new or changed")
    return stats


# ── Report ─────────────────────────────────────────────────────────────────

def choices():
    """[(section key, label, [(rate id, name)])] for the picker: rates that have readings."""
    from core_analysis.models import NrbRate
    groups = {}
    for r in NrbRate.objects.filter(values__value__gt=0).distinct():
        groups.setdefault(r.section, []).append((r.rate_id, r.name))
    return [(k, label, groups[k]) for k, (label, _) in SECTIONS.items() if k in groups]


def _day(text):
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        return None


def report(p):
    """``rate`` = "" (newest reading of every rate), "s-<section>" or "r-<id>" (history)."""
    from core_analysis.models import NrbRate, NrbRateValue
    pick, start, end = p.get("rate") or "", _day(p.get("start")), _day(p.get("end"))
    rates = NrbRate.objects.all()
    if pick.startswith("s-"):
        rates = rates.filter(section=pick[2:])
    elif pick.startswith("r-") and pick[2:].isdigit():
        rates = rates.filter(rate_id=int(pick[2:]))
    else:
        pick = ""
    rates = {r.rate_id: r for r in rates}
    series = {}
    qs = NrbRateValue.objects.filter(rate__in=rates, value__gt=0)       # 0 = nothing published
    if end:
        qs = qs.filter(date__lte=end)
    for rid, d, v in qs.order_by("rate__position", "date", "seq").values_list("rate_id", "date", "value"):
        series.setdefault(rid, []).append((d, float(v)))

    rows = []
    for rid, pts in series.items():
        r = rates[rid]
        for i in (range(len(pts)) if pick else (len(pts) - 1,)):
            d, v = pts[i]
            if pick and start and d < start:
                continue
            was = pts[i - 1] if i else None
            rows.append({"date": d.isoformat(), "section": SECTIONS[r.section][0], "rate": r.name, "value": v,
                         "change": round(v - was[1], 4) if was else None, "prev": was[1] if was else None,
                         "prev_date": was[0].isoformat() if was else None})
    if pick:
        rows = sorted(rows[::-1], key=lambda x: x["date"], reverse=True)      # newest first, also within a date

    if pick:
        shown = sorted(series, key=lambda k: -len(series[k]))[:MAX_LINES]
        shown = [k for k in series if k in shown]
        title = (SECTIONS[rates[shown[0]].section][0] + (f": {rates[shown[0]].name}" if pick[0] == "r" else "")) if shown else ""
        if pick[0] == "s" and len(series) > len(shown):
            title += f" ({len(shown)} of {len(series)} periods with the most readings)"
        since = start
    else:
        shown = [k for k in KEY_RATES if k in series]
        title = "Key short-term rates"
        since = start or (max(pts[-1][0] for pts in series.values()) - timedelta(days=5 * 365) if series else None)
    lines, today = [], timezone.localdate()
    for k in shown:
        daily = dict(series[k])                                          # same date twice: the last is current
        pts = [[d.isoformat(), v] for d, v in daily.items() if not since or d >= since]
        step = rates[k].section in STEPPED
        if step and series[k]:                                           # in force until NRB changes it
            until, (last_day, last) = min(end or today, today), series[k][-1]
            if since and since > series[k][0][0] and (not pts or pts[0][0] > since.isoformat()):
                pts.insert(0, [since.isoformat(), [v for d, v in series[k] if d <= since][-1]])
            if until > max(last_day, since or last_day):
                pts.append([until.isoformat(), last])
        if pts:
            lines.append({"name": rates[k].name if pick else {59: "91-day T-bill", 62: "Interbank", 99: "Policy rate"}[k],
                          "step": step, "data": pts})
    checked = max((r.checked_at for r in rates.values() if r.checked_at), default=None)
    meta = {"count": len(rows), "chart": {"title": title, "lines": lines},
            "checked": timezone.localtime(checked, timezone.get_fixed_timezone(345)).strftime("%d %b %Y, %H:%M") if checked else None}
    if not pick:
        meta["scope"] = f"Newest reading of each rate{f' up to {end.isoformat()}' if end else ''}"
    elif rows:
        meta["from"], meta["to"] = rows[-1]["date"], rows[0]["date"]
    return {"rows": rows, "meta": meta}
