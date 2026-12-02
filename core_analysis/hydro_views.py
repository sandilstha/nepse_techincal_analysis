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


_RESEARCH_CSV = [
    ("symbol", "Symbol"), ("company", "Company"), ("review_priority", "Review priority"), ("risk_tags", "Risk / event tags"),
    ("capacity_mw", "Direct capacity MW"), ("project_stage", "Project stage"), ("contracted_gwh", "Contracted energy GWh/yr"),
    ("energy_basis", "Energy basis"), ("issuer_rating", "Issuer rating"), ("rating_band", "Rating band"),
    ("rating_agency", "Rating agency"), ("rating_date", "Rating date"), ("direct_projects", "Direct projects & status"),
    ("investments", "Investments / subsidiaries / associates"), ("construction_progress", "Construction / COD progress"),
    ("watchouts", "Credit & operational watchouts"), ("promoters", "Promoters / major shareholders"), ("synced_at", "Synced"),
]


@require_GET
def hydro_api(request):
    if request.GET.get("format") == "research_csv":
        resp = HttpResponse(content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = 'attachment; filename="hydro_analyst_research.csv"'
        resp.write("\ufeff")                      # Excel: read as UTF-8
        w = csv.writer(resp)
        w.writerow([h for _, h in _RESEARCH_CSV])
        for r in _research_rows():
            w.writerow(["" if r.get(k) is None else r.get(k) for k, _ in _RESEARCH_CSV])
        return resp
    data = doed_hydro.build_hydro_desk(force=request.GET.get("refresh") == "1")
    if request.GET.get("format") == "csv":
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="hydro_desk_{data.get("latest", "").replace("/", "-")}.csv"'
        w = csv.writer(resp)
        w.writerow([h for _, h in _CSV_COLS])
        for c in data.get("companies", []):
            w.writerow(["" if c.get(k) is None else c.get(k) for k, _ in _CSV_COLS])
        return resp
    if data.get("ok"):
        data = dict(data, research=_research_rows())
    return JsonResponse(data, status=200 if data.get("ok") else 503)


def _research_rows():
    """Analyst sheet rows (hydro_company_research, synced weekly) for the 'Analyst research' view."""
    from core_analysis.models import HydroCompanyResearch
    fields = ["symbol", "company", "review_priority", "risk_tags", "capacity_mw", "project_stage",
              "contracted_gwh", "energy_basis", "issuer_rating", "rating_band", "rating_agency",
              "rating_date", "direct_projects", "investments", "construction_progress", "watchouts",
              "promoters", "synced_at"]
    rows = list(HydroCompanyResearch.objects.values(*fields))
    for r in rows:
        r["rating_date"] = r["rating_date"].isoformat() if r["rating_date"] else None
        r["synced_at"] = r["synced_at"].date().isoformat() if r["synced_at"] else None
    return rows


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
