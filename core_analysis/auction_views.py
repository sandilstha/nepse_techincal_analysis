"""Latest YTM tab (Fundamentals): live YTM / bid sheet for a stored auction or all listed debentures."""
import csv

from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_GET

from core_analysis.services import debenture_auction as da

_CSV_COLS = [
    ("symbol", "Debenture"), ("status", "Status"), ("units", "Units on offer"), ("coupon", "Coupon %"),
    ("maturity", "Maturity"), ("years_left", "Years left"), ("price", "LTP"), ("price_date", "LTP date"),
    ("value", "Value at LTP"), ("ytm", "YTM % at LTP"), ("simple_ytm", "Simple yield %"),
    ("bid_lo", "Bid for target 1"), ("bid_hi", "Bid for target 2"), ("bid_rate", "Our bid"),
    ("bid_ytm", "YTM % at our bid"), ("bid_value", "Value at our bid (all units)"),
]


def _target(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if -50 < x < 100 else None


@require_GET
def debenture_auction_api(request):
    aid = request.GET.get("id")
    lo, hi = _target(request.GET.get("lo")), _target(request.GET.get("hi"))
    data = da.build(int(aid) if aid and aid.isdigit() else None,
                    targets=(lo, hi) if lo is not None and hi is not None else None,
                    source="all" if aid == "all" else "auction")
    if request.GET.get("format") == "csv" and data.get("ok"):
        t = data["targets"]
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="latest_ytm_{data["today"]}.csv"'
        w = csv.writer(resp)
        w.writerow([h.replace("target 1", f"{t[0]:g}% YTM").replace("target 2", f"{t[1]:g}% YTM") for _, h in _CSV_COLS]
                   + ["Next coupon date", "Next coupon Rs/unit", "Last buy day (est.)", "Buyer today gets it"])
        for r in data["rows"]:
            nc = r.get("next_coupon") or {}
            w.writerow(["" if r.get(k) is None else r.get(k) for k, _ in _CSV_COLS]
                       + [nc.get("date", ""), nc.get("amount", ""), nc.get("buy_by", ""),
                          ("yes" if nc.get("eligible") else "no - goes to seller") if nc else ""])
        return resp
    return JsonResponse(data, status=200 if data.get("ok") else 404)
