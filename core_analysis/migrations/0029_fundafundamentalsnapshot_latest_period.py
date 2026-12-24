from django.db import connection, migrations, models


def backfill(apps, schema_editor):
    """Fill the new field from the statements already saved.

    Raw SQL because FinancialStatement is an unmanaged mapping of a table the
    test database doesn't have, hence the existence check.
    """
    if "fundamentals_financialstatdbs" not in connection.introspection.table_names():
        return
    Snap = apps.get_model("core_analysis", "FundaFundamentalSnapshot")
    with connection.cursor() as cur:
        cur.execute(
            "SELECT ticker, fiscal_year_ad, MAX(quarter) "
            "FROM fundamentals_financialstatdbs "
            "GROUP BY ticker, fiscal_year_ad"
        )
        newest = {}
        for ticker, fy, quarter in cur.fetchall():
            if ticker not in newest or fy > newest[ticker][0]:
                newest[ticker] = (fy, quarter)
    for snap in Snap.objects.only("id", "symbol"):
        held = newest.get(snap.symbol)
        if held:
            Snap.objects.filter(pk=snap.pk).update(latest_period=f"{held[0]} Q{held[1]}")


class Migration(migrations.Migration):

    dependencies = [
        ("core_analysis", "0028_marketdepthsnapshot"),
    ]

    operations = [
        migrations.AddField(
            model_name="fundafundamentalsnapshot",
            name="latest_period",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=20,
                help_text="Newest quarter saved to FinancialStatement, any statement",
            ),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
