"""
Rename the bill categories to the GCash-style names the app now shows.

Each old name maps to a new one in the same rule group (Essential / Important / Discretionary),
so no bill's priority changes:
  Rent -> Real Estate, Loan -> Loans, Internet and Subscription -> Cable/Internet,
  Phone -> Telecoms, Other / Shopping / Entertainment / Groceries -> Others.
Electricity, Water and Insurance keep their names.
"""
from django.db import migrations

RENAMES = {
    'Rent': 'Real Estate',
    'Loan': 'Loans',
    'Internet': 'Cable/Internet',
    'Subscription': 'Cable/Internet',
    'Phone': 'Telecoms',
    'Other': 'Others',
    'Shopping': 'Others',
    'Entertainment': 'Others',
    'Groceries': 'Others',
}


def rename(apps, schema_editor):
    ItemCategory = apps.get_model('api', 'ItemCategory')
    BudgetItem = apps.get_model('api', 'BudgetItem')
    Biller = apps.get_model('api', 'Biller')

    for old, new in RENAMES.items():
        # Bills: move every item from the old category to the new one (created once, then reused).
        for cat in ItemCategory.objects.filter(category_desc__iexact=old):
            target = ItemCategory.objects.filter(category_desc__iexact=new).first()
            if target is None:
                cat.category_desc = new
                cat.save(update_fields=['category_desc'])
            else:
                BudgetItem.objects.filter(category=cat).update(category=target)
                cat.delete()
        # Billers keep their category as text.
        Biller.objects.filter(category__iexact=old).update(category=new)


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0021_backfill_budgetitem_household'),
    ]

    operations = [
        migrations.RunPython(rename, migrations.RunPython.noop),
    ]
