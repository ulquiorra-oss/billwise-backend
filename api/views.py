from decimal import Decimal
import logging

from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes, parser_classes, throttle_classes
from rest_framework.throttling import UserRateThrottle
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework import status

from .ocr import scan_bill_image
from .risk import assess_financial_risk, compute_days_until_next_payday, _parse_range
from .payday import income_next_payday, current_period_end
from .biller_views import biller_json, detect_biller

from .models import (
    Household,
    Earner,
    Income,
    IncomeFrequency,
    ItemCategory,
    BudgetItem,
    BudgetAllocation,
)

from .serializers import (
    HouseholdSerializer,
    EarnerSerializer,
    IncomeSerializer,
    IncomeFrequencySerializer,
    ItemCategorySerializer,
    BudgetItemSerializer,
    BudgetAllocationSerializer,
)

logger = logging.getLogger(__name__)

# ============================================================
# SMALL HELPERS
# ============================================================

class ScanRateThrottle(UserRateThrottle):
    """Each logged-in household may scan at most 30 files a day (protects the Claude credit)."""
    scope = 'scan'
    rate = '30/day'


def _owns_item(household, item_id):
    """True when item_id is a BudgetItem that belongs to this household."""
    try:
        return BudgetItem.objects.filter(pk=item_id, household=household).exists()
    except (TypeError, ValueError):
        return False


def _valid_range(value):
    """True when value can be read as an income / bill amount (e.g. 15000 or 12000-18000)."""
    try:
        _parse_range(value)
        return True
    except Exception:
        return False


# ============================================================
# HOUSEHOLD ENDPOINTS
# ============================================================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_household(request):
    """Get the current logged-in household's profile."""
    household = request.user
    serializer = HouseholdSerializer(household)
    return Response(serializer.data, status=status.HTTP_200_OK)


@api_view(['PUT', 'PATCH'])
@permission_classes([IsAuthenticated])
def update_household(request):
    """Update the current household's profile."""
    household = request.user
    partial = request.method == 'PATCH'
    serializer = HouseholdSerializer(household, data=request.data, partial=partial)

    if serializer.is_valid():
        serializer.save()
        return Response({
            'message': 'Household updated successfully',
            'household': serializer.data
        }, status=status.HTTP_200_OK)

    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ============================================================
