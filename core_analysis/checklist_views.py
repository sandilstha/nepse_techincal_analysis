"""Daily checklist (Fundamentals → Checklist tab): JSON for the tab, CSV for download."""
import csv

from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET

from core_analysis.services import daily_checklist


@require_GET
def daily_checklist_api(request):
    data = daily_checklist.build_checklist(force=request.GET.get("refresh") == "1")
    if request.GET.get("format") != "csv":
        # The default WhatsApp recipient is a private mobile number: staff only, and never
        # stored in the shared cached payload (the public site serves this API to anyone).
        if data.get("ok") and request.user.is_authenticated and request.user.is_staff:
            from django.conf import settings
            data = dict(data, whatsapp=getattr(settings, "CHECKLIST_WHATSAPP", ""))
        return JsonResponse(data)
    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="daily_checklist_{data.get("as_of", "")}.csv"'
    w = csv.writer(resp)
    checks = data.get("checks", [])
    w.writerow(["Top pick", "Strength", "Verdict", "Score", "Symbol", "Company", "Sector", "Close", "Change %", "20-session avg",
                "5-session return %", "Avg turnover Rs crore", "Smart money %", "HHI", "Concentration",
                "P/E", "Sector median P/E", "Promoter lock-in till"] + [c["label"] for c in checks])
    for r in data.get("rows", []):
        w.writerow([r.get("best_rank") or "", r.get("strength"), r["verdict"], r["score"], r["symbol"], r["name"], r["sector"], r["close"], r["chg"],
                    r["sma20"], r["ret5"], r["turnover_cr"], r["smart"], r["hhi"], r["risk"],
                    "loss" if r["pe"] == -1 else r["pe"], r["sector_pe"], r["lockin_till"]]
                   + ["pass" if r["checks"][c["key"]] else "fail" for c in checks])
    return resp


@require_GET
def checklist_sop_view(request):
    """Short SOP for the Daily Checklist tab (static page, printable)."""
    from core_analysis.insights_views import _asset_version
    return render(request, "core_analysis/checklist_sop.html", {"asset_version": _asset_version()})


@require_GET
def checklist_track_api(request):
    """Track record of past picks: forward 5/10/20-session returns vs NEPSE."""
    return JsonResponse(daily_checklist.track_record(force=request.GET.get("refresh") == "1"))
