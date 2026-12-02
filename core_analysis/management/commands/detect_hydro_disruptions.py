"""detect_hydro_disruptions - record plant-months that fell sharply vs a year earlier (with revenue lost).

    python manage.py detect_hydro_disruptions

Runs after every DoED sync (scripts/weekly_reference_sync.bat). Causes typed on the
Hydropower desk are kept.
"""
from django.core.management.base import BaseCommand

from core_analysis.services import doed_hydro


class Command(BaseCommand):
    help = "Record hydropower plant-months down 40%+ (or to zero) against a year earlier."

    def handle(self, *args, **opts):
        res = doed_hydro.detect_disruptions(log=self.stdout.write)
        self.stdout.write(self.style.SUCCESS(f"done: {res['records']} disruption records"))
