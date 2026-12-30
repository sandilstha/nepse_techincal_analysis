"""Coming dates for the shares in one portfolio (the "Dates for your shares" card).

One row per share and dividend: until when to keep it, what it pays on the quantity held, and the
book close and meeting. The dates are the market calendar's (services/market_calendar), so both
pages always agree.

Keep until: NEPSE takes the dividend off the price after the last session before the book closes.
Whoever owns the share at the end of that session gets the dividend, even if it is sold afterwards.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

from core_analysis.services import market_calendar as mc
from core_analysis.services.proposed_dividend import face_value

DAYS_AHEAD = 90
DAYS_BACK = 75             # a meeting can be held this long after its book close
SHOWN = 6                  # rows before "Show all"
UNDATED_DAYS = 180         # an older declaration without a book close date is not coming any more


def _when(iso, today):
    """A date as the card shows it, or None."""
    if not iso:
        return None
    d = date.fromisoformat(iso)
    n = (d - today).days
    return {"date": d, "bs": mc.bs_label(d, year=False), "days": n,
            "text": "today" if n == 0 else "tomorrow" if n == 1 else f"in {n} days" if n > 1 else ""}


def _pays(quantity, bonus, cash, par):
    """What the dividend is on this quantity: whole bonus shares, and rupees before tax."""
    text = " + ".join(f"{v:g}% {what}" for v, what in ((bonus, "bonus"), (cash, "cash")) if v)
    return {"text": text, "shares": int(quantity * bonus / 100 + 1e-9),
            "rupees": round(quantity * cash / 100 * par, 2)}


def build(portfolio, today=None):
    """{"rows": [...], "keep": n, "shares": n, "rupees": Rs, ...} for the portfolio's own holdings."""
    from core_analysis.models import CompanyProfile, ProposedDividend

    today = today or mc.nepal_today()
    held = {h.symbol: float(h.quantity or 0) for h in portfolio.holdings.all() if (h.quantity or 0) > 0}
    if not held:
        return {"rows": [], "held": 0}
    profile = {s: (n, sector) for s, n, sector in CompanyProfile.objects.filter(symbol__in=held)
               .values_list("symbol", "security_name", "sector_name")}
    par = {s: face_value(s, profile.get(s, ("", ""))[1]) for s in held}
    found = defaultdict(lambda: defaultdict(list))
    for e in mc.events(today - timedelta(days=DAYS_BACK), today + timedelta(days=DAYS_AHEAD), today):
        if e["symbol"] in held:
            found[e["symbol"]][e["kind"]].append(e)

    now, rows = today.isoformat(), []

    def row(symbol, book=None, meeting=None, other=()):
        pays = _pays(held[symbol], book["bonus"], book["cash"], par[symbol]) if book and (book["bonus"] or book["cash"]) else None
        r = {"symbol": symbol, "name": profile.get(symbol, ("", ""))[0], "listed": symbol in profile, "quantity": held[symbol],
             "unit": "units" if profile.get(symbol, ("", ""))[1] == "Mutual Fund" else "shares",
             "pays": pays, "keep": _when(book["last_buy"], today) if pays else None,
             "book": _when(book["date"], today) if book else _when(meeting["book"], today) if meeting else None,
             "meeting": {**_when(meeting["date"], today), "label": meeting["label"], "venue": meeting["venue"].partition(" (Attendance")[0],
                         "pdf": meeting["pdf"], "moved": bool(meeting["moved_from"])} if meeting else None,
             "other": [{**_when(e["date"], today), "what": e["text"]} for e in other]}
        ahead = [x["date"] for x in (r["keep"], r["book"], r["meeting"], *r["other"]) if x and x["days"] >= 0]
        r["next"] = min(ahead)
        rows.append(r)

    for symbol, kinds in found.items():
        meetings = [e for k in ("agm", "sgm") for e in kinds[k] if e["date"] >= now]
        other = [e for e in kinds["other"] if e["date"] >= now]
        for book in kinds["book"]:
            meeting = next((m for m in meetings if m["date"] == book["meeting"]), None)
            if book["date"] >= now or meeting:
                row(symbol, book, meeting, other)
                other = []
                meetings = [m for m in meetings if m is not meeting]
        for meeting in meetings:
            row(symbol, None, meeting, other)
            other = []
        if other:
            row(symbol, other=other)
    # Dividends that can still be kept or lost come first; the rest is only for information.
    rows.sort(key=lambda r: (not (r["keep"] and r["keep"]["days"] >= 0), r["next"], r["symbol"]))

    dated = {(e["symbol"], e["fy"][:4]) for kinds in found.values() for e in kinds["book"]}
    undated = [{"symbol": p.symbol, "listed": p.symbol in profile,
                "pays": _pays(held[p.symbol], float(p.bonus_percent or 0), float(p.cash_percent or 0), par[p.symbol])}
               for p in ProposedDividend.objects.filter(symbol__in=held, bookclose_date=None,
                                                        announcement_date__gte=today - timedelta(days=UNDATED_DAYS))
               .exclude(bookclose_status="Closed").order_by("symbol")
               if (p.symbol, p.fiscal_year[:4]) not in dated and (p.bonus_percent or p.cash_percent)]
    for i, r in enumerate(rows):
        r["extra"] = i >= SHOWN
    coming = [r for r in rows if r["keep"] and r["keep"]["days"] >= 0]
    return {"rows": rows, "undated": undated, "held": len(held), "with_date": len({r["symbol"] for r in rows}),
            "more": max(0, len(rows) - SHOWN), "keep": len(coming), "days": DAYS_AHEAD,
            "shares": sum(r["pays"]["shares"] for r in coming), "rupees": sum(r["pays"]["rupees"] for r in coming)}
