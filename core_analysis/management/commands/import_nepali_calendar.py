"""Load the Nepali-English calendar (BS 1992 to 2100) into the database.

    manage.py import_nepali_calendar                    load the data file that comes with the code
    manage.py import_nepali_calendar --if-empty         the same, only into an empty table (Docker start)
    manage.py import_nepali_calendar --fetch 2084       read a year again from the website first, for
                                                        its tithi and festivals (also 1992-2100)
"""
from concurrent.futures import ThreadPoolExecutor

from django.core.management.base import BaseCommand, CommandError

from core_analysis.models import NepaliCalendarDay
from core_analysis.services import nepali_calendar as nc


class Command(BaseCommand):
    help = "Load the Nepali-English calendar into nepali_calendar_days and nepali_calendar_periods"

    def add_arguments(self, parser):
        parser.add_argument("--fetch", metavar="YEAR", help="BS year, or a range such as 1992-2100, to read from the website")
        parser.add_argument("--pages", metavar="FOLDER", help="keep the downloaded pages here, and use the ones already in it")
        parser.add_argument("--if-empty", action="store_true", help="do nothing when the calendar is already loaded")

    def handle(self, *args, **o):
        if o["if_empty"] and NepaliCalendarDay.objects.exists():
            self.stdout.write("  Nepali calendar: already loaded")
            return
        months = nc.read_file() if nc.DATA_FILE.exists() else {}
        if o["fetch"]:
            months.update(self._fetch(o["fetch"], o["pages"]))
        if not months:
            raise CommandError("There is no data file yet: use --fetch 1992-2100")
        wrong = nc.check(months)
        if wrong:
            raise CommandError("Nothing was changed. " + "; ".join(wrong[:5]))
        if o["fetch"]:
            nc.write_file(months)
        for (y, m), here, ours in nc.check_against(months):
            self.stdout.write(self.style.WARNING(f"  {y}-{m:02d} starts {here} here, but {ours} in bs_calendar.py"))
        moved = [k for k, v in sorted(months.items()) if "printed" in v]
        if moved:
            self.stdout.write(f"  English dates follow the weekdays in {len(moved)} months where the website prints them a day off: "
                              f"BS {', '.join(map(str, sorted({y for y, _ in moved})))}")
        days, periods = nc.load(months)
        self.stdout.write(self.style.SUCCESS(f"  Nepali calendar: {days:,} days, {periods:,} months and quarters, "
                                             f"BS {min(months)[0]} to {max(months)[0]}"))

    def _fetch(self, years, folder):
        try:
            first, last = (int(y) for y in (years.split("-") * 2)[:2])
        except ValueError:
            first = last = 0
        if not nc.FIRST_YEAR <= first <= last <= nc.LAST_YEAR:
            raise CommandError(f"--fetch needs BS years between {nc.FIRST_YEAR} and {nc.LAST_YEAR}")
        jobs = [(y, m) for y in range(first, last + 1) for m in range(1, 13)]
        with ThreadPoolExecutor(2) as pool:                # one small site: go slowly
            return dict(zip(jobs, pool.map(lambda k: nc.parse_month(nc.fetch_month(*k, folder), *k), jobs)))
