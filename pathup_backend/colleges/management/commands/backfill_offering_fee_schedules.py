from decimal import Decimal
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q

from colleges.models import (
    CollegeCourse,
    OfferingFeeSchedule,
    compute_normalized_annual_tuition,
)


def run_fee_validation_checks() -> dict:
    """
    Verify post-backfill relational invariants independent of database row volume.
    Returns metrics dict and raises CommandError if any safety invariant fails.
    """
    total_offerings = CollegeCourse.objects.count()
    current_schedules = OfferingFeeSchedule.objects.filter(is_current=True).count()
    ungrounded_zero = OfferingFeeSchedule.objects.filter(
        tuition_status='confirmed_zero',
        source_proposal_id__isnull=True,
    ).count()
    unknown_leaks = CollegeCourse.objects.filter(tuition_status='unknown').filter(
        Q(tuition_fee__isnull=False) | Q(normalized_annual_tuition__isnull=False)
    ).count()
    known_invalid = CollegeCourse.objects.filter(tuition_status='known').filter(
        Q(normalized_annual_tuition__isnull=True) | Q(normalized_annual_tuition__lte=0)
    ).count()
    known_positive = CollegeCourse.objects.filter(
        tuition_status='known',
        normalized_annual_tuition__gt=0,
    ).count()

    metrics = {
        'total_offerings': total_offerings,
        'current_schedules': current_schedules,
        'ungrounded_confirmed_zero': ungrounded_zero,
        'unknown_numeric_leaks': unknown_leaks,
        'known_invalid_normalized': known_invalid,
        'known_positive': known_positive,
    }

    errors = []
    if total_offerings != current_schedules:
        errors.append(
            f"Current fee schedule count ({current_schedules}) != CollegeCourse count ({total_offerings})."
        )
    if ungrounded_zero > 0:
        errors.append(f"Found {ungrounded_zero} unverified confirmed_zero schedule(s) without source_proposal_id.")
    if unknown_leaks > 0:
        errors.append(f"Found {unknown_leaks} unknown-status offering(s) leaking non-null numeric tuition.")
    if known_invalid > 0:
        errors.append(f"Found {known_invalid} known-status offering(s) missing valid >0 normalized_annual_tuition.")

    if errors:
        raise CommandError(' | '.join(errors))
    return metrics


class Command(BaseCommand):
    help = (
        'Idempotently backfills OfferingFeeSchedule rows in batches from legacy CollegeCourse '
        'tuition_fee/hostel_fee columns, converting unverified 0.0 defaults to unknown.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--batch-size', type=int, default=500)
        parser.add_argument(
            '--academic-year',
            type=str,
            default='legacy-unverified',
            help="Academic year label recorded on backfilled legacy rows (default: 'legacy-unverified').",
        )
        parser.add_argument('--validate-only', action='store_true')

    def handle(self, *args, **options):
        if options['validate_only']:
            metrics = run_fee_validation_checks()
            self.stdout.write(self.style.SUCCESS(f"Validation passed: {metrics}"))
            return

        batch_size = max(50, int(options['batch_size'] or 500))
        acad_year = (options['academic_year'] or 'legacy-unverified').strip()[:16]

        pre_positive = CollegeCourse.objects.filter(tuition_fee__gt=0).count()
        has_current = OfferingFeeSchedule.objects.filter(
            college_course_id=OuterRef('pk'),
            is_current=True,
        )
        pending_qs = (
            CollegeCourse.objects.select_related('course')
            .annotate(_has_current=Exists(has_current))
            .filter(_has_current=False)
            .order_by('id')
        )

        created_known = 0
        created_unknown = 0
        chunk = []

        for cc in pending_qs.iterator(chunk_size=batch_size):
            chunk.append(cc)
            if len(chunk) >= batch_size:
                k, u = self._flush_batch(chunk, acad_year)
                created_known += k
                created_unknown += u
                chunk = []

        if chunk:
            k, u = self._flush_batch(chunk, acad_year)
            created_known += k
            created_unknown += u

        metrics = run_fee_validation_checks()
        self.stdout.write(
            self.style.SUCCESS(
                f"Fee backfill complete (pre_positive={pre_positive}, known_created={created_known}, "
                f"unknown_created={created_unknown}). Validation metrics: {metrics}"
            )
        )

    def _flush_batch(self, batch, acad_year: str) -> tuple[int, int]:
        schedules_to_create = []
        offerings_to_update = []
        known_cnt = 0
        unknown_cnt = 0

        for cc in batch:
            duration = cc.course_duration or (cc.course.duration_years if cc.course else Decimal('4.0'))
            raw_tuition = cc.tuition_fee
            raw_hostel = cc.hostel_fee

            if raw_tuition is not None and Decimal(str(raw_tuition)) > Decimal('0'):
                t_status = 'known'
                t_amount = Decimal(str(raw_tuition))
                norm_tuition = compute_normalized_annual_tuition(t_amount, 'per_year', duration)
                known_cnt += 1
            else:
                t_status = 'unknown'
                t_amount = None
                norm_tuition = None
                unknown_cnt += 1

            if raw_hostel is not None and Decimal(str(raw_hostel)) > Decimal('0'):
                h_status = 'known'
                h_amount = Decimal(str(raw_hostel))
            else:
                h_status = 'unknown'
                h_amount = None

            schedules_to_create.append(
                OfferingFeeSchedule(
                    college_course=cc,
                    academic_year=acad_year,
                    billing_period='per_year',
                    tuition_status=t_status,
                    tuition_amount=t_amount,
                    hostel_status=h_status,
                    hostel_amount=h_amount,
                    normalized_annual_tuition=norm_tuition,
                    is_current=True,
                )
            )

            cc.tuition_fee = t_amount
            cc.hostel_fee = h_amount
            cc.tuition_status = t_status
            cc.hostel_status = h_status
            cc.fee_billing_period = 'per_year'
            cc.fee_academic_year = acad_year
            cc.normalized_annual_tuition = norm_tuition
            offerings_to_update.append(cc)

        with transaction.atomic():
            OfferingFeeSchedule.objects.bulk_create(schedules_to_create, ignore_conflicts=True)
            CollegeCourse.objects.bulk_update(
                offerings_to_update,
                [
                    'tuition_fee',
                    'hostel_fee',
                    'tuition_status',
                    'hostel_status',
                    'fee_billing_period',
                    'fee_academic_year',
                    'normalized_annual_tuition',
                ],
            )

        return known_cnt, unknown_cnt
