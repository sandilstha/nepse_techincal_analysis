"""Correct live_floorsheet_trades.trade_time for rows from the office feed.

The office feed stamps Nepal time with a "Z" suffix (14:56 NPT arrived as
"...T14:56:59Z"), and the parser read it as UTC, so every stored time was 5 h 45 min
late (a 14:56 trade showed as 20:41 NPT). Re-read each such row's time from ``raw`` as
Nepal time. Rows without a "Z" in raw are left alone.
"""
from datetime import datetime, timedelta, timezone

from django.db import migrations

NPT = timezone(timedelta(hours=5, minutes=45))


def fix_times(apps, schema_editor):
    Trade = apps.get_model("core_analysis", "LiveFloorsheetTrade")
    batch = []
    for t in Trade.objects.only("id", "trade_time", "raw").iterator(chunk_size=5000):
        raw = (t.raw or {}).get("trade_time")
        if not isinstance(raw, str) or not raw.strip().endswith("Z"):
            continue
        try:
            fixed = datetime.fromisoformat(raw.strip()[:-1]).replace(tzinfo=NPT)
        except ValueError:
            continue
        if t.trade_time != fixed:
            t.trade_time = fixed
            batch.append(t)
        if len(batch) >= 5000:
            Trade.objects.bulk_update(batch, ["trade_time"])
            batch = []
    if batch:
        Trade.objects.bulk_update(batch, ["trade_time"])


class Migration(migrations.Migration):
    dependencies = [("core_analysis", "0042_live_floorsheet_trades")]
    operations = [migrations.RunPython(fix_times, migrations.RunPython.noop)]
