"""JSON endpoints for NRB's monthly bank-wise statistics (services/nrb_monthly).

  /nrb/api/bank/?symbol=NIMB          one bank's monthly series (Stock 360 card)
  /nrb/api/ranking/?period=&group=    every bank of one group for one month

The data changes once a month, so both are cached for an hour and keyed on the
newest loaded month: a new sync shows up at once.
"""
import re

from django.core.cache import cache
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from .services import nrb_monthly as nrb

TTL = 3600


def _latest():
    from .models import NrbKfiFile
    kfi = NrbKfiFile.objects.values_list("period", flat=True).first() or "none"
    from .models import NrbMonthlyFile
    return (NrbMonthlyFile.objects.values_list("period", flat=True).first() or "none") + "|" + kfi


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
    key = f"nrb_rank:v2:{_latest()}:{period}:{group}"
    data = cache.get(key)
    if data is None:
        data = nrb.ranking(period or None, group)
        cache.set(key, data, TTL)
    return JsonResponse(data)
