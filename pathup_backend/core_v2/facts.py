"""Reusable Phase 2B validation. Writes are limited to disposable fixtures."""

import re

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from . import academic, models as identity, outcomes


def _invalid(field, message):
    raise ValidationError({field: message})


def _target(pk, kinds):
    from .services import validate_catalog_object

    anchor = validate_catalog_object(pk)
    if anchor.object_kind not in kinds:
        _invalid('subject', 'The catalog subject has an incompatible subtype.')


def _offering_years(offering):
    if (offering.first_year_id and offering.last_year_id
            and offering.first_year.start_year > offering.last_year.start_year):
        _invalid('last_year', 'Offering end year precedes its start year.')


def _schedule(schedule):
    year = schedule.academic_year.start_year
    cohort = schedule.cohort_year.start_year
    if cohort > year:
        _invalid('cohort_year', 'The admission cohort cannot start after the fee academic year.')
    if (schedule.study_year_scope != 'all' and not re.fullmatch(r'year-[1-9][0-9]*', schedule.study_year_scope)):
        _invalid('study_year_scope', 'Use all or the source-defined year-N scope.')


def _policy(policy):
    prefix = f'{policy.academic_year_id}:'
    if not policy.scope_key.startswith(prefix) or not policy.scope_key[len(prefix):].strip():
        _invalid('scope_key', 'Use the academic year ID and a nonempty scope, separated by a colon.')
    matches = academic.FeeDisplayPolicy.objects.filter(scope_key=policy.scope_key).exclude(pk=policy.pk)
    if policy.effective_to is not None:
        matches = matches.filter(effective_from__lt=policy.effective_to)
    if matches.filter(Q(effective_to__isnull=True) | Q(effective_to__gt=policy.effective_from)).exists():
        _invalid('effective_from', 'This fee policy overlaps another version of the same scope.')


def _eligibility(requirement):
    operator = requirement.operator_code
    if operator == 'source_text':
        if not (requirement.source_text or '').strip() or requirement.threshold is not None:
            _invalid('source_text', 'An unstructured requirement needs source text and no numeric threshold.')
    elif operator == 'requires':
        if requirement.threshold is not None or not any((requirement.exam_cycle_id,
                requirement.qualification_level, requirement.subject_code)):
            _invalid('operator_code', 'A requires clause needs an exam, subject, or qualification.')
    elif requirement.threshold is None or not (requirement.threshold_unit or '').strip():
        _invalid('threshold', 'A numeric comparison needs an explicit value and unit.')


def _cutoff(cutoff):
    rank_list = cutoff.rank_list
    cycle = cutoff.counselling_cycle
    if rank_list.authority_id not in (cycle.authority_id, rank_list.exam_cycle.exam.authority_id):
        _invalid('rank_list', 'The rank-list authority must match the exam or counselling authority.')
    if not academic.AdmissionRequirement.objects.filter(scope=cutoff.admission_scope,
                                                        exam_cycle=rank_list.exam_cycle).exists():
        _invalid('rank_list', 'An admission requirement must explicitly link this exam cycle to the scope.')


def _accreditation(award):
    _target(award.subject_id, {award.scheme.scope_kind})


def _ranking(result):
    _target(result.subject_id, {'organization', 'campus', 'offering'})


def _placement_cohort(cohort):
    _target(cohort.subject_id, {'organization', 'campus', 'offering'})


def _placement_metric(metric):
    if metric.unit == 'percent' and not (metric.denominator_definition or '').strip():
        _invalid('denominator_definition', 'A placement rate needs an explicit denominator definition.')
    if metric.unit != 'count':
        return
    counts = dict(outcomes.PlacementMetric.objects.filter(
        cohort=metric.cohort, population_code=metric.population_code, basis_code=metric.basis_code, unit='count',
    ).exclude(pk=metric.pk).values_list('metric_code', 'value'))
    counts[metric.metric_code] = metric.value
    ordered = [counts[key] for key in ('eligible', 'participating', 'placed') if key in counts]
    if ordered != sorted(ordered, reverse=True):
        _invalid('value', 'Counts in the same placement population and basis exceed their parent population.')