# EARNER ENDPOINTS
# ============================================================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def list_earners(request):
    household = request.user
    earners = Earner.objects.filter(household=household)
    serializer = EarnerSerializer(earners, many=True)

    return Response({
        'count': earners.count(),
        'earners': serializer.data
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_earner(request):
    household = request.user
    earner_fname = request.data.get('earner_fname')
    earner_lname = request.data.get('earner_lname')

    if not earner_fname or not earner_lname:
        return Response(
            {'error': 'earner_fname and earner_lname are required'},
            status=status.HTTP_400_BAD_REQUEST
        )

    earner = Earner.objects.create(
        household=household,
        earner_fname=earner_fname,
        earner_lname=earner_lname,
    )

    serializer = EarnerSerializer(earner)

    return Response({
        'message': 'Earner created successfully',
        'earner': serializer.data
    }, status=status.HTTP_201_CREATED)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_earner(request, earner_id):
    household = request.user

    try:
        earner = Earner.objects.get(earner_id=earner_id, household=household)
    except Earner.DoesNotExist:
        return Response(
            {'error': 'Earner not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    serializer = EarnerSerializer(earner)
    return Response(serializer.data, status=status.HTTP_200_OK)


@api_view(['PUT', 'PATCH'])
@permission_classes([IsAuthenticated])
def update_earner(request, earner_id):
    household = request.user

    try:
        earner = Earner.objects.get(earner_id=earner_id, household=household)
    except Earner.DoesNotExist:
        return Response(
            {'error': 'Earner not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    partial = request.method == 'PATCH'
    serializer = EarnerSerializer(earner, data=request.data, partial=partial)

    if serializer.is_valid():
        serializer.save()
        return Response({
            'message': 'Earner updated successfully',
            'earner': serializer.data
        }, status=status.HTTP_200_OK)

    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def delete_earner(request, earner_id):
    household = request.user

    try:
        earner = Earner.objects.get(earner_id=earner_id, household=household)
    except Earner.DoesNotExist:
        return Response(
            {'error': 'Earner not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    earner.delete()

    return Response(
        {'message': 'Earner deleted successfully'},
        status=status.HTTP_200_OK
    )


# ============================================================
# INCOME FREQUENCY ENDPOINTS
# ============================================================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def list_income_frequencies(request):
    frequencies = IncomeFrequency.objects.all().order_by('frequency_id')
    serializer = IncomeFrequencySerializer(frequencies, many=True)

    return Response({
        'count': frequencies.count(),
        'frequencies': serializer.data
    }, status=status.HTTP_200_OK)


# ============================================================
# INCOME ENDPOINTS
# ============================================================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def list_income(request):
    household = request.user

    incomes = Income.objects.filter(
        earner__household=household
    ).select_related(
        'earner',
        'income_frequency'
    ).order_by('-income_startdate')

    serializer = IncomeSerializer(incomes, many=True)

    return Response({
        'count': incomes.count(),
        'incomes': serializer.data
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_income(request):
    household = request.user
    data = request.data

    required = [
        'earner',
        'income_frequency',
        'range_amount',
        'income_startdate',
        'next_payday'
    ]

    for field in required:
        if data.get(field) in (None, ''):
            return Response(
                {'error': f'{field} is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

    try:
        earner = Earner.objects.get(earner_id=data['earner'], household=household)
    except (Earner.DoesNotExist, ValueError, TypeError):
        return Response(
            {'error': 'Earner not found in your household'},
            status=status.HTTP_404_NOT_FOUND
        )

    try:
        frequency = IncomeFrequency.objects.get(frequency_id=data['income_frequency'])
    except (IncomeFrequency.DoesNotExist, ValueError, TypeError):
        return Response(
            {'error': 'Invalid income_frequency'},
            status=status.HTTP_400_BAD_REQUEST
        )

    if not _valid_range(data['range_amount']):
        return Response(
            {'error': 'range_amount is not a valid amount'},
            status=status.HTTP_400_BAD_REQUEST
        )

    # The serializer checks the dates and lengths, so bad input gives a 400 instead of a 500.
    serializer = IncomeSerializer(data={
        'earner': earner.earner_id,
        'income_frequency': frequency.frequency_id,
        'range_amount': data['range_amount'],
        'income_startdate': data['income_startdate'],
        'next_payday': data['next_payday'],
    })

    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    income = serializer.save()

    return Response({
        'message': 'Income created successfully',
        'income': IncomeSerializer(income).data
    }, status=status.HTTP_201_CREATED)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_income(request, income_id):
    household = request.user

    try:
        income = Income.objects.select_related(
            'earner', 'income_frequency'
        ).get(
            income_id=income_id,
            earner__household=household
        )
    except Income.DoesNotExist:
        return Response(
            {'error': 'Income not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    serializer = IncomeSerializer(income)
    return Response(serializer.data, status=status.HTTP_200_OK)


@api_view(['PUT', 'PATCH'])
@permission_classes([IsAuthenticated])
def update_income(request, income_id):
    household = request.user

    try:
        income = Income.objects.get(income_id=income_id, earner__household=household)
    except Income.DoesNotExist:
        return Response(
            {'error': 'Income not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    data = request.data

    if 'earner' in data:
        try:
            new_earner = Earner.objects.get(earner_id=data['earner'], household=household)
            income.earner = new_earner
        except (Earner.DoesNotExist, ValueError, TypeError):
            return Response(
                {'error': 'Earner not found in your household'},
                status=status.HTTP_404_NOT_FOUND
            )

    if 'income_frequency' in data:
        try:
            new_freq = IncomeFrequency.objects.get(frequency_id=data['income_frequency'])
            income.income_frequency = new_freq
        except (IncomeFrequency.DoesNotExist, ValueError, TypeError):
            return Response(
                {'error': 'Invalid income_frequency'},
                status=status.HTTP_400_BAD_REQUEST
            )

    if 'range_amount' in data and not _valid_range(data['range_amount']):
        return Response(
            {'error': 'range_amount is not a valid amount'},
            status=status.HTTP_400_BAD_REQUEST
        )

    payload = {
        f: data[f]
        for f in ['range_amount', 'income_startdate', 'next_payday']
        if f in data
    }
    serializer = IncomeSerializer(income, data=payload, partial=True)

    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    income = serializer.save()

    return Response({
        'message': 'Income updated successfully',
        'income': IncomeSerializer(income).data
    }, status=status.HTTP_200_OK)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def delete_income(request, income_id):
    household = request.user

    try:
        income = Income.objects.get(income_id=income_id, earner__household=household)
    except Income.DoesNotExist:
        return Response(
            {'error': 'Income not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    income.delete()

    return Response(
        {'message': 'Income deleted successfully'},
        status=status.HTTP_200_OK
    )


# ============================================================
# CATEGORY ENDPOINTS
# ============================================================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def list_categories(request):
    categories = ItemCategory.objects.all().order_by('category_id')
    serializer = ItemCategorySerializer(categories, many=True)

    return Response({
        'count': categories.count(),
        'categories': serializer.data
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_category(request):
    serializer = ItemCategorySerializer(data=request.data)

    if serializer.is_valid():
        category = serializer.save()

        return Response({
            'message': 'Category created successfully',
            'category': ItemCategorySerializer(category).data
        }, status=status.HTTP_201_CREATED)

    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ============================================================
# BUDGET ITEM ENDPOINTS
# ============================================================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def list_budget_items(request):
    budget_items = BudgetItem.objects.filter(
        household=request.user
    ).select_related('category').order_by('item_id')
    serializer = BudgetItemSerializer(budget_items, many=True)

    return Response({
        'count': budget_items.count(),
        'budget_items': serializer.data
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_budget_item(request):
    serializer = BudgetItemSerializer(data=request.data)

    if serializer.is_valid():
        budget_item = serializer.save(household=request.user)

        return Response({
            'message': 'Budget item created successfully',
            'budget_item': BudgetItemSerializer(budget_item).data
        }, status=status.HTTP_201_CREATED)

    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['PUT'])
@permission_classes([IsAuthenticated])
def update_budget_item(request, item_id):
    try:
        budget_item = BudgetItem.objects.get(item_id=item_id, household=request.user)
    except BudgetItem.DoesNotExist:
        return Response(
            {'error': 'Budget item not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    serializer = BudgetItemSerializer(budget_item, data=request.data)

    if serializer.is_valid():
        budget_item = serializer.save()

        return Response({
            'message': 'Budget item updated successfully',
            'budget_item': BudgetItemSerializer(budget_item).data
        }, status=status.HTTP_200_OK)

    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def delete_budget_item(request, item_id):
    try:
        budget_item = BudgetItem.objects.get(item_id=item_id, household=request.user)
    except BudgetItem.DoesNotExist:
        return Response(
            {'error': 'Budget item not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    budget_item.delete()

    return Response(
        {'message': 'Budget item deleted successfully'},
        status=status.HTTP_200_OK
    )


# ============================================================
# BILLS / BUDGET ALLOCATIONS
# ============================================================

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_bill(request):
    household = request.user

    try:
        income = Income.objects.get(
            income_id=request.data.get('income'),
            earner__household=household
        )
    except Income.DoesNotExist:
        return Response(
            {'error': 'Income not found for this household.'},
            status=status.HTTP_404_NOT_FOUND
        )

    if not _owns_item(household, request.data.get('item')):
        return Response(
            {'error': 'Item not found for this household.'},
            status=status.HTTP_404_NOT_FOUND
        )

    data = request.data.copy()
    data['income'] = income.income_id

    serializer = BudgetAllocationSerializer(data=data)

    if serializer.is_valid():
        bill = serializer.save()

        return Response(
            BudgetAllocationSerializer(bill).data,
            status=status.HTTP_201_CREATED
        )

    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def list_bills(request):
    household = request.user
    refresh_priorities(household)

    bills = BudgetAllocation.objects.filter(
        income__earner__household=household
    ).select_related(
        'income',
        'item',
        'item__category'
    )

    serializer = BudgetAllocationSerializer(bills, many=True)

    return Response(serializer.data, status=status.HTTP_200_OK)


@api_view(['GET', 'DELETE'])
@permission_classes([IsAuthenticated])
def bill_detail(request, allocation_id):
    household = request.user

    try:
        bill = BudgetAllocation.objects.select_related(
            'income',
            'item',
            'item__category'
        ).get(
            budget_allocation_id=allocation_id,
            income__earner__household=household
        )
    except BudgetAllocation.DoesNotExist:
        return Response(
            {'error': 'Bill not found.'},
            status=status.HTTP_404_NOT_FOUND
        )

    if request.method == 'GET':
        refresh_priorities(household)
        bill.refresh_from_db()
        serializer = BudgetAllocationSerializer(bill)
        return Response(serializer.data, status=status.HTTP_200_OK)

    bill.delete()

    return Response(
        {'message': 'Bill deleted successfully.'},
        status=status.HTTP_200_OK
    )


@api_view(['PUT'])
@permission_classes([IsAuthenticated])
def confirm_bill(request, allocation_id):
    household = request.user

    try:
        bill = BudgetAllocation.objects.get(
            budget_allocation_id=allocation_id,
            income__earner__household=household
        )
    except BudgetAllocation.DoesNotExist:
        return Response(
            {'error': 'Bill not found.'},
            status=status.HTTP_404_NOT_FOUND
        )

    data = request.data.copy()
    data['is_confirmed'] = True

    # A bill may not be moved to another household's income or item.
    data.pop('income', None)
    if 'item' in data and not _owns_item(household, data.get('item')):
        return Response(
            {'error': 'Item not found for this household.'},
            status=status.HTTP_404_NOT_FOUND
        )

    serializer = BudgetAllocationSerializer(bill, data=data, partial=True)

    if serializer.is_valid():
        bill = serializer.save()

        return Response(
            BudgetAllocationSerializer(bill).data,
            status=status.HTTP_200_OK
        )

    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ============================================================
# BILL PRIORITIZATION / RULE ENGINE
# ============================================================

def household_period_end(household, today=None):
    """End of the household's current pay period (its next payday after today), or None."""
    incomes = Income.objects.filter(earner__household=household).select_related('income_frequency')
    return current_period_end(incomes, today or timezone.localdate())


def _bill_period_end(bill):
    """Current pay period end for a saved bill, found through its income's household."""
    try:
        household = bill.income.earner.household
    except Exception:
        return None
    return household_period_end(household)


def refresh_priorities(household):
    """
    Re-run the rules on the household's unpaid bills and save any that changed.

    Two rules depend on today's date: Rule 2 (is the due date inside the current pay period?)
    and the Overdue exception. A bill classified last week can be out of date today, so this
    runs before anything reads priority_level (risk, recommendations, notifications, bill lists).
    """
    period_end = household_period_end(household)
    bills = BudgetAllocation.objects.filter(
        income__earner__household=household,
        is_confirmed=True,
        is_paid=False,
    ).select_related('item', 'item__category')
    for bill in bills:
        priority, classification, rule_id, _reason = classify_bill(bill, period_end=period_end)
        if (priority, classification, rule_id) != (
            bill.priority_level, bill.budget_classification, bill.rule_applied
        ):
            bill.priority_level = priority
            bill.budget_classification = classification
            bill.rule_applied = rule_id
            bill.save(update_fields=['priority_level', 'budget_classification', 'rule_applied'])


_NOT_GIVEN = object()


def classify_bill(bill, period_end=_NOT_GIVEN):
    """
    Classifies a bill based on Chapter III rules (Section 3.1.2.2),
    extended to cover combinations the original rules did not address
    so that every confirmed bill receives a classification.

    Chapter III rules:
        Rule 1: Essential + Penalty + Grace = 0    -> High / Non-deferrable
        Rule 2: Essential + Penalty + Grace > 0    -> High / Non-deferrable
        Rule 3: Important + Penalty + Grace > 0    -> Medium / Deferrable
        Rule 4a: Discretionary + No penalty        -> Low / Deferrable
        Rule 4b: Discretionary + Penalty           -> Medium / Deferrable

    Extensions (same principle, fill the gaps):
        Extension A: Essential + Penalty + Grace > 0 but outside period -> Medium / Deferrable
        Extension B: Essential + No penalty                              -> Medium / Deferrable
        Extension C: Important + Penalty + Grace = 0                     -> Medium / Deferrable
        Extension D: Important + No penalty                              -> Low / Deferrable

    The current pay period runs from today up to, but not including, the household's next payday
    (see payday.current_period_end). period_end is that payday; when it is not given it is looked
    up through the bill's income. If the household has no payday schedule, the bill's own
    half-month period is used instead.

    Returns:
        tuple: (priority_level, budget_classification, rule_id, reason)
    """
    item_desc = (bill.item.item_desc or '').lower() if bill.item else ''
    category_desc = (
        bill.item.category.category_desc or ''
    ).lower() if bill.item and bill.item.category else ''

    # ---- Category group detection ----
    # The app's categories (GCash-style) are on the first line of each group; the older names after them
    # still work, so bills saved before the rename keep their classification.
    essential_categories = {
        'electricity', 'water', 'real estate', 'loans', 'credit cards',
        'utilities', 'housing', 'gas', 'rent', 'loan',
    }
    # Insurance: a late payment brings a penalty or a lapse in coverage, but no service is cut off,
    # which is the paper's definition of an important but non-essential bill.
    important_categories = {
        'cable/internet', 'telecoms', 'insurance', 'healthcare', 'schools', 'transportation',
        'communication', 'education', 'internet', 'subscription', 'phone', 'mobile', 'cable',
    }
    discretionary_categories = {
        'others',
        'food', 'personal', 'other', 'groceries', 'grocery', 'shopping', 'entertainment',
    }

    if category_desc in essential_categories:
        bill_type = 'essential'
    elif category_desc in important_categories:
        bill_type = 'important'
    elif category_desc in discretionary_categories:
        bill_type = 'discretionary'
    elif any(kw in item_desc for kw in ['electricity', 'water', 'rent', 'loan', 'gas', 'credit card', 'amortization']):
        bill_type = 'essential'
    elif any(kw in item_desc for kw in ['internet', 'subscription', 'subscribe',
                                        'wifi', 'cable', 'phone', 'mobile', 'insurance',
                                        'tuition', 'school', 'hospital', 'medical', 'school service']):
        bill_type = 'important'
    elif any(kw in item_desc for kw in ['groceries', 'grocery',
                                        'shopping', 'entertainment']):
        bill_type = 'discretionary'
    else:
        return (
            'Medium', 'Deferrable', 'Fallback',
            'Category could not be determined. Conservative default applied.'
        )

    penalty = bill.item.penalty_classification
    grace = bill.item.grace_period_days
    due_date = bill.actual_due_date
    # Rule 2: does the due date fall within the CURRENT pay period (today up to the next payday)?
    if period_end is _NOT_GIVEN:
        period_end = _bill_period_end(bill)
    if period_end is not None:
        in_period = due_date is not None and due_date < period_end
    else:
        # no payday schedule yet: fall back to the bill's own half-month period
        in_period = (
            due_date is not None
            and bill.budget_start_date is not None
            and bill.budget_end_date is not None
            and bill.budget_start_date <= due_date <= bill.budget_end_date
        )

    # Overdue exception: an essential bill that is already past its due date and unpaid is urgent
    # no matter which pay period it falls in or how long its grace period was.
    if (
        bill_type == 'essential'
        and due_date is not None
        and due_date < timezone.localdate()
        and not getattr(bill, 'is_paid', False)
    ):
        return (
            'High', 'Non-deferrable', 'Overdue',
            'This essential bill is already past its due date. '
            'Pay it as soon as possible to avoid penalties or disconnection.'
        )

    # ==========================================================
    # ESSENTIAL CATEGORY
    # ==========================================================

    if bill_type == 'essential' and penalty is True and grace == 0:
        return (
            'High', 'Non-deferrable', 'Rule 1',
            'Essential bill with a late penalty and no grace period. '
            'Must be settled within the current pay period.'
        )

    if bill_type == 'essential' and penalty is True and grace > 0 and in_period:
        return (
            'High', 'Non-deferrable', 'Rule 2',
            f'Essential bill with a {grace}-day grace period. '
            f'The grace period only delays the penalty — it does not remove it.'
        )

    if bill_type == 'essential' and penalty is True and grace > 0 and not in_period:
        return (
            'Medium', 'Deferrable', 'Rule 2 (out of period)',
            'Essential bill due outside the current pay period — '
            'defer to the period when it is actually due.'
        )

    if bill_type == 'essential' and penalty is False:
        return (
            'Medium', 'Deferrable', 'Rule 2 extension (no penalty)',
            'Essential service without a late penalty — '
            'deferrable only if budget requires it.'
        )

    # ==========================================================
    # IMPORTANT (NON-ESSENTIAL) CATEGORY
    # ==========================================================

    if bill_type == 'important' and penalty is True and grace > 0:
        return (
            'Medium', 'Deferrable', 'Rule 3',
            f'Non-essential but penalized. Has a {grace}-day grace period — '
            f'safe to defer when budget is tight.'
        )

    if bill_type == 'important' and penalty is True and grace == 0:
        return (
            'Medium', 'Deferrable', 'Rule 3 (no grace)',
            'Non-essential service with a late penalty and no grace period. '
            'Deferrable if budget is tight.'
        )

    if bill_type == 'important' and penalty is False:
        return (
            'Low', 'Deferrable', 'Rule 3 (no penalty)',
            'Non-essential service with no late penalty — freely deferrable.'
        )

    # ==========================================================
    # DISCRETIONARY CATEGORY
    # ==========================================================

    if bill_type == 'discretionary' and penalty is False:
        return (
            'Low', 'Deferrable', 'Rule 4a',
            'Discretionary expense with no penalty — freely deferrable to any future period.'
        )

    if bill_type == 'discretionary' and penalty is True:
        return (
            'Medium', 'Deferrable', 'Rule 4b',
            f'Discretionary but penalized. Has a {grace}-day grace period — '
            f'settle soon to avoid charges.'
        )

    return (
        'Medium', 'Deferrable', 'Fallback',
        'No specific rule matched. Conservative default applied.'
    )


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def prioritize_bills(request):
    household = request.user

    bills = BudgetAllocation.objects.filter(
        income__earner__household=household,
        is_confirmed=True
    ).select_related(
        'income',
        'item',
        'item__category'
    )

    prioritized_count = 0
    unclassified_count = 0
    period_end = household_period_end(household)

    for bill in bills:
        priority, classification, rule_id, reason = classify_bill(bill, period_end=period_end)

        bill.priority_level = priority
        bill.budget_classification = classification
        bill.rule_applied = rule_id

        bill.save(
            update_fields=[
                'priority_level',
                'budget_classification',
                'rule_applied'
            ]
        )

        if priority is not None:
            prioritized_count += 1
        else:
            unclassified_count += 1

    return Response({
        'message': 'Bill prioritization completed.',
        'prioritized_count': prioritized_count,
        'unclassified_count': unclassified_count
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def prioritized_bills(request):
    household = request.user
    refresh_priorities(household)

    bills = BudgetAllocation.objects.filter(
        income__earner__household=household,
        priority_level__isnull=False
    ).select_related(
        'income',
        'item',
        'item__category'
    )

    serializer = BudgetAllocationSerializer(bills, many=True)

    return Response(serializer.data, status=status.HTTP_200_OK)


# ============================================================
# OCR BILL SCAN
# ============================================================

@api_view(['POST'])
@throttle_classes([ScanRateThrottle])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def scan_bill(request):
    """Upload a bill photo or PDF receipt → OCR extraction. Does NOT save to DB."""

    if 'image' not in request.FILES:
        return Response(
            {'error': 'No file provided. Use form field "image".'},
            status=status.HTTP_400_BAD_REQUEST
        )

    uploaded_file = request.FILES['image']
    content_type = uploaded_file.content_type or ''
    filename = (uploaded_file.name or '').lower()

    is_pdf = content_type == 'application/pdf' or filename.endswith('.pdf')
    is_image = content_type.startswith('image/')

    if not (is_pdf or is_image):
        return Response(
            {'error': f'Invalid file type: {content_type}. Upload a photo (JPEG/PNG) or a PDF receipt.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    # PDFs tend to be larger than photos
    max_size = 15 * 1024 * 1024 if is_pdf else 10 * 1024 * 1024
    if uploaded_file.size > max_size:
        return Response(
            {'error': f'File too large. Maximum {max_size // (1024 * 1024)} MB.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    try:
        extracted = scan_bill_image(uploaded_file, is_pdf=is_pdf)
    except Exception:
        logger.exception('Bill scan failed')
        return Response(
            {'error': 'Could not read this file. Try a clearer photo or enter the bill manually.'},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

    # A recognised biller (e.g. CEPALCO) names the bill and brings its own grace/penalty rules.
    biller = detect_biller(extracted['raw_text'])

    return Response({
        'message': 'File processed. Please review the extracted fields.',
        'source_type': 'pdf' if is_pdf else 'image',
        'extracted': {
            'amount': extracted['amount'],
            'due_date': extracted['due_date'],
            'merchant': biller.name if biller else extracted['merchant'],
            'biller': biller_json(biller) if biller else None,
        },
        'raw_text': extracted['raw_text'],
        'note': 'Nothing has been saved. Confirm via POST /api/bills/<id>/confirm/ once verified.'
    }, status=status.HTTP_200_OK)


# ============================================================
# PRIORITY 6: FINANCIAL RISK ASSESSMENT & RECOMMENDATIONS
# ============================================================

def _compute_risk_for_household(household):
    """
    Shared helper — computes the risk assessment for a household.
    Used by assess_risk, get_recommendations, and list_notifications.
    """

    incomes = Income.objects.filter(earner__household=household).select_related('income_frequency')

    combined_income_min = Decimal('0')
    combined_income_max = Decimal('0')

    for inc in incomes:
        lo, hi = _parse_range(inc.range_amount)
        combined_income_min += lo
        combined_income_max += hi

    today = timezone.localdate()
    # The current pay period runs from today up to, but not including, the next payday.
    # On payday itself this is the FOLLOWING payday, so the period that starts today is assessed.
    next_payday = current_period_end(incomes, today)

    # Priorities depend on today's date (Rule 2, Overdue), so bring them up to date first;
    # Step 4 reads priority_level.
    refresh_priorities(household)

    # Paid bills no longer need budget, so only unpaid ones count (Step 1).
    bills = BudgetAllocation.objects.filter(
        income__earner__household=household,
        is_confirmed=True,
        is_paid=False,
    ).select_related('item')

    alloc_min = Decimal('0')
    alloc_max = Decimal('0')
    overdue_bills = []

    for b in bills:
        # Step 4 input: unpaid bills already past their due date. Checked before the deferral
        # skip so a deferred-but-overdue bill is still reported.
        if b.actual_due_date and b.actual_due_date < today:
            overdue_bills.append({
                'name': (b.item.item_desc if b.item else None) or 'A bill',
                'days_overdue': (today - b.actual_due_date).days,
                'priority': b.priority_level,
            })
        # Step 1 counts only bills due within the current pay period, plus unpaid bills carried
        # over from earlier periods (overdue). A bill due on or after the next payday belongs to
        # the next period and is paid from that salary.
        if next_payday and b.actual_due_date and b.actual_due_date >= next_payday:
            continue
        if b.deferred_until and b.deferred_until > today:
            continue  # moved to the next period; counts again from the day that period begins
        lo, hi = _parse_range(b.budget_amount_range)
        alloc_min += lo
        alloc_max += hi

    days_until = compute_days_until_next_payday(next_payday)

    result = assess_financial_risk(
        combined_income_min=combined_income_min,
        combined_income_max=combined_income_max,
        total_bill_allocations_min=alloc_min,
        total_bill_allocations_max=alloc_max,
        daily_expense_min=(
            household.daily_food_expense_min + household.daily_transport_expense_min
        ),
        daily_expense_max=(
            household.daily_food_expense_max + household.daily_transport_expense_max
        ),
        days_until_next_payday=days_until,
        overdue_bills=overdue_bills,
    )

    result['next_payday'] = next_payday
    return result


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def assess_risk(request):
    """Compute financial risk using Chapter III's formula (Steps 1-3 plus the Step 4 overdue override)."""
    result = _compute_risk_for_household(request.user)
    return Response(result, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_recommendations(request):
    """Suggest deferrable bills when the household is At Risk or Critical."""
    household = request.user

    risk_data = _compute_risk_for_household(household)

    deferrable_bills = BudgetAllocation.objects.filter(
        income__earner__household=household,
        is_confirmed=True,
        is_paid=False,
        budget_classification='Deferrable'
    ).select_related('item', 'item__category')

    deferred_list = []
    total_freed = Decimal('0')
    today = timezone.localdate()
    period_end = risk_data['next_payday']

    for b in deferrable_bills:
        if b.actual_due_date and b.actual_due_date < today:
            continue  # overdue bills can't be moved to the next period
        if period_end and b.actual_due_date and b.actual_due_date >= period_end:
            continue  # already in the next period: deferring it would free nothing now
        lo, hi = _parse_range(b.budget_amount_range)
        total_freed += lo

        deferred_list.append({
            'budget_allocation_id': b.budget_allocation_id,
            'item_desc': b.item.item_desc if b.item else None,
            'category_desc': (
                b.item.category.category_desc
                if b.item and b.item.category else None
            ),
            'priority_level': b.priority_level,
            'budget_classification': b.budget_classification,
            'rule_applied': b.rule_applied,
            'amount_range': b.budget_amount_range,
            'actual_due_date': b.actual_due_date,
        })

    return Response({
        'risk_level': risk_data['risk_level'],
        'label': risk_data['label'],
        'color_indicator': risk_data['color_indicator'],
        'activate_deferral': risk_data['label'] in ('AT RISK', 'CRITICAL'),
        'deferrable_bills': deferred_list,
        'estimated_budget_freed': str(total_freed),
        'overdue_reason': risk_data.get('overdue_reason'),
        'message': (
            (risk_data['overdue_reason'] + ' ' if risk_data.get('overdue_reason') else '')
            + ('Consider deferring the bills below to free up budget.'
               if deferred_list else '')
            if risk_data['label'] in ('AT RISK', 'CRITICAL')
            else 'Your current budget looks stable. No action needed.'
        ).strip(),
    }, status=status.HTTP_200_OK)


# ============================================================
# PRIORITY 7: BUDGET ALLOCATION SUMMARY
# ============================================================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def budget_allocation_summary(request):
    """Return the household's budget allocation grouped by category."""
    household = request.user

    bills = BudgetAllocation.objects.filter(
        income__earner__household=household,
        is_confirmed=True,
    ).select_related('item', 'item__category')

    by_category = {}
    total_min = Decimal('0')
    total_max = Decimal('0')
    period_half = None

    for b in bills:
        cat_name = (
            b.item.category.category_desc
            if b.item and b.item.category else 'Uncategorized'
        )
        lo, hi = _parse_range(b.budget_amount_range)

        total_min += lo
        total_max += hi

        if period_half is None and b.period_half:
            period_half = b.period_half

        if cat_name not in by_category:
            by_category[cat_name] = {
                'min': Decimal('0'),
                'max': Decimal('0'),
                'bill_count': 0
            }

        by_category[cat_name]['min'] += lo
        by_category[cat_name]['max'] += hi
        by_category[cat_name]['bill_count'] += 1

    categories = [
        {
            'category': cat,
            'min': str(data['min']),
            'max': str(data['max']),
            'bill_count': data['bill_count'],
        }
        for cat, data in by_category.items()
    ]

    return Response({
        'period_half': period_half,
        'total_allocated_min': str(total_min),
        'total_allocated_max': str(total_max),
        'by_category': categories,
    }, status=status.HTTP_200_OK)


# ============================================================
# PRIORITY 8: NOTIFICATIONS / DUE REMINDERS
# ============================================================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def list_notifications(request):
    """Return due date reminders and risk alerts for the household."""
    household = request.user
    refresh_priorities(household)
    today = timezone.localdate()
    alerts = []

    bills = BudgetAllocation.objects.filter(
        income__earner__household=household,
        is_confirmed=True,
        is_paid=False,
    ).select_related('item', 'item__category')

    for b in bills:
        if not b.actual_due_date:
            continue

        days_until_due = (b.actual_due_date - today).days
        item_name = b.item.item_desc if b.item else 'Bill'

        if days_until_due < 0:
            alerts.append({
                'type': 'overdue',
                'severity': 'critical',
                'title': f"{item_name} is overdue",
                'message': (
                    f"Due {b.actual_due_date} "
                    f"({-days_until_due} day(s) ago). "
                    f"{'Non-deferrable' if b.budget_classification == 'Non-deferrable' else 'Deferrable'}."
                ),
                'bill_id': b.budget_allocation_id,
                'due_date': b.actual_due_date,
            })

        elif days_until_due <= 3:
            alerts.append({
                'type': 'due_soon',
                'severity': 'high' if b.priority_level == 'High' else 'medium',
                'title': f"{item_name} due in {days_until_due} day(s)",
                'message': f"Due {b.actual_due_date}. Priority: {b.priority_level or 'N/A'}.",
                'bill_id': b.budget_allocation_id,
                'due_date': b.actual_due_date,
            })

        elif days_until_due <= 7:
            alerts.append({
                'type': 'upcoming',
                'severity': 'low',
                'title': f"{item_name} due in {days_until_due} day(s)",
                'message': f"Due {b.actual_due_date}.",
                'bill_id': b.budget_allocation_id,
                'due_date': b.actual_due_date,
            })

    risk_data = _compute_risk_for_household(household)

    if risk_data['label'] in ('AT RISK', 'CRITICAL'):
        alerts.insert(0, {
            'type': 'risk_alert',
            'severity': 'high' if risk_data['label'] == 'CRITICAL' else 'medium',
            'title': f"Financial status: {risk_data['label']}",
            'message': (
                (risk_data['overdue_reason'] + ' ') if risk_data.get('overdue_reason') else ''
            ) + (
                f"Remaining budget is {risk_data['remaining_budget_min']}. "
                f"Consider deferring bills."
            ),
            'risk_level': risk_data['risk_level'],
        })

    order = {'critical': 0, 'high': 1, 'medium': 2, 'low': 3}
    alerts.sort(key=lambda a: order.get(a['severity'], 99))

    return Response({
        'count': len(alerts),
        'notifications': alerts,
    }, status=status.HTTP_200_OK)