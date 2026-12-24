"""checklist_snapshot - save today's Daily Checklist picks (track record), or backfill past sessions.

    python manage.py checklist_snapshot               # run after the 16:00 sync (scheduled 16:20)
    python manage.py checklist_snapshot --backfill 60 # estimate the last 60 sessions once
"""
from django.core.management.base import BaseCommand, CommandError

from core_analysis.services import daily_checklist


class Command(BaseCommand):
    help = "Save the Daily Checklist picks for the latest session (or --backfill N past sessions)."

    def add_arguments(self, parser):
        parser.add_argument("--backfill", type=int, default=0,
                            help="Re-run the checklist for the last N past sessions (estimate: uses "
                                 "today's P/E and lock-in data). Live sessions are never overwritten.")

    def handle(self, *args, **opts):
        if opts["backfill"]:
            n = daily_checklist.backfill(days=opts["backfill"], log=self.stdout.write)
            self.stdout.write(self.style.SUCCESS(f"backfill done: {n} picks stored"))
            return
        d = daily_checklist.build_checklist(force=True)   # also saves the snapshot
        if not d.get("ok"):
            raise CommandError(d.get("error") or "checklist failed")
        top = ", ".join(r["symbol"] for r in d["rows"] if r.get("best")) or "none"
        m = d.get("market") or {}
        self.stdout.write(f"session {d['as_of']}: {d['kpis']['selected']} selected, top 5: {top}")
        self.stdout.write(f"market: {m.get('label')} (breadth {m.get('breadth')}%)")
        self.stdout.write(self.style.SUCCESS("snapshot saved"))