def _placement_employer(link):
    from .services import _has_role

    if not _has_role(link.employer, {identity.OrganizationKind.EMPLOYER}, identity.RoleCode.EMPLOYER):
        _invalid('employer', 'This organization has no employer role.')


def _scholarship_scope(scope):
    if scope.target_id is not None:
        _target(scope.target_id, {scope.scope_kind})
    expected = f'{scope.scope_kind}:{scope.target_id}' if scope.target_id else 'universal'
    if expected != scope.scope_key:
        _invalid('scope_key', 'The scope key must identify the specified subject or universal scope.')
    if outcomes.ScholarshipScope.objects.filter(window=scope.window, scope_key=expected).exclude(pk=scope.pk).exists():
        _invalid('scope_key', 'The window already defines a disposition for this exact scope.')


def _scholarship_rule(rule):
    operators = {'eq', 'ne', 'lt', 'lte', 'gt', 'gte'}
    if rule.threshold is None:
        if rule.operator is not None or not (rule.eligibility_text or '').strip():
            _invalid('eligibility_text', 'Text-only eligibility needs source text and no numeric operator.')
    elif rule.operator not in operators or not (rule.unit or '').strip():
        _invalid('operator', 'A numeric rule needs a supported operator and unit.')


def _primary_media(media):
    if not media.rights_code.strip():
        _invalid('rights_code', 'An explicit media rights code is required.')
    if media.is_primary and outcomes.CampusMedia.objects.filter(campus=media.campus, kind=media.kind,
            is_primary=True).exclude(pk=media.pk).exists():
        _invalid('is_primary', 'The campus already has a primary item of this kind.')


def _campus_content(content):
    if re.search(r'<\s*(?:[!/?]|[a-z])', content.body, re.IGNORECASE):
        _invalid('body', 'Campus editorial content is stored as plain text.')


def _rating(rating):
    _target(rating.subject_id, {'organization', 'campus', 'offering'})


def _review(review):
    if review.offering_id and (review.offering.campus_id != review.campus_id
            or review.course_id and review.offering.course_id != review.course_id):
        _invalid('offering', 'The review offering does not match the campus and course.')


VALIDATORS = {
    identity.Offering: _offering_years,
    academic.AdmissionRequirement: _eligibility,
    academic.Cutoff: _cutoff,
    academic.FeeSchedule: _schedule,
    academic.FeeDisplayPolicy: _policy,
    outcomes.AccreditationAward: _accreditation,
    outcomes.RankingResult: _ranking,
    outcomes.PlacementCohort: _placement_cohort,
    outcomes.PlacementMetric: _placement_metric,
    outcomes.PlacementEmployer: _placement_employer,
    outcomes.ScholarshipScope: _scholarship_scope,
    outcomes.ScholarshipRule: _scholarship_rule,
    outcomes.CampusMedia: _primary_media,
    outcomes.CampusContent: _campus_content,
    outcomes.RatingObservation: _rating,
    outcomes.StudentReview: _review,
}

WRITE_LOCKS = {
    academic.FeeDisplayPolicy: 'academic_year',
    academic.FeeSchedule: 'offering',
    outcomes.PlacementMetric: 'cohort',
    outcomes.ScholarshipScope: 'window',
    outcomes.CampusMedia: 'campus',
}


def validate_fact(record):
    """Validate relationship semantics after field and SQL constraint validation."""
    validator = VALIDATORS.get(type(record))
    if validator is not None:
        validator(record)


def lock_fact(record):
    """Lock the stable parent before reading other rows in this fact's grain."""
    field = WRITE_LOCKS.get(type(record))
    if field:
        relation = record._meta.get_field(field)
        pk = getattr(record, relation.attname)
        if pk is None:
            _invalid(field, 'A persisted parent is required.')
        relation.remote_field.model.objects.select_for_update().get(pk=pk)


def create_review_fixture(**fields):
    """Keep student review fixtures outside the canonical anchor registry."""
    from .services import require_disposable_database

    require_disposable_database()
    with transaction.atomic():
        review = outcomes.StudentReview(**fields)
        review.full_clean()
        validate_fact(review)
        review.save(force_insert=True)
        return review
