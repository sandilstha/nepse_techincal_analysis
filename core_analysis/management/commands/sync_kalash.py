"""Kalash Stock quarterly statements: fetch, map and use ahead of our own figures.

    python manage.py sync_kalash                  # daily: up to 60 companies, the ones
                                                  # missing the newest quarter first
    python manage.py sync_kalash --all            # every company we hold (~15 minutes)
    python manage.py sync_kalash NABIL ADBL       # just these
    python manage.py sync_kalash --from-dir DIR   # load saved JSON files instead of fetching
    python manage.py sync_kalash --no-fetch       # only re-learn the map and re-apply
    python manage.py sync_kalash --dry-run        # count what would change, write nothing
    python manage.py sync_kalash --undo [TICKER ...]   # put our own figures back

The account is read from kalash_stock/.env (settings.KALASH_ENV_FILE). See
services/kalash_fundamentals.py for the checks a Kalash figure must pass.
"""
from django.core.management.base import BaseCommand

from core_analysis.services import kalash_fundamentals as kf


class Command(BaseCommand):
    help = "Fetch Kalash Stock statements and use them ahead of the funda.aurasrp figures."

    def add_arguments(self, parser):
        parser.add_argument("tickers", nargs="*")
        parser.add_argument("--all", action="store_true")
        parser.add_argument("--limit", type=int, default=60)
        parser.add_argument("--from-dir")
        parser.add_argument("--no-fetch", action="store_true")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--undo", action="store_true")

    def handle(self, *args, **o):
        say = self.stdout.write
        tickers = [t.strip().upper() for t in o["tickers"] if t.strip()]
        if o["undo"]:
            say(f"Put back {kf.undo(tickers or None)} figures.")
            return

        if o["from_dir"]:
            say(f"Loaded {kf.import_dir(o['from_dir'])} new or changed quarters from {o['from_dir']}.")
        elif not o["no_fetch"]:
            todo = tickers or (kf.our_tickers() if o["all"] else kf.due_tickers(o["limit"]))
            say(f"Fetching {len(todo)} companies from Kalash Stock ...")
            done, changed = kf.fetch(todo, log=say)
            say(f"  {done} companies read, {changed} new or changed quarters.")

        mapping = kf.learn_mapping(save=not o["dry_run"])
        lines = sum(len(m) for s in mapping.values() for m in s.values())
        say(f"Map: {lines} Kalash lines tied to our items across {len(mapping)} sectors.")
        counts = kf.apply(tickers or None, mapping, dry_run=o["dry_run"])
        say(("Would change: " if o["dry_run"] else "Applied: ") +
            ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
