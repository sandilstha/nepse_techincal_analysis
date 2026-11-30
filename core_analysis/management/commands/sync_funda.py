"""Sync latest published fundamentals from funda.aurasrp.com.np into our DB.

Usage:
    python manage.py sync_funda SAMINA RSDC FMDBL
    python manage.py sync_funda --all      # every company the source lists

Each symbol's newest reported quarter is upserted into FundaFundamentalSnapshot,
which the Stock 360 overview cards read.
"""

import time

from django.core.management.base import BaseCommand

from core_analysis.models import FinancialStatement, MutualFundNav
from core_analysis.services.funda_financials import sector_symbols, sync_symbol


class Command(BaseCommand):
    help = "Pull latest published fundamentals from funda.aurasrp.com.np into the DB."

    def add_arguments(self, parser):
        parser.add_argument("symbols", nargs="*", help="Ticker symbols to sync, e.g. SAMINA RSDC")
        parser.add_argument("--all", action="store_true", help="Sync every symbol the source lists")
        parser.add_argument("--sleep", type=float, default=0.3, help="Seconds between requests")

    def handle(self, *args, **opts):
        symbols = [s.strip().upper() for s in opts["symbols"] if s.strip()]

        if opts["all"]:
            symbols = self._all_symbols() or symbols

        if not symbols:
            self.stderr.write("Give one or more symbols, or pass --all.")
            return

        ok = 0
        for sym in symbols:
            res = sync_symbol(sym)
            if res.get("ok"):
                ok += 1
                self.stdout.write(self.style.SUCCESS(
                    f"[OK]   {sym}: {res['period']} — {res.get('fs_note', '')}"))
            else:
                self.stdout.write(self.style.WARNING(f"[FAIL] {sym}: {res.get('error')}"))
            time.sleep(opts["sleep"])

        self.stdout.write(f"\nSynced {ok}/{len(symbols)} symbols.")

    def _all_symbols(self):
        # The source's unfiltered list returns Commercial Banks only (19 of ~280),
        # so walk it sector by sector.
        sectors = (
            FinancialStatement.objects.order_by()
            .values_list("sector", flat=True).distinct()
        )
        symbols = set()
        for sector in sectors:
            found = sector_symbols(sector)
            if found is None:
                self.stderr.write(f"Could not list companies for {sector}.")
            else:
                symbols.update(found)
        # Closed-end schemes filed under an equity sector (LSH12, RSY2, SAEF2)
        # have no statements to pull; anything with a NAV row is a fund.
        symbols -= set(MutualFundNav.objects.values_list("symbol", flat=True).distinct())
        return sorted(symbols)
