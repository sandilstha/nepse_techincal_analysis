"""Debenture auction bid calculator.

Recreates the "NEA Retirement fund Debenture Auction.xlsx" workbook inside the system:
the lots on offer (symbol, units, coupon, maturity), the fund budgets and our planned bid
per debenture are stored once (``import_workbook``); price, years left, YTM and the bid
price for a target YTM are recomputed from the latest NEPSE close on every request.

Cash flows follow the workbook's own schedule (sheet "Sheet1"): Nepali banks pay debenture
interest at the end of Poush and Ashadh, about 14 January and 16 July, so each future
coupon date gets ``par × coupon / frequency``; at maturity the holder gets par plus the
interest for the extra days since the last coupon date ("Extra Coupon Interest").

YTM is the annual-effective internal rate of return of those cash flows against the price
paid (NEPSE debentures trade flat - the price already includes accrued interest), with
actual/365 time. The workbook's own "YTM" was a simple yield, (total received − price) ÷
price ÷ years, which overstates short bonds; both are returned (``ytm`` and ``simple_ytm``).
The bid price for a target YTM is the present value of the cash flows at that rate.

Nepal coupon rule (book closure): debentures trade flat, so whoever is on the register on the
book-closure date gets the WHOLE half-year coupon, however briefly they held it. A buyer
on the last eligible day therefore collects six months' interest; a buyer one day later
collects none (the price usually drops by about the coupon after book closure). So a coupon
counts in the cash flows only if today is on or before its last eligible buy day:
book closure is assumed ``BOOK_CLOSE_DAYS`` before the payment date, and with T+2
settlement the trade must be ``SETTLE_DAYS`` trading days (Mon-Fri) before book closure.
Issuers publish the exact book-closure date - check it before relying on a coupon.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from django.db import transaction

# Coupon dates (month, day) per frequency - end of Poush / Ashadh for semi-annual.
COUPON_DATES = {
    1: [(7, 16)],
    2: [(1, 14), (7, 16)],
    4: [(1, 14), (4, 13), (7, 16), (10, 17)],
    12: [(m, 15) for m in range(1, 13)],
}
STALE_DAYS = 10          # last trade older than this -> price flagged "stale"
BOOK_CLOSE_DAYS = 7      # assumed book closure this many days before the coupon payment date
SETTLE_DAYS = 2          # T+2: trade must settle before book closure
COUPON_SOON_DAYS = 15    # highlight a coupon whose last buy day is this close


def last_buy_day(coupon_date: date) -> date:
    """Last trading day (Mon-Fri) on which a buyer still gets this coupon (estimate)."""
    d = coupon_date - timedelta(days=BOOK_CLOSE_DAYS)       # book closure
    left = SETTLE_DAYS + 1                                   # settle on a trading day before it
    while left:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            left -= 1
    return d


def coupon_schedule(coupon_pct, maturity: date, today: date, frequency: int = 2, par: float = 1000.0):
    """All regular coupon dates before maturity that are after ``today`` (no eligibility test)."""
    if coupon_pct is None or maturity is None or maturity <= today:
        return []
    marks = COUPON_DATES.get(frequency) or COUPON_DATES[2]
    return sorted(date(y, m, d) for y in range(today.year, maturity.year + 1) for m, d in marks
                  if today < date(y, m, d) < maturity)


def next_coupon(coupon_pct, maturity: date, today: date, frequency: int = 2, par: float = 1000.0):
    """The next coupon: pay date, amount, last buy day and whether a buyer today still gets it."""
    dates = coupon_schedule(coupon_pct, maturity, today, frequency, par)
    if not dates:
        return None
    f = frequency if frequency in COUPON_DATES else 2
    cd = dates[0]
    by = last_buy_day(cd)
    return {"date": cd.isoformat(), "amount": round(par * coupon_pct / 100.0 / f, 2), "buy_by": by.isoformat(),
            "eligible": today <= by, "days_to_buy_by": (by - today).days}


# ── cash flows / yield ──────────────────────────────────────────────────────
def cash_flows(coupon_pct, maturity: date, today: date, frequency: int = 2, par: float = 1000.0,
               book_close: bool = True):
    """[(date, amount)] a buyer today will receive. Empty if matured or terms missing.

    With ``book_close`` a coupon whose last buy day has passed is left out (it goes to the seller).
    """
    if coupon_pct is None or maturity is None or maturity <= today:
        return []
    marks = COUPON_DATES.get(frequency) or COUPON_DATES[2]
    coupon = par * coupon_pct / 100.0 / (frequency if frequency in COUPON_DATES else 2)
    flows, last_coupon = [], None
    for y in range(today.year - 1, maturity.year + 1):
        for m, d in marks:
            cd = date(y, m, d)
            if cd >= maturity:
                continue
            last_coupon = cd if (last_coupon is None or cd > last_coupon) else last_coupon
            if cd > today and (not book_close or today <= last_buy_day(cd)):
                flows.append((cd, coupon))
    extra_days = (maturity - last_coupon).days if last_coupon else 0
    flows.append((maturity, par + par * coupon_pct / 100.0 * extra_days / 365.0))
    return flows


def present_value(flows, today: date, rate: float) -> float:
    """PV at annual-effective ``rate`` (0.07 = 7%), actual/365."""
    return sum(a / (1.0 + rate) ** ((d - today).days / 365.0) for d, a in flows)


def irr(flows, today: date, price: float):
    """Annual-effective yield that makes PV(flows) == price. None if it can't be solved."""
    if not flows or not price or price <= 0:
        return None
    lo, hi = -0.99, 10.0
    f_lo, f_hi = present_value(flows, today, lo) - price, present_value(flows, today, hi) - price
    if f_lo * f_hi > 0:
        return None
    for _ in range(200):                      # bisection: PV falls as rate rises
        mid = (lo + hi) / 2
        f_mid = present_value(flows, today, mid) - price
        if abs(f_mid) < 1e-7:
            break
        if f_mid > 0:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def simple_yield(flows, today: date, price: float):
    """The workbook's yield: (total received − price) ÷ price ÷ years to maturity."""
    if not flows or not price:
        return None
    years = (flows[-1][0] - today).days / 365.0
    if years <= 0:
        return None
    return (sum(a for _, a in flows) - price) / price / years


