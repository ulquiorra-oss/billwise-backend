"""
Tests for the current pay period, Rule 2, Insurance and the risk rules.
Run with: python manage.py test api.tests_rules
"""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest import mock

from django.test import SimpleTestCase

from .payday import current_period_end
from .risk import assess_financial_risk
from .views import classify_bill


def income(desc, day1=None, day2=None):
    return NS(
        income_frequency=NS(frequency_desc=desc),
        payday_weekday=None, payday_day_1=day1, payday_day_2=day2, next_payday=None,
    )


def bill(category, due, grace=0, penalty=True, name='Bill'):
    return NS(
        item=NS(item_desc=name, category=NS(category_desc=category),
                penalty_classification=penalty, grace_period_days=grace),
        actual_due_date=due, budget_start_date=None, budget_end_date=None, is_paid=False,
    )


KINSENAS = [income('Twice a month', 15, 31), income('Monthly', 25)]


class CurrentPeriodTests(SimpleTestCase):
    def test_period_ends_on_next_payday(self):
        self.assertEqual(current_period_end(KINSENAS, date(2026, 12, 4)), date(2026, 12, 15))

    def test_on_payday_the_following_payday_is_used(self):
        self.assertEqual(current_period_end(KINSENAS, date(2026, 12, 15)), date(2026, 12, 25))

    def test_end_of_month_on_sunday_moves_to_friday(self):
        # 31 Jan 2027 is a Sunday, so it is paid on Friday 29 Jan
        self.assertEqual(current_period_end([income('Twice a month', 15, 31)], date(2027, 1, 16)), date(2027, 1, 29))

    def test_no_schedule(self):
        self.assertIsNone(current_period_end([], date(2026, 12, 4)))


@mock.patch('api.views.timezone.localdate', return_value=date(2026, 12, 4))
class RuleTwoTests(SimpleTestCase):
    def test_due_inside_current_period_is_rule_2(self, _):
        result = classify_bill(bill('Electricity', date(2026, 12, 12), grace=7), period_end=date(2026, 12, 15))
        self.assertEqual(result[:3], ('High', 'Non-deferrable', 'Rule 2'))

    def test_due_after_next_payday_is_out_of_period(self, _):
        result = classify_bill(bill('Electricity', date(2026, 12, 20), grace=7), period_end=date(2026, 12, 15))
        self.assertEqual(result[2], 'Rule 2 (out of period)')

    def test_due_on_payday_belongs_to_next_period(self, _):
        result = classify_bill(bill('Electricity', date(2026, 12, 15), grace=7), period_end=date(2026, 12, 15))
        self.assertEqual(result[2], 'Rule 2 (out of period)')

    def test_insurance_is_important(self, _):
        result = classify_bill(bill('Insurance', date(2026, 12, 22), grace=3), period_end=date(2026, 12, 15))
        self.assertEqual(result[:3], ('Medium', 'Deferrable', 'Rule 3'))

    def test_overdue_essential_is_high(self, _):
        result = classify_bill(bill('Electricity', date(2026, 11, 30), grace=7), period_end=date(2026, 12, 15))
        self.assertEqual(result[2], 'Overdue')


@mock.patch('api.views.timezone.localdate', return_value=date(2026, 12, 4))
class CategoryGroupTests(SimpleTestCase):
    """The GCash-style categories, and the old names they replaced, land in the right rule group."""

    def rule(self, category):
        return classify_bill(bill(category, date(2026, 12, 10)), period_end=date(2026, 12, 15))[:3]

    def test_essential(self, _):
        for c in ['Electricity', 'Water', 'Real Estate', 'Loans', 'Credit Cards', 'Rent', 'Loan']:
            self.assertEqual(self.rule(c), ('High', 'Non-deferrable', 'Rule 1'), c)

    def test_important(self, _):
        for c in ['Cable/Internet', 'Telecoms', 'Insurance', 'Healthcare', 'Schools', 'Transportation', 'Subscription', 'Phone']:
            self.assertEqual(self.rule(c), ('Medium', 'Deferrable', 'Rule 3 (no grace)'), c)

    def test_discretionary(self, _):
        for c in ['Others', 'Other', 'Shopping', 'Entertainment']:
            self.assertEqual(self.rule(c), ('Medium', 'Deferrable', 'Rule 4b'), c)


class RiskRuleTests(SimpleTestCase):
    def risk(self, remaining, need, overdue=None):
        return assess_financial_risk(remaining, remaining, 0, 0, need, need, 1, overdue)['label']

    def test_three_levels(self):
        self.assertEqual(self.risk(6902, 4950), 'STABLE')
        self.assertEqual(self.risk(6902, 7678), 'AT RISK')
        self.assertEqual(self.risk(6902, 11506), 'CRITICAL')

    def test_zero_need_with_negative_budget_is_not_stable(self):
        self.assertEqual(self.risk(Decimal('-100'), 0), 'CRITICAL')

    def test_overdue_override(self):
        medium = {'name': 'Old WiFi bill', 'days_overdue': 6, 'priority': 'Medium'}
        high = {'name': 'Last month electric', 'days_overdue': 4, 'priority': 'High'}
        self.assertEqual(self.risk(6902, 4950, [medium]), 'AT RISK')
        self.assertEqual(self.risk(6902, 4950, [medium, high]), 'CRITICAL')
        self.assertEqual(self.risk(6902, 4950, [medium] * 3), 'CRITICAL')
        self.assertEqual(self.risk(6902, 11506, [medium]), 'CRITICAL')  # never lowers
