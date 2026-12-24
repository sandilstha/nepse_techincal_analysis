"""Our API over the live trades captured during market hours (sync_live_floorsheet).

    /floorsheet/api/live/                    today: totals, per-symbol table, latest 200 trades
    /floorsheet/api/live/?symbol=NABIL       one stock
    /floorsheet/api/live/?date=2026-12-03    another day
    /floorsheet/api/live/?format=csv         every captured trade of the day
"""
import csv
import re
from datetime import date

from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_GET

from core_analysis.services import live_floorsheet as lf

_SYMBOL = re.compile(r"^[A-Z0-9/]{1,30}$")


@require_GET
def live_floorsheet_api(request):
    sym = (request.GET.get("symbol") or "").strip().upper()
    if sym and not _SYMBOL.match(sym):
        return JsonResponse({"ok": False, "error": "bad symbol"}, status=400)
    try:
        day = date.fromisoformat(request.GET["date"]) if request.GET.get("date") else None
    except ValueError:
        return JsonResponse({"ok": False, "error": "bad date"}, status=400)
    if request.GET.get("format") == "csv":
        from django.utils import timezone

        from core_analysis.models import LiveFloorsheetTrade
        d = day or timezone.localdate()
        qs = LiveFloorsheetTrade.objects.filter(business_date=d).order_by("trade_time", "contract_id")
        if sym:
            qs = qs.filter(symbol=sym)
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="live_floorsheet_{d}{"_" + sym if sym else ""}.csv"'
        w = csv.writer(resp)
        w.writerow(["Contract", "Time (NPT)", "Symbol", "Rate", "Quantity", "Amount", "Buyer", "Seller"])
        for t in qs.iterator():
            w.writerow([t.contract_id, t.trade_time.astimezone(lf.NPT).strftime("%H:%M:%S") if t.trade_time else "",
                        t.symbol, t.rate, t.quantity, t.amount, t.buyer or "", t.seller or ""])
        return resp
    limit = min(int(request.GET.get("limit") or 200), 2000) if (request.GET.get("limit") or "200").isdigit() else 200
    return JsonResponse(lf.summary(day=day, symbol=sym, limit=limit))


@require_GET
def bulk_kitta_api(request):
    """Big orders of a day (Bulk kitta): /floorsheet/api/bulk-kitta/?date=&min=5000&shares=1"""
    from core_analysis.services import bulk_orders as bo

    try:
        day = date.fromisoformat(request.GET["date"]) if request.GET.get("date") else None
    except ValueError:
        return JsonResponse({"ok": False, "error": "bad date"}, status=400)
    raw_min = request.GET.get("min") or str(bo.DEFAULT_MIN_KITTA)
    min_kitta = max(100, min(int(raw_min), 10_000_000)) if raw_min.isdigit() else bo.DEFAULT_MIN_KITTA
    held = ()
    if request.user.is_authenticated:
        from core_analysis.models import Holding

        held = set(Holding.objects.filter(portfolio__user=request.user, portfolio__is_archived=False,
                                          quantity__gt=0).values_list("symbol", flat=True))
    return JsonResponse(bo.bulk_kitta(day=day, min_kitta=min_kitta, held=held,
                                      shares_only=request.GET.get("shares") == "1"))


@require_GET
def market_radar_api(request):
    """Unusual-trading alerts of a day (Market Radar): /floorsheet/api/radar/?date="""
    from core_analysis.services import market_radar as mr

    try:
        day = date.fromisoformat(request.GET["date"]) if request.GET.get("date") else None
    except ValueError:
        return JsonResponse({"ok": False, "error": "bad date"}, status=400)
    held = ()
    if request.user.is_authenticated:
        from core_analysis.models import Holding

        held = set(Holding.objects.filter(portfolio__user=request.user, portfolio__is_archived=False,
                                          quantity__gt=0).values_list("symbol", flat=True))
    return JsonResponse(mr.radar(day=day, held=held))
