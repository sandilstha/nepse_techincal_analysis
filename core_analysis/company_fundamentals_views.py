"""Fundamentals -> Company fundamentals, Sector comparison and Intrinsic value
(services/company_fundamentals.py and services/intrinsic_value.py)."""
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from core_analysis.services import company_fundamentals as cf, intrinsic_value as iv


@require_GET
def company_fundamentals_api(request):
    symbol = (request.GET.get("symbol") or "").strip().upper()[:20]
    if not symbol:
        return JsonResponse({"ok": True, "companies": cf.companies()})
    out = cf.company(symbol)
    return JsonResponse(out, status=200 if out["ok"] else 404)


@require_GET
def sector_comparison_api(request):
    out = cf.sector_table((request.GET.get("sector") or "").strip()[:60])
    return JsonResponse(out, status=200 if out["ok"] else 404)


@require_GET
def intrinsic_value_api(request):
    """Every company's value, or with ``symbol`` one company's working. ``r`` and ``g`` are the visitor's own, % a year."""
    symbol = (request.GET.get("symbol") or "").strip().upper()[:20]
    if not symbol:
        out = iv.listing()
        return JsonResponse(out, status=200 if out["ok"] else 503)
    own = {}
    for key, low, high, words in (("r", 3, 40, "a return between 3 and 40"), ("g", 0, 20, "a growth rate between 0 and 20")):
        text = (request.GET.get(key) or "").strip()
        try:
            own[key] = float(text) / 100 if text else None
        except ValueError:
            own[key] = -1
        if own[key] is not None and not low / 100 <= own[key] <= high / 100:
            return JsonResponse({"ok": False, "error": f"Enter {words}."}, status=400)
    out = iv.company(symbol, own["r"], own["g"])
    return JsonResponse(out, status=200 if out["ok"] else 404)
