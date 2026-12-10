"""Deterministic calculations over explicitly scoped fee schedules."""

from dataclasses import dataclass
from decimal import Decimal

from django.core.exceptions import ValidationError


@dataclass(frozen=True)
class FeeLine:
    code: str
    variant: str
    status: str
    billing_unit: str
    original_amount: Decimal | None
    required: bool
    refundable: bool
    annual_amount: Decimal | None
    full_program_amount: Decimal | None


RECURRING = {'year', 'semester', 'term', 'month'}
BASES = {'annual', 'full_program'}


def fee_lines(schedule):
    """Preserve original billing and expose equivalents only where explicitly derivable."""
    lines = []
    for component in schedule.feecomponent_set.order_by('component_code', 'variant_code', 'billing_unit'):
        amount = component.amount
        unit = component.billing_unit
        annual = None
        if amount is not None:
            if unit == 'year':
                annual = amount
            elif unit in RECURRING and component.cadence_count is not None:
                annual = amount * component.cadence_count
            elif unit in RECURRING and component.status == 'confirmed_zero':
                annual = amount
        lines.append(FeeLine(component.component_code, component.variant_code, component.status, unit, amount,
                             component.required_flag, component.refundable_flag, annual,
                             amount if unit == 'full_program' else None))
    return tuple(lines)


def _is_effective(schedule, as_of):
    return schedule.effective_from <= as_of and (schedule.effective_to is None or as_of < schedule.effective_to)


def _comparison_key(schedule):
    return (schedule.academic_year_id, schedule.cohort_year_id, schedule.study_year_scope,
            schedule.fee_audience_id, schedule.currency)


def _comparable_amounts(schedule, basis):
    lines = tuple(line for line in fee_lines(schedule)
                  if line.required and not line.refundable and line.billing_unit != 'one_time')
    if not lines:
        raise ValidationError('The selected schedule has no required academic charges on this basis.')
    # Multiple alternatives for one charge require an explicit selection by the caller in Phase 2C.
    if len({line.code for line in lines}) != len(lines):
        raise ValidationError('The schedule contains alternatives that require an explicit selection.')
    key = 'annual_amount' if basis == 'annual' else 'full_program_amount'
    amounts = tuple((line.code, line.variant, getattr(line, key)) for line in lines)
    if any(amount is None for _, _, amount in amounts):
        raise ValidationError('One or more required charges have no confirmed amount on this basis.')
    return amounts


def compare_required_fees(schedules, *, basis, as_of):
    """Compare identical dimensions and component coverage without extrapolating duration."""
    schedules = tuple(schedules)
    if basis not in BASES or len(schedules) < 2:
        raise ValidationError('Select at least two schedules and one supported measurement basis.')
    key = _comparison_key(schedules[0])
    if any(_comparison_key(schedule) != key or not _is_effective(schedule, as_of) for schedule in schedules):
        raise ValidationError('Schedules differ in audience, period, cohort, study year, currency, or effective date.')
    amounts = tuple(_comparable_amounts(schedule, basis) for schedule in schedules)
    shape = tuple((code, variant) for code, variant, _ in amounts[0])
    if any(tuple((code, variant) for code, variant, _ in lines) != shape for lines in amounts):
        raise ValidationError('The schedules do not cover the same required charge categories and variants.')
    return tuple(sum((amount for _, _, amount in lines), Decimal(0)) for lines in amounts)
