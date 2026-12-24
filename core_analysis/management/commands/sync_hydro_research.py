"""sync_hydro_research - store the hydropower analyst sheet in the hydro_company_research table.

    python manage.py sync_hydro_research
"""
from django.core.management.base import BaseCommand, CommandError

from core_analysis.services import hydro_research


class Command(BaseCommand):
    help = "Sync the hydropower analyst Google Sheet (Core Database tab) into hydro_company_research."

    def handle(self, *args, **opts):
        try:
            res = hydro_research.sync(log=self.stdout.write)
        except Exception as e:  # network error or sheet layout changed
            raise CommandError(f"hydro research sync failed: {e}")
        self.stdout.write(self.style.SUCCESS(f"done: {res['rows']} companies"))
