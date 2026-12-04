from django.utils import timezone
from rest_framework import serializers

from .models import (
    Household,
    Earner,
    Income,
    IncomeFrequency,
    ItemCategory,
    BudgetItem,
    BudgetAllocation,
)


# ============================================================
# HOUSEHOLD
# ============================================================

class HouseholdSerializer(serializers.ModelSerializer):
    # Who the dependents are (relationship only), so Edit Household can show them again.
    dependents = serializers.SerializerMethodField()

    def get_dependents(self, obj):
        return [
            {'relationship': d.relationship}
            for d in obj.dependents.order_by('dependent_id')
        ]

    class Meta:
        model = Household
        fields = [
            'household_id',
            'first_name',
            'last_name',
            'email',
            'total_members',
            'no_of_earners',
            'no_of_dependents',
            'no_of_children',
            'no_of_seniors',
            'dependents',
            'housing_type',
            'daily_food_expense_min',
            'daily_food_expense_max',
            'daily_transport_expense_min',
            'daily_transport_expense_max',
            'survival_threshold_min',
            'survival_threshold_max',
            'setup_completed',
            'created_at',
            'last_login',
        ]
        read_only_fields = [
            'household_id',
            'email',
            'setup_completed',
            'created_at',
            'last_login',
        ]
        extra_kwargs = {
            name: {'min_value': 0}
            for name in (
                'total_members', 'no_of_earners', 'no_of_dependents',
                'no_of_children', 'no_of_seniors',
                'daily_food_expense_min', 'daily_food_expense_max',
                'daily_transport_expense_min', 'daily_transport_expense_max',
                'survival_threshold_min', 'survival_threshold_max',
            )
        }

    def validate(self, attrs):
        pairs = (
            ('daily_food_expense_min', 'daily_food_expense_max'),
            ('daily_transport_expense_min', 'daily_transport_expense_max'),
            ('survival_threshold_min', 'survival_threshold_max'),
        )
        for low, high in pairs:
            a = attrs.get(low, getattr(self.instance, low, None))
            b = attrs.get(high, getattr(self.instance, high, None))
            if a is not None and b is not None and a > b:
                raise serializers.ValidationError({high: f'Must not be lower than {low}.'})
        return attrs


# ============================================================
# EARNER
# ============================================================

class EarnerSerializer(serializers.ModelSerializer):
    class Meta:
        model = Earner
        fields = [
            'earner_id',
            'household',
            'earner_fname',
            'earner_lname',
        ]
        read_only_fields = [
            'earner_id',
            'household',
        ]


# ============================================================
# INCOME FREQUENCY
# ============================================================

class IncomeFrequencySerializer(serializers.ModelSerializer):
    class Meta:
        model = IncomeFrequency
        fields = [
            'frequency_id',
            'frequency_desc',
        ]
        read_only_fields = [
            'frequency_id',
        ]


# ============================================================
# INCOME
# ============================================================

class IncomeSerializer(serializers.ModelSerializer):
    # Read-only nested fields for display in the mobile app
    earner_name = serializers.SerializerMethodField()
    frequency_desc = serializers.SerializerMethodField()

    class Meta:
        model = Income
        fields = [
            'income_id',
            'earner',
            'earner_name',
            'income_frequency',
            'frequency_desc',
            'range_amount',
            'income_startdate',
            'next_payday',
        ]
        read_only_fields = [
            'income_id',
            'earner_name',
            'frequency_desc',
        ]

    def validate_range_amount(self, value):
        from .risk import _parse_range  # imported here to avoid a circular import
        try:
            _parse_range(value)
        except Exception:
            raise serializers.ValidationError('Enter a valid amount, for example 15000 or 12000-18000.')
        return value

    def get_earner_name(self, obj):
        return f"{obj.earner.earner_fname} {obj.earner.earner_lname}"
    def get_frequency_desc(self, obj):
        return (
            obj.income_frequency.frequency_desc
            if obj.income_frequency
            else None
        )


# ============================================================
# ITEM CATEGORY
# ============================================================

class ItemCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = ItemCategory
        fields = [
            'category_id',
            'category_desc',
        ]
        read_only_fields = [
            'category_id',
        ]


# ============================================================
# BUDGET ITEM
# ============================================================

class BudgetItemSerializer(serializers.ModelSerializer):
    category_desc = serializers.CharField(
        source='category.category_desc',
        read_only=True,
    )

    class Meta:
        model = BudgetItem
        fields = [
            'item_id',
            'category',
            'category_desc',
            'item_desc',
            'due_day',
            'grace_period_days',
            'penalty_classification',
        ]
        read_only_fields = [
            'item_id',
            'category_desc',
        ]

    def validate_due_day(self, value):
        if value is None:  # due_day is optional; None must not reach the comparison below
            return value
        if value < 1 or value > 31:
            raise serializers.ValidationError(
                'due_day must be between 1 and 31.'
            )
        return value

    def validate_grace_period_days(self, value):
        if value < 0:
            raise serializers.ValidationError(
                'grace_period_days cannot be negative.'
            )
        return value


