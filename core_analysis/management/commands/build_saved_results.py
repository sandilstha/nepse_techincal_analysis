"""Calculate the slow desk results once and keep them in SQL (table computed_result).

Run by market_close_sync after every pass. Results that are already up to date are
left alone, so a repeat run costs about a second. Forecasts are not built here: each
stock is saved the first time somebody opens it, and out-of-date ones are deleted.
"""
import time

from django.core.cache import cache
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Fill the saved results for the Statistics screener, the Floor sheet accumulation radar and Intrinsic value."

    def handle(self, *args, **options):
        from core_analysis.models import ComputedResult
        from core_analysis.services import accumulation, forecast_desk, intrinsic_value, quant_stats, saved_results

        t0, built, failed = time.time(), [], []
        for period in quant_stats.PERIODS:
            key, want = quant_stats.screen_slot(period)
            if saved_results.load(key, want) is None:
                (built if quant_stats.screen(period)["rows"] else failed).append(key)
        # This command is the only writer of the scans. The web server keeps floor sheet
        # totals in memory for minutes, so it could save old totals under a new stamp.
        for rng in accumulation.SAVED_RANGES:
            key, want = accumulation.saved_slot(rng)
            if saved_results.load(key, want) is None:
                scan = accumulation._scan_market(range_key=rng)
                ok = scan.get("ok") and saved_results.save(key, want, scan, scan["as_of"])
                (built if ok else failed).append(key)
        cache.delete("intrinsic:stamp")
        if saved_results.load(intrinsic_value.SAVED_KEY, intrinsic_value.saved_stamp()) is None:
            (built if intrinsic_value.inputs()["ok"] else failed).append(intrinsic_value.SAVED_KEY)
        old, _ = (ComputedResult.objects.filter(key__startswith="forecast|")
                  .exclude(stamp=forecast_desk.saved_stamp()).delete())
        self.stdout.write(f"saved results: built {', '.join(built) or 'nothing (all up to date)'}"
                          f"{'; not built ' + ', '.join(failed) if failed else ''}"
                          f"; {old} old forecast(s) removed; {time.time() - t0:.1f}s")
