"""Live floorsheet capture from the in-house NEPSE UI feed (office LAN), during market hours.

The NEPSE UI app (http://192.168.1.29:5173/live-floorsheet) reads ``/api/live-floorsheet/``;
that endpoint answers only 11:00-15:00 NPT (403 "Market live feed is available only ..."
otherwise). Rows carry ``contract_id``, ``business_date``, ``trade_time``, ``stock_symbol``,
``contract_rate``, ``contract_quantity``, ``contract_amount`` (+ broker ids when present).
The response is a plain list or a paged object ``{count, num_pages, next, results}`` like the
app's other endpoints (``page_size`` / ``pageno``).

Each poll stores new trades keyed on ``contract_id`` (never duplicates) and stops paging
once it reaches trades already stored, so a poll every minute stays cheap even late in the
session. Field names are read tolerantly (snake_case or camelCase) because the feed has not
been seen with live data yet; the raw row is kept in ``raw``.
"""
from __future__ import annotations

import os
from datetime import datetime, time
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import requests
from django.utils import timezone

NPT = ZoneInfo("Asia/Kathmandu")
URL = os.environ.get("LIVE_FLOORSHEET_URL", "http://192.168.1.29:5173/api/live-floorsheet/")
PAGE_SIZE = 500
MAX_PAGES = 200
OPEN, CLOSE = time(11, 0), time(15, 0)

_KEYS = {
    "contract_id": ("contract_id", "contractId", "contract_no", "contractNo", "id"),
    "business_date": ("business_date", "businessDate", "date"),
    "trade_time": ("trade_time", "tradeTime", "trade_book_time", "tradeBookTime", "time"),
    "symbol": ("stock_symbol", "stockSymbol", "symbol"),
    "rate": ("contract_rate", "contractRate", "rate", "price"),
    "quantity": ("contract_quantity", "contractQuantity", "quantity", "qty"),
    "amount": ("contract_amount", "contractAmount", "amount"),
    "buyer": ("buyer_member_id", "buyerMemberId", "buyer_broker", "buyer", "buyerBroker"),
    "seller": ("seller_member_id", "sellerMemberId", "seller_broker", "seller", "sellerBroker"),
}


class FeedClosed(Exception):
    """The feed answered outside market hours (403)."""


def _get(row: dict, field: str):
    for k in _KEYS[field]:
        if row.get(k) not in (None, ""):
            return row[k]
    return None


def _dec(v):
    try:
        return Decimal(str(v).replace(",", "")) if v not in (None, "") else None
    except InvalidOperation:
        return None


def _int(v):
    try:
        return int(float(str(v).replace(",", ""))) if v not in (None, "") else None
    except ValueError:
        return None


def _when(v, day):
    """Feed time -> aware datetime. Accepts ISO datetimes or a bare 'HH:MM:SS' on ``day``."""
    if not v:
        return None
    s = str(v).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            t = time.fromisoformat(s[:8])
        except ValueError:
            return None
        dt = datetime.combine(day, t)
    return dt if dt.tzinfo else dt.replace(tzinfo=NPT)


def parse_row(row: dict, today=None) -> dict | None:
    """One feed row -> model fields, or None if it has no contract id / symbol."""
    cid, sym = _get(row, "contract_id"), _get(row, "symbol")
    if cid in (None, "") or not sym:
        return None
    today = today or timezone.localdate()
    bd = _get(row, "business_date")
    try:
        day = datetime.fromisoformat(str(bd)[:10]).date() if bd else today
    except ValueError:
        day = today
    return {
        "contract_id": str(cid), "business_date": day, "trade_time": _when(_get(row, "trade_time"), day),
        "symbol": str(sym).strip().upper(), "rate": _dec(_get(row, "rate")), "quantity": _int(_get(row, "quantity")),
        "amount": _dec(_get(row, "amount")), "buyer": _int(_get(row, "buyer")), "seller": _int(_get(row, "seller")),
        "raw": row,
    }


def market_open(now=None) -> bool:
    now = (now or timezone.now()).astimezone(NPT)
    return now.weekday() < 5 and OPEN <= now.time() <= time(15, 5)        # NEPSE trades Mon-Fri


def _fetch(session, page: int):
    r = session.get(URL, params={"page_size": PAGE_SIZE, "pageno": page}, timeout=30,
                    headers={"Accept": "application/json"})
    if r.status_code == 403:
        raise FeedClosed(r.json().get("detail", "feed closed") if "json" in r.headers.get("content-type", "") else "feed closed")
    r.raise_for_status()
    data = r.json()
    if isinstance(data, list):
        return data, 1
    rows = data.get("results") or data.get("data") or []
    if isinstance(rows, dict):
        # Since 2026-12-03 the feed wraps a page as results = {business_date, totals...,
        # records: [...]}; iterating that dict yielded its keys (str) and broke parse_row.
        rows = rows.get("records") or []
    return rows, int(data.get("num_pages") or 1)


