"""import_debenture_auction - load a debenture auction workbook into the system.

    python manage.py import_debenture_auction "C:\\Users\\Admin\\Desktop\\NEA Retirement fund Debenture Auction.xlsx"
    python manage.py import_debenture_auction file.xlsx --name "NEA Retirement Fund" --keep-bids

Reads the lot sheet (Script, Units, Coupon, maturity, Frequency, par value), the fund budgets
(rows above "Total" in sheet "working") and the planned bids (the "Script / rate" table).
Re-running refreshes the same auction. Prices and YTM are not imported - the Debenture
Auction tab computes them from the latest NEPSE close.
"""
from django.core.management.base import BaseCommand, CommandError

from core_analysis.services import debenture_auction as da


class Command(BaseCommand):
    help = "Import a debenture auction workbook (lots, fund budgets, planned bids)."

    def add_arguments(self, parser):
        parser.add_argument("path")
        parser.add_argument("--name", default="NEA Retirement Fund Debenture Auction")
        parser.add_argument("--keep-bids", action="store_true",
                            help="Keep the bid rates already stored instead of the workbook's.")

    def handle(self, *args, **opts):
        try:
            auc, data = da.import_workbook(opts["path"], opts["name"], replace_bids=not opts["keep_bids"])
        except Exception as e:
            raise CommandError(f"import failed: {e}")
        self.stdout.write(f"{auc.name}: {len(data['lots'])} debentures, {len(data['funds'])} funds "
                          f"(Rs {sum(f['budget'] for f in data['funds']):,.0f}), {len(data['bids'])} planned bids"
                          + (f", buy target {data['buy_target']}" if data["buy_target"] else ""))
        res = da.build(auc.id, source="auction")
        self.stdout.write(f"valued at {res['rate']:g}% ({res['benchmark']['label']})")
        for r in res["rows"]:
            self.stdout.write(f"  {r['symbol']:<11} {r['status']:<14} price {r['price'] or '-':>8}  "
                              f"YTM {r['ytm'] if r['ytm'] is not None else '-':>7}  "
                              f"fair {r['fair'] or '-':>8}  {r['valuation'] or '':<11} bid {r['bid_rate'] or '-'}")
        self.stdout.write(self.style.SUCCESS("done"))
