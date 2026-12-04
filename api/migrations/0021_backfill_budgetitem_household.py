"""
Bills added after setup (Add a biller / Scan) were saved without a household.
Fill it in from the bill's allocation: allocation -> income -> earner -> household.
"""
from django.db import migrations


def backfill(apps, schema_editor):
    BudgetItem = apps.get_model('api', 'BudgetItem')
    BudgetAllocation = apps.get_model('api', 'BudgetAllocation')
    for item in BudgetItem.objects.filter(household__isnull=True):
        alloc = (
            BudgetAllocation.objects.filter(item=item)
            .select_related('income__earner')
            .first()
        )
        if alloc is not None:
            item.household_id = alloc.income.earner.household_id
            item.save(update_fields=['household'])


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0020_budgetitem_household'),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]