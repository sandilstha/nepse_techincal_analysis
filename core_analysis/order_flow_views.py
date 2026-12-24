"""Order Flow board (/order-flow/): build-ups, session paths and setups from the floorsheet."""
import logging
import os
from datetime import date

from django.contrib.staticfiles import finders
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET

from core_analysis.services import order_flow

logger = logging.getLogger(__name__)


def _asset_version():
    paths = (finders.find(f"core_analysis/{p}") for p in ("js/order-flow.js", "css/order-flow.css"))
    return max((int(os.path.getmtime(p)) for p in paths if p), default=1)


def _args(request):
    try:
        day = date.fromisoformat(request.GET["date"]) if request.GET.get("date") else None
    except ValueError:
        day = None
    try:
        tf = int(request.GET.get("tf") or 15)
    except ValueError:
        tf = 15
    return day, tf if tf in order_flow.TIMEFRAMES else 15


@require_GET
def order_flow_view(request):
    return render(request, "core_analysis/order_flow.html", {
        "page_badge": "FLOW", "page_title": "Order Flow", "page_section": "orderflow",
        "page_sub": "Long and short build-ups, session paths and setups, from the day's floorsheet",
        "of_version": _asset_version(), "timeframes": order_flow.TIMEFRAMES,
    })


@require_GET
def order_flow_api(request):
    day, tf = _args(request)
    try:
        return JsonResponse(order_flow.board(day=day, tf=tf))
    except Exception:
        logger.exception("Order flow board failed")
        return JsonResponse({"ok": False, "reason": "Could not build the board right now."}, status=500)


@require_GET
def order_flow_stock_api(request):
    from core_analysis.services import bulk_orders as bo

    day, tf = _args(request)
    day = day or bo.session_day()
    sym = (request.GET.get("symbol") or "").strip().upper()[:20]
    try:
        d = order_flow.detail(day, sym, tf) if day and sym else None
    except Exception:
        logger.exception("Order flow detail failed for %s", sym)
        d = None
    if d is None:
        return JsonResponse({"ok": False, "reason": f"No trades for {sym or '-'} on {day}."}, status=404)
    return JsonResponse({"ok": True, **d})