# ============================================================
# BILL / BUDGET ALLOCATION
# ============================================================

class BudgetAllocationSerializer(serializers.ModelSerializer):
    item_desc = serializers.CharField(
        source='item.item_desc',
        read_only=True,
    )

    category_desc = serializers.CharField(
        source='item.category.category_desc',
        read_only=True,
    )

    # Read-only BudgetItem fields needed by the Budget tab
    grace_period_days = serializers.IntegerField(
        source='item.grace_period_days',
        read_only=True,
    )

    penalty_classification = serializers.BooleanField(
        source='item.penalty_classification',
        read_only=True,
    )

    due_day = serializers.IntegerField(
        source='item.due_day',
        read_only=True,
    )

    biller_id = serializers.IntegerField(source='item.biller_id', read_only=True)
    reminder_day = serializers.IntegerField(source='item.reminder_day', read_only=True)
    is_daily = serializers.BooleanField(source='item.is_daily', read_only=True)
    deferred_until = serializers.DateField(read_only=True)
    is_deferred = serializers.SerializerMethodField()

    def get_is_deferred(self, obj):
        # deferred until that payday; counts again from the day the next period begins
        return bool(obj.deferred_until and obj.deferred_until > timezone.localdate())

    def validate_amount(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError('amount cannot be negative.')
        return value

    def validate_budget_amount_range(self, value):
        # A value the risk calculation cannot read would break every risk and summary screen.
        from .risk import _parse_range  # imported here to avoid a circular import
        try:
            _parse_range(value)
        except Exception:
            raise serializers.ValidationError('Enter a valid amount, for example 1500 or 1200-1800.')
        return value

    def create(self, validated_data):
        if validated_data.get('is_paid'):
            validated_data['paid_date'] = timezone.localdate()
        return super().create(validated_data)

    def update(self, instance, validated_data):
        # paid_date is read-only, so keep it in step with is_paid here.
        if 'is_paid' in validated_data:
            if validated_data['is_paid'] and not instance.is_paid:
                validated_data['paid_date'] = timezone.localdate()
            elif not validated_data['is_paid']:
                validated_data['paid_date'] = None
        return super().update(instance, validated_data)

    class Meta:
        model = BudgetAllocation

        fields = [
            'budget_allocation_id',
            'income',
            'item',
            'item_desc',
            'category_desc',

            # BudgetItem fields
            'grace_period_days',
            'penalty_classification',
            'due_day',
            'biller_id',
            'reminder_day',
            'is_daily',
            'deferred_until',
            'is_deferred',

            'amount',
            'actual_due_date',
            'image_path',
            'scan_date',
            'is_confirmed',
            'budget_amount_range',
            'budget_start_date',
            'budget_end_date',
            'budget_classification',
            'priority_level',
            'period_half',
            'bill_reminder',

            # Payment status
            'is_paid',
            'paid_date',
        ]

        read_only_fields = [
            'budget_allocation_id',
            'item_desc',
            'category_desc',

            # BudgetItem fields are read-only because they come from item
            'grace_period_days',
            'penalty_classification',
            'due_day',
            'biller_id',
            'reminder_day',
            'is_daily',
            'deferred_until',
            'is_deferred',

            # Automatically set when the bill is marked as paid
            'paid_date',
        ]


# ============================================================
# RISK ASSESSMENT RESPONSE
# ============================================================

class RiskAssessmentSerializer(serializers.Serializer):
    """Response shape for GET /api/risk/assess/"""

    combined_income = serializers.DecimalField(
        max_digits=12,
        decimal_places=2
    )

    total_bill_allocations = serializers.DecimalField(
        max_digits=12,
        decimal_places=2
    )

    remaining_budget_min = serializers.DecimalField(
        max_digits=12,
        decimal_places=2
    )

    remaining_budget_max = serializers.DecimalField(
        max_digits=12,
        decimal_places=2
    )

    total_daily_expense_min = serializers.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    total_daily_expense_max = serializers.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    days_until_next_payday = serializers.IntegerField()

    total_daily_need_min = serializers.DecimalField(
        max_digits=12,
        decimal_places=2
    )

    total_daily_need_max = serializers.DecimalField(
        max_digits=12,
        decimal_places=2
    )

    risk_level = serializers.CharField()
    # LOW RISK / MODERATE RISK / HIGH RISK

    color_indicator = serializers.CharField()
    # GREEN / AMBER / RED

    label = serializers.CharField()
    # STABLE / AT RISK / CRITICAL

    overdue_bills = serializers.ListField(child=serializers.DictField(), required=False)
    # unpaid bills already past their due date (Step 4)

    overdue_reason = serializers.CharField(allow_null=True, required=False)
    # e.g. "CEPALCO is 28 days overdue. Pay overdue bills first."

    next_payday = serializers.DateField(
        allow_null=True
    )