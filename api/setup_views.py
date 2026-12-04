"""
POST /api/setup/submit/

Receives everything the user entered in Setup 1-4 and saves it in ONE transaction:
household profile, earners, incomes, budget items and bill allocations.
If anything is invalid nothing is saved, so the user can fix it and resubmit.
"""
from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .models import Biller, BudgetAllocation, BudgetItem, Earner, Income, IncomeFrequency, ItemCategory
from .payday import CANONICAL, ScheduleError, frequency_kind, next_payday, parse_schedule
from .dependents import parse_dependents, children_and_seniors, save_dependents
from .serializers import HouseholdSerializer

DAYS_PER_MONTH = 30  # a daily cost counts as 30 days when converted to a monthly amount

# Housing is only about rent. The older values are still accepted so existing households keep working.
HOUSING_TYPES = {'Renting', 'Not renting', 'Own House', 'With Relatives'}
MAX_AMOUNT = Decimal('100000000')  # DecimalField(max_digits=10, decimal_places=2)


class SetupError(Exception):
    """Raised for invalid input; the message is returned to the app."""


# ---------------------------------------------------------------- validation helpers

def _num(value, field, minimum=0):
    try:
        n = Decimal(str(value).replace(',', ''))
    except (InvalidOperation, TypeError, ValueError):
        raise SetupError(f'{field} must be a number')
    if not n.is_finite() or n < minimum or n >= MAX_AMOUNT:
        raise SetupError(f'{field} is out of range')
    return n.quantize(Decimal('0.01'))


def _int(value, field, minimum=0, maximum=None):
    try:
        n = int(str(value))
    except (TypeError, ValueError):
        raise SetupError(f'{field} must be a whole number')
    if n < minimum or (maximum is not None and n > maximum):
        raise SetupError(f'{field} is out of range')
    return n


def _date(value, field):
    try:
        return datetime.strptime(str(value), '%Y-%m-%d').date()
    except ValueError:
        raise SetupError(f'{field} must be a date in YYYY-MM-DD format')


def _due_in_month(year, month, day):
    return date(year, month, min(day, monthrange(year, month)[1]))


def _next_due_date(day, today):
    """Next occurrence of `day` (today counts)."""
    this_month = _due_in_month(today.year, today.month, day)
    if this_month >= today:
        return this_month
    year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    return _due_in_month(year, month, day)


def _period_for(due):
    if due.day <= 15:
        return '1st Half', date(due.year, due.month, 1), date(due.year, due.month, 15)
    return '2nd Half', date(due.year, due.month, 16), _due_in_month(due.year, due.month, 31)


# ---------------------------------------------------------------- parsing

def _parse_earners(items):
    if not items:
        raise SetupError('Add at least one earner')
    earners = []
    for i, e in enumerate(items, 1):
        first = str(e.get('first_name') or '').strip()
        last = str(e.get('last_name') or '').strip()
        if not first or not last:
            raise SetupError(f'Earner {i}: first and last name are required')

        parts = str(e.get('range_amount') or '').split('-')
        if len(parts) != 2:
            raise SetupError(f'Earner {i}: choose an income range')
        lo, hi = _num(parts[0], f'Earner {i} income'), _num(parts[1], f'Earner {i} income')
        if lo > hi:
            raise SetupError(f'Earner {i}: income range is invalid')

        frequency = str(e.get('frequency') or '').strip()
        if not frequency:
            raise SetupError(f'Earner {i}: choose how often you are paid')
        kind = frequency_kind(frequency)
        try:
            weekday, day1, day2 = parse_schedule(kind, e, f'Earner {i}')
        except ScheduleError as exc:
            raise SetupError(str(exc))

        earners.append({
            'first': first,
            'last': last,
            'range': f'{lo}-{hi}',
            'frequency': CANONICAL[kind],
            'weekday': weekday,
            'day1': day1,
            'day2': day2,
            'payday': next_payday(kind, weekday, day1, day2),
        })
    return earners