# ── import from the workbook ────────────────────────────────────────────────
def _num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _day(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return None


def parse_workbook(path: str) -> dict:
    """Lots, fund budgets, planned bids and buy target from the auction workbook (cached values)."""
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    main = wb[wb.sheetnames[0]] if "NEA Debenture list" not in wb.sheetnames else wb["NEA Debenture list"]
    rows = list(main.iter_rows(values_only=True))
    head_i = next(i for i, r in enumerate(rows) if r and any(str(c).strip().lower() == "script" for c in r if c))
    head = [str(c).strip().lower() if c is not None else "" for c in rows[head_i]]

    def col(*names):
        for n in names:
            if n in head:
                return head.index(n)
        return None

    c_sym, c_units, c_cpn = col("script", "symbol"), col("units"), col("coupon")
    c_mat, c_freq, c_par = col("maturity"), col("frequency"), col("par value")
    if c_sym is None or c_cpn is None or c_mat is None:
        raise ValueError(f"lot sheet needs Script, Coupon and maturity columns, found {head}")
    lots, seen = [], set()
    for r in rows[head_i + 1:]:
        sym = str(r[c_sym]).strip().upper() if r[c_sym] else ""
        if not sym or sym in seen:
            continue
        seen.add(sym)
        cpn = _num(r[c_cpn])
        lots.append({
            "symbol": sym,
            "units": int(_num(r[c_units])) if c_units is not None and _num(r[c_units]) else None,
            "coupon_pct": round(cpn * 100, 4) if cpn is not None and cpn < 1 else cpn,
            "maturity_date": _day(r[c_mat]),
            "frequency": int(_num(r[c_freq]) or 2) if c_freq is not None else 2,
            "par_value": (_num(r[c_par]) or 1000.0) if c_par is not None else 1000.0,
        })

    funds, bids, buy_target = [], {}, ""
    if "working" in wb.sheetnames:
        wrows = [list(r[:3]) for r in wb["working"].iter_rows(values_only=True)]
        labels = [str(r[0]).strip() if r[0] is not None else "" for r in wrows]
        if "Total" in labels:                  # fund rows sit directly above "Total"
            i = labels.index("Total") - 1
            while i >= 0 and labels[i] and _num(wrows[i][1]) is not None and not labels[i].lower().startswith(("bid", "ytm")):
                funds.insert(0, {"fund": labels[i], "budget": _num(wrows[i][1])})
                i -= 1
        for i, lab in enumerate(labels):
            if lab.lower() == "script" and str(wrows[i][1] or "").strip().lower() == "rate":
                for r in wrows[i + 1:]:
                    s = str(r[0]).strip() if r[0] is not None else ""
                    if not s:
                        break
                    if s.lower().startswith("buy target"):
                        buy_target = str(r[1] or "").strip()
                        break
                    if _num(r[1]) is not None:
                        bids[s.upper()] = round(_num(r[1]), 2)
            elif lab.lower().startswith("buy target"):
                buy_target = str(wrows[i][1] or "").strip()
    wb.close()
    return {"lots": lots, "funds": funds, "bids": bids, "buy_target": buy_target}


def import_workbook(path: str, name: str, replace_bids: bool = True):
    """Create or refresh the auction ``name`` from the workbook. Returns the DebentureAuction."""
    import os

    from core_analysis.models import DebentureAuction, DebentureAuctionFund, DebentureAuctionLot

    data = parse_workbook(path)
    if not data["lots"]:
        raise ValueError("no debentures found in the workbook")
    with transaction.atomic():
        auc, _ = DebentureAuction.objects.update_or_create(
            name=name, defaults={"buy_target": data["buy_target"], "source_file": os.path.basename(path)})
        keep = set()
        for pos, lot in enumerate(data["lots"], 1):
            defaults = dict(lot, position=pos)
            defaults.pop("symbol")
            if replace_bids:
                defaults["bid_rate"] = data["bids"].get(lot["symbol"])
            DebentureAuctionLot.objects.update_or_create(auction=auc, symbol=lot["symbol"], defaults=defaults)
            keep.add(lot["symbol"])
        auc.lots.exclude(symbol__in=keep).delete()
        if data["funds"]:
            auc.funds.all().delete()
            DebentureAuctionFund.objects.bulk_create(
                [DebentureAuctionFund(auction=auc, fund=f["fund"], budget=f["budget"], position=i)
                 for i, f in enumerate(data["funds"], 1)])
    return auc, data


# ── live view ───────────────────────────────────────────────────────────────
def _latest_prices(symbols):
    from django.db.models import Max

    from core_analysis.models import NepseDailyStockPrice

    last = dict(NepseDailyStockPrice.objects.filter(symbol__in=symbols)
                .values_list("symbol").annotate(m=Max("business_date")))
    out = {}
    if last:
        q = NepseDailyStockPrice.objects.filter(symbol__in=list(last), business_date__in=set(last.values()))
        for sym, d, close in q.values_list("symbol", "business_date", "close_price"):
            if last.get(sym) == d and close:
                out[sym] = (d, float(close))
    return out


def _pct(x):
    return None if x is None else round(x * 100, 3)


class _Lot:
    """A listed debenture from the bond register, shaped like DebentureAuctionLot."""
    def __init__(self, b):
        self.symbol = b.symbol
        self.coupon_pct = float(b.coupon_pct) if b.coupon_pct is not None else None
        self.maturity_date = b.maturity_date
        self.frequency = 2
        self.par_value = 1000.0
        self.units = int(float(b.issue_size) / 1000) if b.issue_size else None
        self.bid_rate = None


FAIR_BAND_PCT = 0.25     # YTM within ±0.25 percentage points of the rate counts as "Fair"
DEFAULT_RATE_PCT = 6.0   # used only when the bond register has no benchmark


def benchmark_rate():
    """Current interest rate to compare against: the bond register's benchmark (govt bond) yield."""
    from core_analysis.models import BondValuation

    b = (BondValuation.objects.exclude(benchmark_pct=None).order_by("-valuation_date")
         .values("benchmark_pct", "valuation_date").first())
    if b:
        return {"pct": round(float(b["benchmark_pct"]), 3),
                "as_of": b["valuation_date"].isoformat() if b["valuation_date"] else None,
                "label": "Benchmark (government bond) yield from the bond register"}
    return {"pct": DEFAULT_RATE_PCT, "as_of": None, "label": "Default rate"}


def valuation(ytm_pct, rate_pct):
    """Undervalued = yields more than the rate (price below fair); Overvalued = yields less."""
    if ytm_pct is None or rate_pct is None:
        return None
    if ytm_pct >= rate_pct + FAIR_BAND_PCT:
        return "Undervalued"
    if ytm_pct <= rate_pct - FAIR_BAND_PCT:
        return "Overvalued"
    return "Fair"


def build(auction_id=None, today: date | None = None, rate=None, source: str = "all") -> dict:
    """Live YTM sheet against the current interest rate.

    ``source`` "all" (every listed debenture, default) or "auction" (a stored auction, ``auction_id``
    or the latest). ``rate`` is the interest rate in % to value against; default = benchmark_rate().
    Fair price = present value of the remaining cash flows at that rate.
    """
    from core_analysis.models import BondValuation, DebentureAuction

    today = today or date.today()
    auctions = list(DebentureAuction.objects.values("id", "name"))
    bench = benchmark_rate()
    rate_pct = bench["pct"] if rate is None else float(rate)
    if source == "all":
        auc = None
        lots = [_Lot(b) for b in BondValuation.objects.exclude(maturity_date=None).order_by("maturity_date", "symbol")]
        if not lots:
            return {"ok": False, "error": "Bond register is empty (load_bond_valuations).", "auctions": auctions}
    else:
        auc = (DebentureAuction.objects.filter(pk=auction_id).first() if auction_id
               else DebentureAuction.objects.first())
        if not auc:
            return {"ok": False, "error": "No auction loaded yet. Run: python manage.py import_debenture_auction <file.xlsx>",
                    "auctions": auctions}
        lots = list(auc.lots.all())
    prices = _latest_prices([l.symbol for l in lots])
    rows = []
    for l in lots:
        flows = cash_flows(l.coupon_pct, l.maturity_date, today, l.frequency, l.par_value)
        pdate, price = prices.get(l.symbol, (None, None))
        matured = l.maturity_date is not None and l.maturity_date <= today
        days_left = (l.maturity_date - today).days if l.maturity_date else None
        ytm = _pct(irr(flows, today, price) if price else None)
        fair = round(present_value(flows, today, rate_pct / 100.0), 2) if flows else None
        stale = (today - pdate).days if pdate else None
        status = ("matured" if matured else "no price" if price is None
                  else "matures soon" if days_left is not None and days_left <= 30
                  else "negative yield" if ytm is not None and ytm < 0
                  else "stale price" if stale is not None and stale > STALE_DAYS else "ok")
        rows.append({
            "symbol": l.symbol, "units": l.units, "coupon": l.coupon_pct, "frequency": l.frequency,
            "maturity": l.maturity_date.isoformat() if l.maturity_date else None,
            "days_left": days_left, "years_left": round(days_left / 365.0, 2) if days_left is not None else None,
            "price": price, "price_date": pdate.isoformat() if pdate else None, "price_age": stale,
            "value": round(price * l.units, 2) if price and l.units else None,
            "total_cash": round(sum(a for _, a in flows), 2) if flows else None,
            "ytm": ytm, "simple_ytm": _pct(simple_yield(flows, today, price) if price else None),
            "fair": fair,
            "gap_pct": round((price - fair) / fair * 100, 2) if price and fair else None,
            "spread_bp": round((ytm - rate_pct) * 100) if ytm is not None else None,
            "valuation": None if matured or status == "matures soon" else valuation(ytm, rate_pct),
            "bid_rate": l.bid_rate, "bid_ytm": _pct(irr(flows, today, l.bid_rate) if l.bid_rate else None),
            "bid_value": round(l.bid_rate * l.units, 2) if l.bid_rate and l.units else None,
            "status": status,
            "next_coupon": next_coupon(l.coupon_pct, l.maturity_date, today, l.frequency, l.par_value),
            # [days from today, amount] so the page can re-price any bid or rate without a round trip
            "flows": [[(d - today).days, round(a, 4)] for d, a in flows],
        })
    funds = [{"fund": f.fund, "budget": f.budget} for f in auc.funds.all()] if auc else []
    live = [r for r in rows if r["status"] != "matured"]
    return {
        "ok": True, "today": today.isoformat(), "auctions": auctions, "source": "all" if auc is None else "auction",
        "rate": rate_pct, "benchmark": bench, "fair_band": FAIR_BAND_PCT,
        "rules": {"book_close_days": BOOK_CLOSE_DAYS, "settle_days": SETTLE_DAYS, "coupon_soon_days": COUPON_SOON_DAYS},
        "auction": ({"id": "all", "name": "All listed debentures", "buy_target": "", "source_file": "bond register",
                     "auction_date": None} if auc is None else
                    {"id": auc.id, "name": auc.name, "buy_target": auc.buy_target, "source_file": auc.source_file,
                     "auction_date": auc.auction_date.isoformat() if auc.auction_date else None}),
        "rows": rows, "funds": funds,
        "kpis": {
            "lots": len(rows), "live": len(live), "matured": len(rows) - len(live),
            "offer_value": round(sum(r["value"] or 0 for r in live), 2),
            "budget": round(sum(f["budget"] for f in funds), 2),
            "bids": sum(1 for r in rows if r["bid_rate"]),
            "coupon_soon": sum(1 for r in live if r["next_coupon"] and r["next_coupon"]["eligible"]
                               and r["next_coupon"]["days_to_buy_by"] <= COUPON_SOON_DAYS),
            "undervalued": sum(1 for r in live if r["valuation"] == "Undervalued"),
            "overvalued": sum(1 for r in live if r["valuation"] == "Overvalued"),
            "latest_price": max((r["price_date"] for r in rows if r["price_date"]), default=None),
        },
    }
