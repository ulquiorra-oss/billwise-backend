"""
BillWise covers Cagayan de Oro households only, so billers that operate only in other cities
(Meralco, Maynilad, Manila Water, VECO, Davao Light, Metro Manila developers, schools and hospitals)
are removed. Bills that were linked to one keep their name and amounts; the link is cleared
(Bill.biller uses on_delete=SET_NULL), so they fall back to the default rules.
"""
from django.db import migrations

NON_CDO_CITIES = ['Metro Manila', 'Cebu', 'Davao']


def remove(apps, schema_editor):
    Biller = apps.get_model('api', 'Biller')
    Biller.objects.filter(city__in=NON_CDO_CITIES).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0022_rename_bill_categories'),
    ]

    operations = [
        migrations.RunPython(remove, migrations.RunPython.noop),
    ]
