"""sync_listed_shares - listed share counts for the index contributors.

Source: our NEPSE-API (LIVE_FLOORSHEET_API, default http://127.0.0.1:7000), /CompanyDetails
per symbol. NEPSE-API rate-limits itself (about 25 requests a minute), so a full run over
~330 stocks takes about 15 minutes; it only refetches counts older than --max-age days.

    python manage.py sync_listed_shares              # refresh counts older than 7 days
    python manage.py sync_listed_shares --all        # refetch every stock
    python manage.py sync_listed_shares NABIL NICA   # just these
"""
import time
from datetime import timedelta

import requests
from django.core.management.base import BaseCommand
from django.utils import timezone

from core_analysis.models import CompanyProfile, ListedShares, NepseDailyStockPrice
from core_analysis.services import index_contributors as ic
from core_analysis.services.live_floorsheet import API

SKIP_SECTORS = {"Non-Convertible Debentures", "Preference Shares", "Corporate Debentures",
                "Government Bonds"}


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


class Command(BaseCommand):
    help = "Fetch listed share counts from NEPSE (via NEPSE-API) for the index contributors."

    def add_arguments(self, parser):
        parser.add_argument("symbols", nargs="*")
        parser.add_argument("--all", action="store_true", help="Refetch every stock.")
        parser.add_argument("--max-age", type=int, default=7, help="Refetch counts older than this many days.")

    def handle(self, *args, **opts):
        try:
            requests.get(f"{API}/", timeout=10)
        except requests.RequestException:
            self.stdout.write(f"NEPSE-API not reachable at {API}: skipped (it runs 10:40-18:40)")
            return
        if opts["symbols"]:
            todo = [s.upper() for s in opts["symbols"]]
        else:
            since = timezone.localdate() - timedelta(days=30)
            traded = set(NepseDailyStockPrice.objects.filter(business_date__gte=since)
                         .values_list("symbol", flat=True).distinct())
            try:
                traded |= {r["symbol"] for r in requests.get(f"{API}/LiveMarket", timeout=60).json()}
            except (requests.RequestException, ValueError):
                pass
            sectors = dict(CompanyProfile.objects.values_list("symbol", "sector_name"))
            todo = sorted(s for s in traded if sectors.get(s) not in SKIP_SECTORS)
            if not opts["all"]:
                fresh = set(ListedShares.objects.filter(
                    synced_at__gte=timezone.now() - timedelta(days=opts["max_age"])).values_list("symbol", flat=True))
                todo = [s for s in todo if s not in fresh]
        self.stdout.write(f"{len(todo)} stocks to fetch from {API}")

        done = failed = 0
        for i, sym in enumerate(todo, 1):
            data = None
            for attempt in range(3):
                try:
                    r = requests.get(f"{API}/CompanyDetails", params={"symbol": sym}, timeout=120)
                    if r.status_code == 429:
                        time.sleep(30)
                        continue
                    if r.ok:
                        data = r.json()
                    break
                except (requests.RequestException, ValueError):
                    time.sleep(10)
            shares = _int((data or {}).get("stockListedShares"))
            if not shares:
                failed += 1
                self.stdout.write(f"  {sym}: no listed shares")
                continue
            sec = data.get("security") or {}
            ListedShares.objects.update_or_create(symbol=sym, defaults={
                "security_id": _int(sec.get("id")),
                "security_name": (sec.get("securityName") or "").strip(),
                "sector": ((sec.get("companyId") or {}).get("sectorMaster") or {}).get("sectorDescription") or "",
                "instrument": (sec.get("instrumentType") or {}).get("code") or "",
                "listed_shares": shares,
                "public_shares": _int(data.get("publicShares")),
                "promoter_shares": _int(data.get("promoterShares")),
            })
            done += 1
            if i % 25 == 0:
                self.stdout.write(f"  {i}/{len(todo)}")
        ic.clear_cache()
        self.stdout.write(f"listed shares: {done} saved, {failed} failed")
