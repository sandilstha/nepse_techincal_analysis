"""sync_power_grid - refresh the transmission grid layer of the Hydropower map from OpenStreetMap.

    python manage.py sync_power_grid                          # Overpass query (1-3 min)
    python manage.py sync_power_grid --from-dir standalone\\nepal_grid_output
                                                              # use the standalone script's files

Writes core_analysis/data/power_grid.json (lines + substations). A failed or empty fetch
keeps the existing file.
"""
from django.core.management.base import BaseCommand, CommandError

from core_analysis.services import power_grid


class Command(BaseCommand):
    help = "Refresh the Nepal transmission lines + substations map layer (OpenStreetMap)."

    def add_arguments(self, parser):
        parser.add_argument("--from-dir", help="Folder with nepal-osm-grid.json and nepal-substations.json")

    def handle(self, *args, **opts):
        try:
            payload = (power_grid.import_dir(opts["from_dir"]) if opts["from_dir"]
                       else power_grid.from_overpass(power_grid.fetch_overpass()))
            path = power_grid.save(payload)
        except Exception as e:
            raise CommandError(f"power grid sync failed (existing map kept): {e}")
        s = payload["stats"]
        km = ", ".join(f"{k} kV {v:,} km" for k, v in s["km"].items() if k not in ("unknown", "low"))
        self.stdout.write(f"{s['lines']} line segments ({km}), {s['substations']} substations; "
                          f"OSM data as of {payload['osm_timestamp'] or '-'}")
        self.stdout.write(self.style.SUCCESS(f"saved {path}"))
