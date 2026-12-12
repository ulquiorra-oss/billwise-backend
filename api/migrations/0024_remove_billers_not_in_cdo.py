"""
Remove the last billers that do not serve Cagayan de Oro households:
- PrimeWater: CDO is served by COWD (Cagayan de Oro City Water District).
- Autosweep and Easytrip RFID: toll expressways are in Luzon; CDO has none.
- Sky Cable / Sky Fiber: not offered as a CDO provider in the BillWise list.
Bills linked to one keep their name and amounts; only the biller link is cleared (on_delete=SET_NULL).
Developers with projects in CDO (Cebu Landmasters, Camella, Ayala Land, Filinvest) are marked Cagayan de Oro.
"""
from django.db import migrations

REMOVE = ['PrimeWater', 'Sky Cable / Sky Fiber', 'Autosweep RFID', 'Easytrip RFID']
MARK_CDO = ['Cebu Landmasters', 'Camella (Vista Land)', 'Ayala Land (Avida / Amaia / Alveo)', 'Filinvest Land']


def apply(apps, schema_editor):
    Biller = apps.get_model('api', 'Biller')
    Biller.objects.filter(name__in=REMOVE).delete()
    Biller.objects.filter(name__in=MARK_CDO).update(city='Cagayan de Oro')


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0023_remove_non_cdo_billers'),
    ]

    operations = [
        migrations.RunPython(apply, migrations.RunPython.noop),
    ]
