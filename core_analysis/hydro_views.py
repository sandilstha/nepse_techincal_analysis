"""Hydropower desk: DoED plant register + monthly energy sales per listed company."""
import csv
import re

from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_GET

from core_analysis.services import doed_hydro

_SYMBOL_RE = re.compile(r"^[A-Z0-9]{1,20}$")

_CSV_COLS = [
    ("symbol", "Symbol"), ("name", "Company"), ("plants", "Plants"), ("plant_names", "Plant names"),
    ("mw", "Capacity MW"), ("gen12_gwh", "Generation 12m GWh"), ("rev12_m", "Revenue 12m Rs M"),
    ("plf", "Load factor %"), ("yoy", "Generation YoY %"), ("tariff", "Avg tariff Rs/kWh"),
    ("royalty_rate", "Royalty rate %"), ("step_up_in", "Years to royalty step-up"),
    ("license_left", "License years left"), ("royalty_paid", "Royalty paid % (last completed FY)"),
    ("royalty_due_m", "Royalty unpaid Rs M"), ("latest", "Latest month (BS)"), ("price", "Price"),
    ("chg30", "1-month %"), ("grade", "Grade"), ("signal", "Signal"), ("flag", "Flag"),
]


@require_GET
def hydro_desk_view(request):
    """The desk is a tab of the Fundamentals page; keep /hydro/ links working.

    The browser carries a #fragment across the redirect, so /hydro/#map and
    /hydro/#UPPER still open the map or that company's detail.
    """
    return redirect(reverse("fundamental_analysis") + "?tab=hydro")


@require_GET
def hydro_api(request):
    data = doed_hydro.build_hydro_desk(force=request.GET.get("refresh") == "1")
    if request.GET.get("format") == "csv":
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="hydro_desk_{data.get("latest", "").replace("/", "-")}.csv"'
        w = csv.writer(resp)
        w.writerow([h for _, h in _CSV_COLS])
        for c in data.get("companies", []):
            w.writerow(["" if c.get(k) is None else c.get(k) for k, _ in _CSV_COLS])
        return resp
    return JsonResponse(data, status=200 if data.get("ok") else 503)


@require_GET
def hydro_series_api(request):
    plant = request.GET.get("plant")
    symbol = (request.GET.get("symbol") or "").strip().upper()
    if plant:
        if not plant.isdigit():
            return JsonResponse({"ok": False, "error": "bad plant id"}, status=400)
        return JsonResponse(doed_hydro.monthly_series(plant_id=int(plant)))
    if not _SYMBOL_RE.match(symbol):
        return JsonResponse({"ok": False, "error": "symbol or plant required"}, status=400)
    return JsonResponse(doed_hydro.monthly_series(symbol=symbol))
