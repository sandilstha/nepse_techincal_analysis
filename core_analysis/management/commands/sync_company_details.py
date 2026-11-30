"""sync_company_details - fill NEPSE code, trading flag and listing date in nepse_company_profiles.

    python manage.py sync_company_details
"""
from django.core.management.base import BaseCommand, CommandError

from core_analysis.services import company_details


class Command(BaseCommand):
    help = "Fill NEPSE code / trading flag / listing date for every company (Hathway Stock companies page)."

    def handle(self, *args, **opts):
        try:
            res = company_details.sync(log=self.stdout.write)
        except Exception as e:  # network error or page layout changed
            raise CommandError(f"company details sync failed: {e}")
        self.stdout.write(self.style.SUCCESS(
            f"done: {res['updated']} updated, {res['created']} new, {len(res['mismatches'])} code corrections"))
