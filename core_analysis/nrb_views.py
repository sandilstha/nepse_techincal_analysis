"""JSON endpoints for NRB's monthly bank-wise statistics (services/nrb_monthly).

  /nrb/api/bank/?symbol=NIMB          one bank's monthly series (Stock 360 card)
  /nrb/api/ranking/?period=&group=    every bank of one group for one month
  /nrb/api/forecast-statement/?symbol=  one bank's forecast profit and loss, line by line
  /nrb/api/full-year/                 every commercial bank's projected full-year profit and loss
  /nrb/api/outlook/?sector=           any sector: projected profit and loss, expected dividends
  /nrb/api/forecast-test/             next quarter's forecast, and past ones against published reports

The data changes once a month, so both are cached for an hour and keyed on the
newest loaded month: a new sync shows up at once.
"""
import re

from django.core.cache import cache
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from .services import bank_forecast, bank_year, nrb_monthly as nrb, sector_outlook
from .services.sector_grading import SECTOR_CONFIG

TTL = 3600


def _latest():
    from .models import NrbKfiFile
    kfi = NrbKfiFile.objects.values_list("period", flat=True).first() or "none"
    from .models import NrbMonthlyFile
    from .models import BankSpread
    spread = BankSpread.objects.order_by("-updated_at").values_list("updated_at", flat=True).first()
    return ((NrbMonthlyFile.objects.values_list("period", flat=True).first() or "none") + "|" + kfi
            + (f"|{spread:%Y%m%d%H%M%S}" if spread else ""))


@require_GET
def nrb_bank_api(request):
    sym = re.sub(r"[^A-Z0-9]", "", (request.GET.get("symbol") or "").upper())[:20]
    if not sym:
        return JsonResponse({"ok": False, "error": "Missing symbol."})
    key = f"nrb_bank:v2:{_latest()}:{sym}"
    data = cache.get(key)
    if data is None:
        data = nrb.bank_view(sym) or {"ok": False, "symbol": sym,
                                       "error": f"{sym} is not in NRB's bank-wise statistics."}
        cache.set(key, data, TTL)
    return JsonResponse(data)


@require_GET
def nrb_ranking_api(request):
    period = (request.GET.get("period") or "").strip()
    if period and not re.fullmatch(r"\d{4}-\d{2}", period):
        return JsonResponse({"ok": False, "error": "Bad period."})
    group = (request.GET.get("group") or "Commercial Bank").strip()[:40]
    key = f"nrb_rank:v5:{_latest()}:{period}:{group}"
    data = cache.get(key)
    if data is None:
        data = nrb.ranking(period or None, group)
        cache.set(key, data, TTL)
    return JsonResponse(data)


@require_GET
def nrb_forecast_test_api(request):
    key = f"nrb_fctest:v3:{_latest()}"
    data = cache.get(key)
    if data is None:
        data = bank_forecast.accuracy_test()
        cache.set(key, data, TTL)
    return JsonResponse(data)


@require_GET
def nrb_forecast_statement_api(request):
    sym = re.sub(r"[^A-Z0-9]", "", (request.GET.get("symbol") or "").upper())[:20]
    if sym not in bank_forecast.BANKS:
        return JsonResponse({"ok": False, "error": "The quarter forecast covers the listed commercial banks only."})
    key = f"nrb_fcstmt:v3:{_latest()}:{sym}"
    data = cache.get(key)
    if data is None:
        data = bank_forecast.statement(sym)
        cache.set(key, data, TTL)
    return JsonResponse(data)


@require_GET
def nrb_full_year_api(request):
    from .dividend_views import _latest_closes
    closes, as_of = _latest_closes()
    key = f"nrb_year:v5:{_latest()}:{as_of}"
    data = cache.get(key)
    if data is None:
        from .models import CompanyProfile
        data = bank_year.full_year(closes)
        names = dict(CompanyProfile.objects.filter(symbol__in=bank_year.BANKS).values_list("symbol", "security_name"))
        for b in data.get("banks", []):
            b["name"] = names.get(b["s"], "")
        data["price_as_of"] = as_of.isoformat() if as_of else None
        cache.set(key, data, TTL)
    return JsonResponse(data)


@require_GET
def sector_outlook_api(request):
    sector = (request.GET.get("sector") or "").strip()
    if sector not in SECTOR_CONFIG:
        return JsonResponse({"ok": False, "error": "Pick a sector from the list."}, status=404)
    from .dividend_views import _latest_closes
    key = f"sector_outlook:v3:{_latest_closes()[1]}:" + re.sub(r"\W+", "_", sector)
    data = cache.get(key)
    if data is None:
        data = sector_outlook.outlook(sector)
        if data["ok"]:
            cache.set(key, data, 1800)
    return JsonResponse(data)
