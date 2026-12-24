from django.core.management.base import BaseCommand

from core_analysis.services import doed_hydro


class Command(BaseCommand):
    help = ("Sync the DoED Royalty Management System hydropower register and monthly "
            "energy sales (http://36.253.137.33/rmsdoed/Core/Home) for the Hydropower desk.")

    def add_arguments(self, parser):
        parser.add_argument("--years", type=int, default=3,
                            help="Latest N fiscal years of monthly energy to fetch (default 3).")
        parser.add_argument("--fy", nargs="*", default=None,
                            help="Specific fiscal years instead, e.g. --fy 081/82 082/83")
        parser.add_argument("--plant", type=int, nargs="*", default=None,
                            help="Only these DoED plant ids (default: all).")
        parser.add_argument("--pause", type=float, default=0.3,
                            help="Seconds between requests (be polite to the DoED server).")
        parser.add_argument("--locations", action="store_true",
                            help="Re-fetch every plant's detail page for district + map position "
                                 "(new plants are located automatically on each sync).")
        parser.add_argument("--rematch", action="store_true",
                            help="Only re-run promoter -> NEPSE symbol matching on stored plants.")

    def handle(self, *args, **opts):
        if opts["rematch"]:
            n = doed_hydro.rematch_symbols()
            self.stdout.write(self.style.SUCCESS(f"re-matched symbols: {n} plants changed"))
            return
        if opts["locations"]:
            n = doed_hydro.sync_locations(plant_ids=opts["plant"], only_missing=False,
                                          pause=opts["pause"], log=self.stdout.write)
            self.stdout.write(self.style.SUCCESS(f"locations: {n}"))
            return
        res = doed_hydro.sync(years=opts["years"], fiscal_labels=opts["fy"], plant_ids=opts["plant"],
                              pause=opts["pause"], log=self.stdout.write)
        n = doed_hydro.sync_locations(only_missing=True, pause=opts["pause"], log=self.stdout.write)
        self.stdout.write(f"new plant locations: {n}")
        self.stdout.write(self.style.SUCCESS(
            f"DoED sync done: {res['plants']} plants, FY {', '.join(res['fiscal_years'])}, "
            f"{res['months']} plant-months stored, {res['failed']} pages failed"))
