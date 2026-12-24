"""sync_nea_energy - store NEA's daily "Energy Details" panel (generation, import, export, demand).

    python manage.py sync_nea_energy
"""
from django.core.management.base import BaseCommand, CommandError

from core_analysis.services import nea_energy


class Command(BaseCommand):
    help = "Read the NEA homepage Energy Details panel into nea_energy_days."

    def handle(self, *args, **opts):
        try:
            res = nea_energy.sync()
        except Exception as e:
            raise CommandError(f"NEA energy sync failed: {e}")
        self.stdout.write(", ".join(f"{k}={v:,.0f}" for k, v in res.items() if k != "published_on"))
        self.stdout.write(self.style.SUCCESS(f"stored NEA energy for {res['published_on']}"))
