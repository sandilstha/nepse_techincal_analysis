"""Latest YTM tab (Fundamentals): live debenture YTM vs the current interest rate.

    /fundamentals/auction/                 every listed debenture, valued at the benchmark rate
    /fundamentals/auction/?rate=6.5        ... at 6.5%
    /fundamentals/auction/?id=1            a stored auction (import_debenture_auction)
    add &format=csv for a download
"""
import csv

from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_GET

from core_analysis.services import debenture_auction as da

_CSV_COLS = [
    ("symbol", "Debenture"), ("status", "Status"), ("units", "Units"), ("coupon", "Coupon %"),
    ("maturity", "Maturity"), ("years_left", "Years left"), ("price", "LTP"), ("price_date", "LTP date"),
    ("ytm", "YTM % at LTP"), ("simple_ytm", "Simple yield %"), ("fair", "Fair price at rate"),
    ("gap_pct", "LTP vs fair %"), ("spread_bp", "Spread over rate (bp)"), ("valuation", "Valuation"),
    ("bid_rate", "Our bid"), ("bid_ytm", "YTM % at our bid"),
]


def _rate(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if -20 < x < 50 else None


@require_GET
def debenture_auction_api(request):
    aid = (request.GET.get("id") or "").strip()
    data = da.build(int(aid) if aid.isdigit() else None, rate=_rate(request.GET.get("rate")),
                    source="auction" if aid.isdigit() else "all")
    if request.GET.get("format") == "csv" and data.get("ok"):
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="latest_ytm_{data["today"]}.csv"'
        w = csv.writer(resp)
        w.writerow([h.replace("at rate", f"at {data['rate']:g}%") for _, h in _CSV_COLS]
                   + ["Next coupon date", "Next coupon Rs/unit", "Last buy day (est.)", "Buyer today gets it"])
        for r in data["rows"]:
            nc = r.get("next_coupon") or {}
            w.writerow(["" if r.get(k) is None else r.get(k) for k, _ in _CSV_COLS]
                       + [nc.get("date", ""), nc.get("amount", ""), nc.get("buy_by", ""),
                          ("yes" if nc.get("eligible") else "no - goes to seller") if nc else ""])
        return resp
    return JsonResponse(data, status=200 if data.get("ok") else 404)