def poll(session=None, log=print) -> dict:
    """Fetch new trades and store them. Returns counts. Raises FeedClosed outside hours.

    Walks from the newest end of the feed and stops at the first page with nothing new:
    newest-first feeds go page 1, 2, 3 ...; oldest-first feeds go from the last page back.
    """
    from core_analysis.models import LiveFloorsheetTrade

    session = session or requests.Session()

    def parse(batch):
        return [p for p in (parse_row(x) for x in batch) if p]

    def store(parsed):
        """Save the new rows; returns (number new, whether the page already held stored trades)."""
        ids = [p["contract_id"] for p in parsed]
        have = set(LiveFloorsheetTrade.objects.filter(contract_id__in=ids).values_list("contract_id", flat=True))
        new = [LiveFloorsheetTrade(**p) for p in parsed if p["contract_id"] not in have]
        LiveFloorsheetTrade.objects.bulk_create(new, ignore_conflicts=True)
        return len(new), bool(have)

    first, pages = _fetch(session, 1)
    p1 = parse(first)
    fetched, added = len(first), 0
    times = [p["trade_time"] for p in p1 if p["trade_time"]]
    newest_first = len(times) < 2 or times[0] >= times[-1]
    if pages <= 1 or newest_first:
        added, reached = store(p1)
        page = 2
        while not reached and page <= min(pages, MAX_PAGES):   # a stored trade = everything older is stored
            batch, _ = _fetch(session, page)
            fetched += len(batch)
            n, reached = store(parse(batch))
            added += n
            page += 1
    else:
        for page in range(pages, max(pages - MAX_PAGES, 0), -1):
            batch = first if page == 1 else _fetch(session, page)[0]
            if page != 1:
                fetched += len(batch)
            n, reached = store(parse(batch))
            added += n
            if reached:
                break
    res = {"fetched": fetched, "new": added, "pages": pages,
           "stored_today": LiveFloorsheetTrade.objects.filter(business_date=timezone.localdate()).count()}
    log(f"live floorsheet: {res['new']} new trades ({res['fetched']} read, {res['pages']} page(s)); "
        f"{res['stored_today']} stored today")
    return res


def summary(day=None, symbol: str = "", limit: int = 200) -> dict:
    """Today's captured trades for our own API: totals, per-symbol table and the latest trades."""
    from django.db.models import Count, Max, Min, Sum

    from core_analysis.models import LiveFloorsheetTrade

    day = day or timezone.localdate()
    qs = LiveFloorsheetTrade.objects.filter(business_date=day)
    if symbol:
        qs = qs.filter(symbol=symbol.upper())
    tot = qs.aggregate(trades=Count("id"), qty=Sum("quantity"), amount=Sum("amount"),
                       first=Min("trade_time"), last=Max("trade_time"))
    by_symbol = list(qs.values("symbol").annotate(trades=Count("id"), qty=Sum("quantity"), amount=Sum("amount"),
                                                  high=Max("rate"), low=Min("rate"), last_time=Max("trade_time"))
                     .order_by("-amount")[:400])
    last_rate = {}
    for sym, rate in qs.order_by("symbol", "-trade_time", "-contract_id").values_list("symbol", "rate"):
        last_rate.setdefault(sym, rate)
    for s in by_symbol:
        s["ltp"] = float(last_rate.get(s["symbol"]) or 0) or None
        for k in ("amount", "high", "low"):
            s[k] = float(s[k]) if s[k] is not None else None
        s["last_time"] = s["last_time"].astimezone(NPT).strftime("%H:%M:%S") if s["last_time"] else None
    latest = [{"contract_id": t.contract_id, "time": t.trade_time.astimezone(NPT).strftime("%H:%M:%S") if t.trade_time else None,
               "symbol": t.symbol, "rate": float(t.rate) if t.rate is not None else None, "quantity": t.quantity,
               "amount": float(t.amount) if t.amount is not None else None, "buyer": t.buyer, "seller": t.seller}
              for t in qs.order_by("-trade_time", "-contract_id")[:limit]]
    fmt = lambda d: d.astimezone(NPT).strftime("%H:%M:%S") if d else None
    return {"ok": True, "date": day.isoformat(), "symbol": symbol.upper(), "market_open": market_open(),
            "trades": tot["trades"], "quantity": tot["qty"], "amount": float(tot["amount"] or 0),
            "first_trade": fmt(tot["first"]), "last_trade": fmt(tot["last"]),
            "by_symbol": by_symbol, "latest": latest}
