"""Refresh the market calendar: NEPSE's holidays and meeting notices, ShareSansar's AGM list.

Runs after the daily close sync. Each source is tried on its own, so one that is down leaves
the others up to date and never fails the price sync.

    python manage.py sync_calendar                    # this year and next, newest notices
    python manage.py sync_calendar --all --force      # everything NEPSE has (first load)
"""
from django.core.management.base import BaseCommand

from core_analysis.services import market_calendar as mc


class Command(BaseCommand):
    help = "Refresh holidays, AGM/SGM dates and book closures for the calendar page."

    def add_arguments(self, p):
        p.add_argument("--all", action="store_true", help="Holidays since 2019 and every NEPSE notice.")
        p.add_argument("--force", action="store_true", help="Run even if it ran in the last few hours.")

    def handle(self, *a, **o):
        if not o["force"] and mc.is_fresh():
            self.stdout.write("  calendar: read a short while ago, nothing to do")
            return
        year = mc.nepal_today().year
        jobs = [(f"holidays {y}", lambda y=y: mc.save_holidays(mc._api("/Holidays", year=y), y))
                for y in range(2019 if o["all"] else year, year + 2)]
        jobs += [("NEPSE notices", lambda: mc.sync_notices(None if o["all"] else mc.NOTICE_PAGES)),
                 ("ShareSansar AGM list", mc.sync_sharesansar)]
        for label, job in jobs:
            try:
                self.stdout.write(f"  calendar, {label}: {job()} rows")
            except Exception as exc:
                self.stderr.write(self.style.WARNING(f"  calendar, {label} failed: {str(exc)[:160]}"))
