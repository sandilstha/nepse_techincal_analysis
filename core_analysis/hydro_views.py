"""Hydropower desk: DoED plant register + monthly energy sales per listed company."""
import csv
import re

from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from core_analysis.services import doed_hydro, nea_energy, power_grid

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
    ("my_notes", "My notes"), ("edited_list", "Edited by us"),
]


@require_GET
def hydro_api(request):
    if request.GET.get("format") == "disruptions_csv":
        resp = HttpResponse(content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = 'attachment; filename="hydro_disruptions.csv"'
        resp.write("\ufeff")
        w = csv.writer(resp)
        cols = [("ym", "Month (BS)"), ("ad", "~AD"), ("symbol", "Symbol"), ("company", "Company"), ("plant", "Plant"),
                ("mw", "MW"), ("kind", "Type"), ("gwh", "GWh"), ("prev_gwh", "GWh last year"), ("yoy_pct", "YoY %"),
                ("revenue_m", "Revenue Rs M"), ("prev_revenue_m", "Revenue last year Rs M"),
                ("revenue_loss_m", "Revenue lost Rs M"), ("cause", "Cause")]
        w.writerow([h for _, h in cols])
        for r in doed_hydro.disruption_rows():
            w.writerow(["" if r.get(k) is None else r.get(k) for k, _ in cols])
        return resp
    if request.GET.get("format") == "research_csv":
        resp = HttpResponse(content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = 'attachment; filename="hydro_analyst_research.csv"'
        resp.write("\ufeff")                      # Excel: read as UTF-8
        w = csv.writer(resp)
        w.writerow([h for _, h in _RESEARCH_CSV])
        for r in _research_rows():
            r["edited_list"] = ", ".join(r["edited"])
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
        data = dict(data, research=_research_rows(), nea_energy=nea_energy.latest(2),
                    disruptions=doed_hydro.disruption_rows())
    return JsonResponse(data, status=200 if data.get("ok") else 503)


# Fields of an analyst-research row that can be edited on the desk -> kind.
EDITABLE = {
    "company": "text", "risk_tags": "text", "capacity_mw": "num", "project_stage": "text",
    "contracted_gwh": "num", "energy_basis": "text", "issuer_rating": "text", "rating_band": "text",
    "rating_agency": "text", "rating_date": "date", "direct_projects": "long", "investments": "long",
    "construction_progress": "long", "watchouts": "long", "promoters": "long",
}
_MAXLEN = {"text": 255, "long": 5000}


def _research_rows():
    """Analyst sheet rows (hydro_company_research, synced daily) with our edits laid on top.

    Each row carries ``edited`` (fields we changed), ``sheet`` (the sheet's value for those
    fields, shown as a tooltip) and ``my_notes``.
    """
    from core_analysis.models import HydroCompanyResearch, HydroResearchEdit
    fields = ["symbol", "company", "review_priority", "risk_tags", "capacity_mw", "project_stage",
              "contracted_gwh", "energy_basis", "issuer_rating", "rating_band", "rating_agency",
              "rating_date", "direct_projects", "investments", "construction_progress", "watchouts",
              "promoters", "synced_at"]
    rows = list(HydroCompanyResearch.objects.values(*fields))
    edits = {e.symbol: e for e in HydroResearchEdit.objects.all()}
    for r in rows:
        r["rating_date"] = r["rating_date"].isoformat() if r["rating_date"] else None
        r["synced_at"] = r["synced_at"].date().isoformat() if r["synced_at"] else None
        e = edits.get(r["symbol"])
        r["edited"], r["sheet"], r["my_notes"], r["edited_at"] = [], {}, "", None
        if e:
            for k, v in (e.overrides or {}).items():
                if k in EDITABLE:
                    r["sheet"][k] = r.get(k)
                    r[k] = v
                    r["edited"].append(k)
            r["my_notes"] = e.my_notes
            r["edited_at"] = e.updated_at.date().isoformat() if e.updated_at else None
    return rows


def _clean(kind, value):
    """Validate one edited value. Returns (ok, value)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return True, None if kind in ("num", "date") else ""
    if kind == "num":
        try:
            v = float(str(value).replace(",", ""))
        except ValueError:
            return False, None
        return (v >= 0), v
    if kind == "date":
        from datetime import date as _d
        try:
            return True, _d.fromisoformat(str(value).strip()).isoformat()
        except ValueError:
            return False, None
    return True, str(value).strip()[:_MAXLEN[kind]]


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


@require_GET
def hydro_grid_api(request):
    """Transmission lines + substations (OpenStreetMap) for the hydro map's grid layers."""
    grid = power_grid.load()
    if not grid:
        return JsonResponse({"ok": False, "error": "No grid data yet. Run: python manage.py sync_power_grid"}, status=404)
    resp = JsonResponse(dict(grid, ok=True))
    resp["Cache-Control"] = "public, max-age=3600"
    return resp


@require_POST
def hydro_research_edit_api(request, symbol):
    """Save our edits to one analyst-research row (kept through the daily sheet sync).

    JSON body: {"set": {field: value, ...}, "reset": [field, ...], "my_notes": "..."}.
    ``set`` overrides a field, ``reset`` drops the override (sheet value shows again).
    Signed-in users only.
    """
    import json as _json

    from core_analysis.models import HydroCompanyResearch, HydroResearchEdit

    if not request.user.is_authenticated:
        return JsonResponse({"ok": False, "error": "Sign in to edit."}, status=403)
    symbol = (symbol or "").upper()
    if not _SYMBOL_RE.match(symbol) or not HydroCompanyResearch.objects.filter(symbol=symbol).exists():
        return JsonResponse({"ok": False, "error": "Unknown company."}, status=404)
    try:
        body = _json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"ok": False, "error": "Malformed request."}, status=400)
    edit, _ = HydroResearchEdit.objects.get_or_create(symbol=symbol)
    ov = dict(edit.overrides or {})
    for k, v in (body.get("set") or {}).items():
        if k not in EDITABLE:
            return JsonResponse({"ok": False, "error": f"{k} cannot be edited."}, status=400)
        ok, val = _clean(EDITABLE[k], v)
        if not ok:
            return JsonResponse({"ok": False, "error": f"Bad value for {k}."}, status=400)
        ov[k] = val
    for k in body.get("reset") or []:
        ov.pop(k, None)
    edit.overrides = ov
    if "my_notes" in body:
        edit.my_notes = str(body.get("my_notes") or "").strip()[:5000]
    edit.updated_by = request.user
    if not ov and not edit.my_notes:
        edit.delete()                                   # nothing left: back to the plain sheet row
    else:
        edit.save()
    row = next((r for r in _research_rows() if r["symbol"] == symbol), None)
    return JsonResponse({"ok": True, "row": row})


@require_POST
def hydro_disruption_cause_api(request, pk):
    """Set the cause of one recorded disruption (flood, landslide, maintenance ...). Signed-in users only."""
    import json as _json

    from core_analysis.models import HydroDisruption

    if not request.user.is_authenticated:
        return JsonResponse({"ok": False, "error": "Sign in to edit."}, status=403)
    d = HydroDisruption.objects.filter(pk=pk).first()
    if not d:
        return JsonResponse({"ok": False, "error": "Unknown record."}, status=404)
    try:
        body = _json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"ok": False, "error": "Malformed request."}, status=400)
    d.cause = str(body.get("cause") or "").strip()[:255]
    d.save(update_fields=["cause", "updated_at"])
    return JsonResponse({"ok": True, "id": d.id, "cause": d.cause})
