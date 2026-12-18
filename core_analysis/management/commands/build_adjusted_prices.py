"""Build our own bonus/rights-adjusted price table (price_adjusted).

    python manage.py build_adjusted_prices            # incremental (after each sync)
    python manage.py build_adjusted_prices --full     # rewrite everything
    python manage.py build_adjusted_prices --symbol NABIL --symbol SBL
"""
import time

from django.core.management.base import BaseCommand

from core_analysis.services import price_adjust


class Command(BaseCommand):
    help = "Compute and store bonus/rights-adjusted prices from NEPSE's own daily rows."

    def add_arguments(self, p):
        p.add_argument("--full", action="store_true", help="Rewrite every symbol.")
        p.add_argument("--symbol", action="append", default=[], help="Limit to these symbols.")

    def handle(self, *a, **o):
        t0 = time.time()
        syms = [s.strip().upper() for s in o["symbol"] if s.strip()]
        s = price_adjust.build(symbols=syms or None, full=o["full"])
        h = price_adjust.health()
        self.stdout.write(
            f"adjusted prices: {s['symbols']} symbols, {s['rewritten']} rebuilt, "
            f"{s['rows_written']:,} rows written, {s['new_events']} new events, "
            f"{s['flagged']} flagged | newest {h['adjusted_latest']} (raw {h['raw_latest']}) | "
            f"{h['events']} events stored | {time.time() - t0:.1f}s")
        if h["adjusted_latest"] != h["raw_latest"]:
            self.stdout.write(self.style.WARNING(
                f"  adjusted table is behind the raw prices ({h['adjusted_latest']} vs {h['raw_latest']})"))
