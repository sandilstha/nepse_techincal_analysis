"""Bulk kitta — the day's big orders, rebuilt from the floorsheet.

NEPSE's floorsheet lists CONTRACTS, not orders. One large order that sweeps the book
shows up as a run of contracts with CONSECUTIVE contract numbers in the same stock,
all stamped the same second, where ONE side is a single broker (the order) and the
other side is many brokers (the resting orders it filled). Example (2026-12-14):
UNHPL contracts …003453 – …003468, 16 contracts, 6,105 kitta, 391.30 → 390.00, every
one sold by broker 41 to 12 different buyers = one SELL order by broker 41.

Grouping: walk contracts in contract-number order; a contract joins the current order
when it is the same stock, the very next contract number, stamped the same second, and
one side stays a single broker. (Without broker numbers — the office live feed — same
stock + next number + same second.) The same-second rule matters: on 2026-12-14 NIMB
contract …5382 (14:23:20) shares buyer 42 with the 14:23:16 order before it but belongs
to broker 28's 10,000-kitta sell order that starts there.

Side of an order:
* confirmed — one seller and several buyers = SELL; one buyer and several sellers = BUY;
* likely    — only one broker on each side (or one contract), so the side comes from
  the price: rising through the order = buy, falling = sell, flat = compared with the
  stock's previous trade (uptick buy / downtick sell / unchanged = previous direction).
  Buying lifts the price as the order fills, selling lowers it.

Source: the official end-of-day floorsheet when it has the day (complete, with brokers);
otherwise today's live capture (live_floorsheet_trades).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, time, timedelta, timezone

from django.core.cache import cache
from django.db import DatabaseError
from django.utils import timezone as djtz

NPT = timezone(timedelta(hours=5, minutes=45))
PAYLOAD_VERSION = 3
DEFAULT_MIN_KITTA = 5000
MAX_RECENT = 400
CACHE_S = 30


def _hms(t):
    if t is None:
        return None
    if hasattr(t, "astimezone") and getattr(t, "tzinfo", None):
        t = t.astimezone(NPT)
    return t.strftime("%H:%M:%S")


def latest_day():
    from django.db.models import Max

    from core_analysis.models import LiveFloorsheetTrade, NepseFloorsheet

    live = LiveFloorsheetTrade.objects.aggregate(m=Max("business_date"))["m"]
    try:
        eod = NepseFloorsheet.objects.aggregate(m=Max("business_date"))["m"]
    except DatabaseError:              # table owned outside Django (absent in tests)
        eod = None
    days = [d for d in (live, eod) if d]
    return max(days) if days else None


# On a trading day Bulk Kitta belongs to today from the pre-open (10:45): it starts
# empty and fills as trades arrive, instead of showing yesterday until the first
# trade is stored. If nothing has traded by HOLIDAY_AFTER it is not a trading day
# (holiday), so the last session is shown again.
HOLIDAY_AFTER = time(11, 30)


def session_day(now=None):
    """The day Bulk Kitta shows: today from 10:45 on a trading day, else the last session."""
    from core_analysis.models import LiveFloorsheetTrade
    from core_analysis.services.live_floorsheet import NPT, OPEN

    now = (now or djtz.now()).astimezone(NPT)
    today = now.date()
    if now.weekday() < 5 and now.time() >= OPEN:
        if now.time() < HOLIDAY_AFTER or LiveFloorsheetTrade.objects.filter(business_date=today).exists():
            return today
    return latest_day()


def load_trades(day):
    """[(contract:int, symbol, buyer, seller, qty, rate, 'HH:MM:SS')], source, has_brokers."""
    from core_analysis.models import LiveFloorsheetTrade, NepseFloorsheet

    try:
        rows = list(NepseFloorsheet.objects.filter(business_date=day).values_list(
            "contract_no", "stock_symbol", "buyer", "seller", "quantity", "rate", "trade_time"))
    except DatabaseError:              # table owned outside Django (absent in tests)
        rows = []
    source = "eod"
    if not rows:
        rows = list(LiveFloorsheetTrade.objects.filter(business_date=day).values_list(
            "contract_id", "symbol", "buyer", "seller", "quantity", "rate", "trade_time"))
        source = "live"
    out = []
    for cid, sym, b, s, q, r, t in rows:
        try:
            cid = int(cid)
        except (TypeError, ValueError):
            continue
        if not sym or not q or r is None:
            continue
        out.append((cid, sym.strip().upper(), b, s, int(q), float(r), _hms(t)))
    out.sort(key=lambda x: x[0])
    has_brokers = bool(out) and sum(1 for x in out if x[2] is not None and x[3] is not None) >= 0.9 * len(out)
    return out, source, has_brokers


def group_orders(trades, has_brokers=True):
    """Contracts -> orders with a side. Pure function (tested)."""
    orders, cur = [], None
    last_rate, last_dir = {}, {}

    def close(o):
        if o is None:
            return
        sym = o["symbol"]
        nb, ns = len(o["_buyers"]), len(o["_sellers"])
        side, likely = None, True
        if has_brokers and o["contracts"] > 1 and ns == 1 and nb > 1:
            side, likely = "sell", False
        elif has_brokers and o["contracts"] > 1 and nb == 1 and ns > 1:
            side, likely = "buy", False
        else:
            first, last = o["rate_from"], o["rate_to"]
            prev = o["_prev_rate"]
            if last > first:
                side = "buy"
            elif last < first:
                side = "sell"
            elif prev is not None and first > prev:
                side = "buy"
            elif prev is not None and first < prev:
                side = "sell"
            else:
                side = o["_prev_dir"]
        if side == "sell":
            broker = next(iter(o["_sellers"])) if ns == 1 else None
        elif side == "buy":
            broker = next(iter(o["_buyers"])) if nb == 1 else None
        else:
            broker = None
        o.update(side=side, likely=likely, broker=broker,
                 avg=round(o["amount"] / o["kitta"], 2) if o["kitta"] else None,
                 amount=round(o["amount"], 2))
        for k in ("_buyers", "_sellers", "_prev_rate", "_prev_dir"):
            o.pop(k)
        orders.append(o)

    for cid, sym, b, s, q, r, t in trades:
        joins = (cur is not None and sym == cur["symbol"] and cid == cur["contract_to"] + 1
                 and (t is None or cur["time"] is None or t == cur["time"])
                 and (not has_brokers
                      or len(cur["_buyers"] | {b}) == 1 or len(cur["_sellers"] | {s}) == 1))
        if joins:
            cur["contracts"] += 1
            cur["kitta"] += q
            cur["amount"] += q * r
            cur["contract_to"] = cid
            cur["rate_to"] = r
            cur["_buyers"].add(b)
            cur["_sellers"].add(s)
        else:
            close(cur)
            cur = {"id": cid, "symbol": sym, "time": t, "contracts": 1, "kitta": q, "amount": q * r,
                   "contract_from": cid, "contract_to": cid, "rate_from": r, "rate_to": r,
                   "_buyers": {b}, "_sellers": {s},
                   "_prev_rate": last_rate.get(sym), "_prev_dir": last_dir.get(sym)}
        prev = last_rate.get(sym)
        if prev is not None and r != prev:
            last_dir[sym] = "buy" if r > prev else "sell"
        last_rate[sym] = r
    close(cur)
    return orders


def _official_prices(day, symbols):
    """{symbol: (close, previous_close)} from NEPSE's daily price table for ``day``
    (its close and its corporate-action-adjusted previous close), when synced."""
    from core_analysis.models import NepseDailyStockPrice

    return {s: (float(c), float(p) if p else None)
            for s, c, p in NepseDailyStockPrice.objects.filter(business_date=day, symbol__in=list(symbols))
            .values_list("symbol", "close_price", "previous_close") if c}


def _prev_closes(day, symbols):
    from core_analysis.models import NepseDailyStockPrice

    out = {}
    rows = (NepseDailyStockPrice.objects
            .filter(business_date__lt=day, business_date__gte=day - timedelta(days=20), symbol__in=list(symbols))
            .order_by("business_date").values_list("symbol", "close_price"))
    for sym, close in rows:
        if close:
            out[sym] = float(close)
    return out


def _day_payload(day):
    """Everything that does not depend on the viewer (cached)."""
    from core_analysis.services import accumulation as acc
    from core_analysis.services import broker_analytics as ba

    trades, source, has_brokers = load_trades(day)
    ck = f"bulk_orders_v{PAYLOAD_VERSION}_{day}_{source}_{len(trades)}"
    cached = cache.get(ck)
    if cached is not None:
        return cached
    orders = group_orders(trades, has_brokers)
    day_qty, last_px = defaultdict(int), {}
    for _cid, sym, _b, _s, q, r, _t in trades:
        day_qty[sym] += q
        last_px[sym] = r
    names = ba._company_names()
    non_equity = acc._non_equity_symbols()
    payload = {
        "date": day.isoformat(), "source": source, "has_brokers": has_brokers,
        "contracts": len(trades), "last_time": trades[-1][6] if trades else None,
        "last_contract": trades[-1][0] if trades else None,
        "orders": orders, "day_qty": dict(day_qty), "last_px": last_px,
        "prev_close": _prev_closes(day, last_px.keys()),
        "official": _official_prices(day, last_px.keys()),
        "names": {s: names.get(s) for s in last_px}, "non_equity": sorted(non_equity & set(last_px)),
    }
    cache.set(ck, payload, CACHE_S if source == "live" else 3600)
    return payload


def bulk_kitta(day=None, min_kitta=DEFAULT_MIN_KITTA, held=(), shares_only=False):
    """Big orders (>= min_kitta) of a day: recent list + per-company table."""
    from core_analysis.services import broker_analytics as ba
    from core_analysis.services import live_floorsheet as lf

    day = day or session_day()
    if not day:
        return {"ok": False, "reason": "No floorsheet captured yet."}
    if isinstance(day, str):
        day = date.fromisoformat(day)
    base = _day_payload(day)
    held = {s.upper() for s in held}
    non_eq = set(base["non_equity"])
    brokers = ba.broker_names()

    # Time order, not contract order: NEPSE contract numbers carry a 2-digit block
    # after the date (…14 01 xxxxxx, …14 04 xxxxxx), so across stocks a higher number
    # can be an EARLIER trade. Within one block numbers are sequential, which is all
    # the grouping relies on.
    big = sorted((o for o in base["orders"] if o["kitta"] >= min_kitta and o["side"]
                  and not (shares_only and o["symbol"] in non_eq)),
                 key=lambda o: (o["time"] or "", o["id"]))
    comp = {}
    for o in big:                                         # oldest first: running net builds up
        c = comp.get(o["symbol"])
        if c is None:
            c = comp[o["symbol"]] = {"symbol": o["symbol"], "name": base["names"].get(o["symbol"]) or o["symbol"],
                                     "buy_kitta": 0, "buy_orders": 0, "sell_kitta": 0, "sell_orders": 0,
                                     "buy_amount": 0.0, "sell_amount": 0.0, "orders": []}
        c[o["side"] + "_kitta"] += o["kitta"]
        c[o["side"] + "_orders"] += 1
        c[o["side"] + "_amount"] += o["amount"]
        c["orders"].append(dict(o, running_net=c["buy_kitta"] - c["sell_kitta"],
                                broker_name=brokers.get(str(o["broker"])) if o["broker"] is not None else None))
        c["last"] = o["time"]
    rows = []
    for sym, c in comp.items():
        net = c["buy_kitta"] - c["sell_kitta"]
        # Official close / previous close once the day's prices are synced; during
        # the session the last trade against the previous day's close.
        px, prev = base["official"].get(sym) or (base["last_px"].get(sym), base["prev_close"].get(sym))
        dq = base["day_qty"].get(sym) or 0
        c.update(net_kitta=net, net_amount=round(c["buy_amount"] - c["sell_amount"], 2),
                 of_day=round(100.0 * (c["buy_kitta"] + c["sell_kitta"]) / dq, 1) if dq else None,
                 price=px, change=round(100.0 * (px / prev - 1), 2) if px and prev else None,
                 signal="buy" if net > 0 else "sell" if net < 0 else None,
                 held=sym in held, share=sym not in non_eq)
        c["orders"].reverse()                             # newest first in the detail list
        rows.append(c)
    rows.sort(key=lambda r: (not r["held"], -abs(r["net_amount"])))

    recent = big[::-1][:MAX_RECENT]                       # newest first
    recent = [dict(o, name=base["names"].get(o["symbol"]) or o["symbol"], held=o["symbol"] in held,
                   broker_name=brokers.get(str(o["broker"])) if o["broker"] is not None else None)
              for o in recent]
    from django.utils import timezone as djtz

    is_today = day == djtz.localdate()
    return {
        "ok": True, "date": base["date"], "source": base["source"], "has_brokers": base["has_brokers"],
        "contracts": base["contracts"], "last_time": base["last_time"], "last_contract": base["last_contract"],
        "live": is_today and lf.market_open(), "min_kitta": min_kitta, "shares_only": shares_only,
        "orders_count": len(big), "companies": rows, "recent": recent,
    }
