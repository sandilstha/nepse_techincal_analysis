"""sync_live_floorsheet - capture live trades during market hours.

Source: our NEPSE-API collector (LIVE_FLOORSHEET_API, default http://127.0.0.1:7000; NEPSE
hides brokers until the close); falls back to the office live-floorsheet feed if it is unreachable.

    python manage.py sync_live_floorsheet          # one poll (scheduled every minute 10:45-15:40;
                                                   # after the close it copies the broker numbers)
    python manage.py sync_live_floorsheet --force  # poll even outside market hours (testing)

Feed URL: LIVE_FLOORSHEET_URL in .env (default http://192.168.1.29:5173/api/live-floorsheet/).
Outside 11:00-15:00 the feed answers 403; the command then exits quietly with code 0.
"""
from django.core.management.base import BaseCommand, CommandError

from core_analysis.services import live_floorsheet as lf


class Command(BaseCommand):
    help = "Poll the live floorsheet feed and store new trades (live_floorsheet_trades)."

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true", help="Poll even outside market hours.")

    def handle(self, *args, **opts):
        if not opts["force"] and not lf.poll_window():
            self.stdout.write("market closed - nothing to poll")
            return
        try:
            lf.sync(log=self.stdout.write)
        except lf.FeedClosed as e:
            self.stdout.write(f"feed closed: {e}")
        except Exception as e:
            raise CommandError(f"live floorsheet poll failed: {e}")
