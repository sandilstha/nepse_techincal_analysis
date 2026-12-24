"""Sector Grading desk — JSON + CSV for the Fundamental Analysis "Sector Grading" tab.

Thin wrapper over ``services.sector_grading`` (a database-driven port of the
desk's Excel grading workbooks). ``?sector=`` picks the sector; ``?format=csv``
downloads the ranked table with every metric's raw value and 0-100 score.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date as _date

from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_GET

from core_analysis.services import sector_grading as sg


def _csv(payload):
    buf = io.StringIO()
    w = csv.writer(buf)
    keys = [m["key"] for m in payload["weights"]]
    labels = {m["key"]: m["label"] for m in payload["weights"]}
    w.writerow(["Rank", "Ticker", "Company", "Size", "Period", "F Grade (Quality)",
                "V Grade (Valuation)", "FINAL", "Grade", "Signal", "LTP"]
               + [labels[k] for k in keys] + [labels[k] + " score" for k in keys])
    for r in payload["rows"]:
        w.writerow([r["rank"], r["ticker"], r["name"], r["size"], r["period"],
                    r["f_grade"], r["v_grade"], r["final"], r["grade"], r["signal"], r["price"]]
                   + [("" if r["metrics"].get(k) is None else r["metrics"][k]) for k in keys]
                   + [r["scores"].get(k, "") for k in keys])
    return buf.getvalue()


@require_GET
def sector_grading_api(request):
    sectors = sg.available_sectors()
    sector = (request.GET.get("sector") or "").strip()
    if sector not in sectors:
        sector = "Commercial Banks" if "Commercial Banks" in sectors else (sectors[0] if sectors else None)
    if not sector:
        return JsonResponse({"ok": False, "error": "No sectors available.", "sectors": []}, status=404)

    payload = dict(sg.build_sector_grading(sector))
    payload["sectors"] = sectors
    payload["sector"] = sector

    if (request.GET.get("format") or "").lower() == "csv":
        if not payload.get("ok"):
            return HttpResponse(payload.get("error", "No data."), content_type="text/plain", status=400)
        slug = re.sub(r"\W+", "_", sector.lower()).strip("_")
        resp = HttpResponse("﻿" + _csv(payload), content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="grading_{slug}_{_date.today().isoformat()}.csv"'
        return resp
    return JsonResponse(payload, status=200 if payload.get("ok") else 404)