def _parse_bills(items):
    if not items:
        raise SetupError('Add at least one bill')
    bills = []
    for i, b in enumerate(items, 1):
        name = str(b.get('item_desc') or '').strip()
        if not name:
            raise SetupError(f'Bill {i}: name is required')

        lo = _num(b.get('min_amount'), f'{name} minimum')
        hi = _num(b.get('max_amount'), f'{name} maximum')
        if lo > hi:
            raise SetupError(f"{name}: the minimum can't be higher than the maximum")

        is_daily = bool(b.get('is_daily'))
        if is_daily:
            # entered per day; stored as a monthly equivalent so every total in the app stays consistent
            lo, hi = lo * DAYS_PER_MONTH, hi * DAYS_PER_MONTH

        due_date = _date(b['due_date'], f'{name} due date') if b.get('due_date') else None
        amount = _num(b['amount'], f'{name} amount') if b.get('amount') not in (None, '') else None

        reminder = None
        if b.get('reminder_day') not in (None, ''):
            reminder = _int(b.get('reminder_day'), f'{name} reminder day', 1, 31)

        # Enrollment doesn't ask for a due date. A scanned bill brings one; otherwise the reminder day
        # is used as the bill's day of the month (daily costs have no day, so they use the 1st).
        if due_date:
            due_day = due_date.day
        elif b.get('due_day') not in (None, ''):
            due_day = _int(b.get('due_day'), f'{name} due day', 1, 31)
        elif reminder is not None:
            due_day = reminder
        elif is_daily:
            due_day = 1
        else:
            raise SetupError(f'{name}: choose which day of the month to be reminded')

        # The biller supplies the grace period and penalty rule; the user is never asked.
        biller = None
        if b.get('biller_id') not in (None, ''):
            biller = Biller.objects.filter(biller_id=_int(b.get('biller_id'), f'{name} biller', 1)).first()
        if biller is not None:
            grace, penalty = biller.grace_period_days, biller.has_penalty
        else:
            grace = _int(b.get('grace_period_days', 0), f'{name} grace period', 0, 365)
            penalty = bool(b.get('penalty_classification'))

        bills.append({
            'name': name[:255],
            'category': str(b.get('category') or 'Others').strip() or 'Others',
            'due_day': due_day,
            'due_date': due_date,
            'grace': grace,
            'penalty': penalty,
            'biller': biller,
            'reminder': reminder,
            'is_daily': is_daily,
            'amount': amount,
            'min': lo,
            'max': hi,
        })
    return bills


# ---------------------------------------------------------------- endpoint

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def submit_setup(request):
    household = request.user

    if household.setup_completed:
        return Response({'error': 'Setup has already been completed.'}, status=status.HTTP_409_CONFLICT)

    data = request.data
    try:
        hh = data.get('household') or {}
        children = _int(hh.get('no_of_children'), 'Number of children', 0)
        seniors = _int(hh.get('no_of_seniors'), 'Number of senior citizens', 0)

        # The app also sends who the dependents are. When it does, that list is the truth.
        dep_list = parse_dependents(data)
        if dep_list is not None:
            children, seniors = children_and_seniors(dep_list)

        housing = hh.get('housing_type')
        if housing not in HOUSING_TYPES:
            raise SetupError('Choose a housing type')

        earners = _parse_earners(data.get('earners'))
        bills = _parse_bills(data.get('bills'))
        daily_food = _num(data.get('daily_food'), 'Daily food expenses')
        daily_transport = _num(data.get('daily_transport'), 'Daily transportation')
    except SetupError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    today = timezone.localdate()

    with transaction.atomic():
        # setup_completed is still False, so any earners/incomes/bills that exist
        # are leftovers from testing. Start clean (cascades to income + bills).
        Earner.objects.filter(household=household).delete()
        BudgetItem.objects.filter(household=household).delete()

        # total members is derived: every earner + every dependent
        household.no_of_earners = len(earners)
        household.no_of_children = children
        household.no_of_seniors = seniors
        household.no_of_dependents = children + seniors
        household.total_members = len(earners) + children + seniors
        household.housing_type = housing
        household.daily_food_expense_min = daily_food
        household.daily_food_expense_max = daily_food
        household.daily_transport_expense_min = daily_transport
        household.daily_transport_expense_max = daily_transport
        household.setup_completed = True
        household.save()
        save_dependents(household, dep_list)

        incomes = []
        for e in earners:
            earner = Earner.objects.create(
                household=household, earner_fname=e['first'], earner_lname=e['last']
            )
            frequency = (
                IncomeFrequency.objects.filter(frequency_desc__iexact=e['frequency']).first()
                or IncomeFrequency.objects.create(frequency_desc=e['frequency'])
            )
            incomes.append(Income.objects.create(
                earner=earner,
                income_frequency=frequency,
                range_amount=e['range'],
                income_startdate=today,
                next_payday=e['payday'],
                payday_weekday=e['weekday'],
                payday_day_1=e['day1'],
                payday_day_2=e['day2'],
            ))

        # Every allocation needs an Income; bills are attached to the first earner's income.
        # Risk assessment sums all incomes for the household, so this doesn't change the result.
        income = incomes[0]

        for b in bills:
            category = (
                ItemCategory.objects.filter(category_desc__iexact=b['category']).first()
                or ItemCategory.objects.create(category_desc=b['category'])
            )
            item = BudgetItem.objects.create(
                household=household,
                category=category,
                item_desc=b['name'],
                due_day=b['due_day'],
                grace_period_days=b['grace'],
                penalty_classification=b['penalty'],
                biller=b['biller'],
                reminder_day=b['reminder'],
                is_daily=b['is_daily'],
            )
            due = b['due_date'] or _next_due_date(b['due_day'], today)
            period_half, start, end = _period_for(due)

            BudgetAllocation.objects.create(
                income=income,
                item=item,
                amount=b['amount'],
                actual_due_date=due,
                budget_amount_range=f"{b['min']}-{b['max']}",
                budget_start_date=start,
                budget_end_date=end,
                period_half=period_half,
                is_confirmed=True,
            )

    return Response(
        {'message': 'Setup saved.', 'household': HouseholdSerializer(household).data},
        status=status.HTTP_201_CREATED,
    )