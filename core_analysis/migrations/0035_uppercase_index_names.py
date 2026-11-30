"""Store every index name in capitals ("NEPSE INDEX"), the form sync_nepse_data writes.

Rows synced before June 2026 kept the feed's mixed case ("NEPSE Index"), so one index had two
spellings. MySQL's case-insensitive collation hid it from queries, but anything reading the raw
names (pandas groupby, exports, dict keys) saw each index split in two. 62,828 rows on the
original PC; no (date, index) duplicates exist, so this is a pure rename.
"""
from django.db import migrations


def uppercase_names(apps, schema_editor):
    NepseMarketIndex = apps.get_model("core_analysis", "NepseMarketIndex")
    names = set(NepseMarketIndex.objects.values_list("sector_name", flat=True).distinct())
    # distinct() under a case-insensitive collation may return one spelling per group,
    # so update by upper-cased key with a case-sensitive filter where the backend allows.
    table = NepseMarketIndex._meta.db_table
    if schema_editor.connection.vendor == "mysql":
        with schema_editor.connection.cursor() as cur:
            cur.execute(f"UPDATE {table} SET sector_name = UPPER(sector_name) "
                        f"WHERE BINARY sector_name <> UPPER(sector_name)")
    else:
        for n in names:
            if n and n != n.upper():
                NepseMarketIndex.objects.filter(sector_name=n).update(sector_name=n.upper())


class Migration(migrations.Migration):

    dependencies = [
        ("core_analysis", "0034_company_profile_details"),
    ]

    operations = [
        migrations.RunPython(uppercase_names, migrations.RunPython.noop),
    ]
