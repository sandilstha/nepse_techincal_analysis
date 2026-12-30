"""Market calendar page (/calendar/). The dates come from services/market_calendar."""
from __future__ import annotations

import os

from django.contrib.staticfiles import finders
from django.http import JsonResponse
from django.shortcuts import render
from django.utils.dateparse import parse_date

from .services import market_calendar as mc

COMING_DAYS = (7, 30, 90)


def _asset_version():
    paths = (finders.find(f"core_analysis/{p}") for p in ("js/market-calendar.js", "css/market-calendar.css"))
    return max((int(os.path.getmtime(p)) for p in paths if p), default=1)


def calendar_view(request):
    return render(request, "core_analysis/market_calendar.html", {
        "month": mc.month(),
        "coming": mc.coming(COMING_DAYS[0]),
        "coming_days": COMING_DAYS,
        "asset_version": _asset_version(),
    })


def calendar_month_api(request):
    try:
        day = parse_date(request.GET.get("day", ""))
    except ValueError:                                   # well formed but impossible, e.g. 2026-02-31
        day = None
    return JsonResponse(mc.month(request.GET.get("month", ""), request.GET.get("cal") == "bs", day=day))


def calendar_coming_api(request):
    try:
        days = int(request.GET.get("days", ""))
    except ValueError:
        days = 0
    return JsonResponse(mc.coming(days if days in COMING_DAYS else COMING_DAYS[0]))
