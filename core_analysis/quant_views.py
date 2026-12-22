"""Statistics desk: return and risk figures from our own adjusted prices (services/quant_stats)."""
import logging
import math
import os

from django.contrib.staticfiles import finders
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET

from core_analysis.services import forecast_desk, price_forecast, quant_stats

logger = logging.getLogger(__name__)


def _asset_version():
    paths = (finders.find(f"core_analysis/{p}") for p in ("js/quant-desk.js", "js/quant-forecast.js", "css/quant-desk.css"))
    return max((int(os.path.getmtime(p)) for p in paths if p), default=1)


def _period(request):
    p = (request.GET.get("period") or "1Y").upper()
    return p if p in quant_stats.PERIODS else "1Y"


def quant_desk_view(request):
    return render(request, "core_analysis/quant_desk.html", {
        "page_badge": "STAT", "page_title": "Statistics Desk", "page_section": "statistics",
        "page_sub": "Return, risk and correlation for every stock and index, from our own adjusted prices",
        "quant_version": _asset_version(),
        "forecast_models": [{"key": k, "name": price_forecast.MODELS[k], **n} for k, n in forecast_desk.NOTES.items()],
        "forecast_check": forecast_desk.validation(),
    })


def _reply(build):
    try:
        data = build()
    except Exception:
        logger.exception("Statistics desk request failed")
        return JsonResponse({"ok": False, "error": "Unable to calculate these statistics right now."}, status=500)
    if data is None:
        return JsonResponse({"ok": False, "error": "No price history for this symbol."}, status=404)
    return JsonResponse({"ok": True, **data})


@require_GET
def quant_screen_api(request):
    return _reply(lambda: quant_stats.screen(_period(request)))


@require_GET
def quant_profile_api(request):
    symbol = (request.GET.get("symbol") or "")[:60]
    return _reply(lambda: quant_stats.profile(symbol, _period(request)))


@require_GET
def quant_corr_api(request):
    symbols = (request.GET.get("symbols") or "")[:800].split(",")
    return _reply(lambda: quant_stats.correlation(symbols, _period(request)))


def _forecast(request):
    """Forecast payload for the request's options; anything unusable falls back to the default."""
    def price(name):
        try:
            v = float(request.GET.get(name) or 0)
        except ValueError:
            return None
        return round(v, 2) if math.isfinite(v) and 0 < v < 1e7 else None

    def whole(name):
        raw = request.GET.get(name) or ""
        return int(raw) if raw.isdigit() and len(raw) < 7 else 0
    paths, days, drift = whole("paths"), whole("days"), request.GET.get("drift")
    return forecast_desk.for_symbol(
        (request.GET.get("symbol") or "")[:60], start=price("start"), target=price("target"), floor=price("floor"),
        n=paths if paths in forecast_desk.PATHS else forecast_desk.PATHS[0], days=days if 5 <= days <= 252 else None,
        drift=drift if drift in price_forecast.DRIFTS else "zero", cap=request.GET.get("cap") != "0")


@require_GET
def quant_forecast_api(request):
    return _reply(lambda: _forecast(request))


@require_GET
def quant_forecast_excel(request):
    try:
        d = _forecast(request)
        if not d or "short" in d:
            return HttpResponse("Not enough price history for this symbol.", status=404, content_type="text/plain")
        found = quant_stats.resolve(d["symbol"])
        body = forecast_desk.excel(d, found[4] if found else None)
    except Exception:
        logger.exception("Forecast Excel failed")
        return HttpResponse("Unable to build the file right now.", status=500, content_type="text/plain")
    out = HttpResponse(body, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    out["Content-Disposition"] = f'attachment; filename="{d["symbol"].replace(" ", "_").replace("/", "_")}_forecast_{d["date"]}.xlsx"'
    return out
