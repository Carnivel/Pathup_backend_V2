from decimal import Decimal
from unittest.mock import MagicMock, patch
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from cms.models import (
    CMSNotification,
    CoreVersionSnapshot,
    DataProposal,
    DeliveryOutboxEvent,
    EditorialAuditLog,
    UserEditorialScope,
)
from cms.outbox import sweep_due_outbox_events
from cms.permissions import (
    ROLE_DATA_EDITOR,
    ROLE_DATA_REVIEWER,
    ROLE_PUBLISHER,
    ROLE_SUPER_ADMIN,
    ensure_cms_groups,
)
from colleges.catalog_apply import CoreCatalogApplyService
from colleges.models import (
    College,
    CollegeCorrectionReport,
    CollegeCourse,
    Course,
    CoursePublicMapping,
    Degree,
    OfferingFeeSchedule,
    Specialization,
    Stream,
)

User = get_user_model()


class Phase2CoreGovernanceAndFeeTests(APITestCase):
    def setUp(self):
        self._override = override_settings(
            CMS_ENFORCE_PRIVILEGED_MFA=False,
            CACHES={
                'default': {
                    'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                    'LOCATION': 'phase2-cms-cache',
                }
            },
        )
        self._override.enable()
        self.addCleanup(self._override.disable)

        self.groups = ensure_cms_groups()
        self.password = 'Phase2Pass!2026'

        self.kl_editor = self._make_user('kl_editor', [ROLE_DATA_EDITOR], states=['Kerala'])
        self.ka_editor = self._make_user('ka_editor', [ROLE_DATA_EDITOR], states=['Karnataka'])
        self.kl_reviewer = self._make_user('kl_reviewer', [ROLE_DATA_REVIEWER], states=['Kerala'])
        self.publisher = self._make_user('pub_global', [ROLE_PUBLISHER], all_states=True)
        self.superadmin = self._make_user('sadmin_p2', [ROLE_SUPER_ADMIN], all_states=True, is_superuser=True)

        self.stream = Stream.objects.create(name='Engineering')
        self.spec = Specialization.objects.create(name='Computer Science', stream=self.stream)
        self.degree = Degree.objects.create(name='B.Tech')
        self.course = Course.objects.create(degree=self.degree, specialization=self.spec, duration_years=Decimal('4.0'))
        CoursePublicMapping.objects.create(
            public_course_id=1,
            canonical_slug='btech-computer-science',
            primary_course=self.course,
            stream_slug='engineering',
        )

        self.kl_college = College.objects.create(
            name='College of Engineering Trivandrum',
            city='Thiruvananthapuram',
            district='Thiruvananthapuram',
            state='Kerala',
            ownership_type='Government',
            status='completed',
            description='Initial verified description',
            nirf_rank=75,
        )
        self.ka_college = College.objects.create(
            name='RV College of Engineering',
            city='Bengaluru',
            district='Bengaluru Urban',
            state='Karnataka',
            ownership_type='Private',
            status='completed',
        )
        self.draft_college = College.objects.create(
            name='Draft Kerala Institute',
            city='Kochi',
            state='Kerala',
            status='draft',
        )

        self.cc_kl = CollegeCourse.objects.create(
            college=self.kl_college,
            course=self.course,
            seat_intake=120,
            tuition_fee=Decimal('120000.00'),
        )
        self.cc_ka_unknown = CollegeCourse.objects.create(
            college=self.ka_college,
            course=self.course,
            seat_intake=60,
        )

    def _make_user(self, username, roles, *, states=None, all_states=False, is_superuser=False):
        u = User.objects.create_user(username=username, password=self.password, is_staff=True, is_superuser=is_superuser)
        for r in roles:
            group_name = {
                ROLE_DATA_EDITOR: 'CMS_DataEditor',
                ROLE_DATA_REVIEWER: 'CMS_DataReviewer',
                ROLE_PUBLISHER: 'CMS_Publisher',
                ROLE_SUPER_ADMIN: 'CMS_SuperAdmin',
            }[r]
            u.groups.add(self.groups[r])
        UserEditorialScope.objects.update_or_create(
            user=u,
            defaults={'all_states': all_states, 'allowed_states': states or []},
        )
        return u

    def _client(self, username):
        c = APIClient()
        res = c.post('/api/cms/auth/login/', {'username': username, 'password': self.password}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.json()['access']}")
        return c

    def test_e2e_college_proposal_conflict_reconcile_publish_rollback(self):
        c_kl = self._client('kl_editor')
        c_ka = self._client('ka_editor')
        c_rev = self._client('kl_reviewer')
        c_pub = self._client('pub_global')
        anon = APIClient()

        # 1. Regional scope strictly enforced on college directory & detail
        ka_list = c_ka.get('/api/cms/studio/colleges/').json()['results']
        self.assertEqual([item['id'] for item in ka_list], [self.ka_college.id])
        self.assertEqual(c_ka.get(f'/api/cms/studio/colleges/{self.kl_college.id}/').status_code, 403)

        # 2. Kerala editor creates & edits draft proposal with evidence -> live public API unchanged
        prop_res = c_kl.post(
            '/api/cms/studio/proposals/',
            {
                'target_type': 'college',
                'action': 'update',
                'target_college_id': self.kl_college.id,
                'title': 'Update CET NIRF & Description',
                'proposed_payload': {
                    'nirf_rank': 62,
                    'nirf_year': 2026,
                    'description': 'Premier Kerala Government engineering institute updated.',
                },
                'evidences': [
                    {
                        'field_path': 'nirf_rank',
                        'claim_statement': 'NIRF 2026 Engineering rank #62',
                        'source_url': 'https://www.nirfindia.org/Rankings/2026/EngineeringRanking.html',
                        'source_type': 'nirf_registry',
                        'applicable_year': '2026',
                    }
                ],
            },
            format='json',
        )
        self.assertEqual(prop_res.status_code, 201, prop_res.content)
        prop_id = prop_res.json()['id']

        # Public still returns original nirf_rank=75
        self.assertEqual(anon.get(f'/api/colleges/{self.kl_college.slug}/').json()['nirf_rank'], 75)

        # Submit freezes proposal & evidence
        sub_res = c_kl.post(f'/api/cms/studio/proposals/{prop_id}/submit/', {}, format='json')
        self.assertEqual(sub_res.status_code, 200, sub_res.content)
        self.assertTrue(sub_res.json()['is_frozen'])
        self.assertEqual(
            c_kl.patch(f'/api/cms/studio/proposals/{prop_id}/', {'title': 'Tamper'}, format='json').status_code,
            409,
        )

        # 3. Simulate concurrent superuser Django Admin override bumping Core v1 -> v2
        CoreCatalogApplyService.apply_direct_admin_change(
            self.superadmin,
            self.kl_college,
            {'website_url': 'https://www.cet.ac.in'},
            'Verified official institutional domain update via Admin',
        )
        self.kl_college.refresh_from_db()
        self.assertEqual(self.kl_college.version, 2)

        # 4. Reviewer verifies evidence and approves (reviewer CANNOT publish!)
        ev_id = sub_res.json()['evidences'][0]['id']
        self.assertEqual(
            c_rev.post(f'/api/cms/studio/proposals/{prop_id}/verify-evidence/', {'evidence_id': ev_id}, format='json').status_code,
            200,
        )
        rev_res = c_rev.post(
            f'/api/cms/studio/proposals/{prop_id}/review/',
            {'decision': 'APPROVED', 'review_note': 'Verified against NIRF release'},
            format='json',
        )
        self.assertEqual(rev_res.status_code, 200, rev_res.content)
        self.assertEqual(c_rev.post(f'/api/cms/studio/proposals/{prop_id}/publish/', {}, format='json').status_code, 403)

        # 5. Publisher hits 409 Conflict because Core moved v1 -> v2
        pub_conflict = c_pub.post(f'/api/cms/studio/proposals/{prop_id}/publish/', {}, format='json')
        self.assertEqual(pub_conflict.status_code, 409)
        self.assertEqual(DataProposal.objects.get(pk=prop_id).status, 'CONFLICT')

        # 6. Editor reconciles onto v2, resubmits, reviewer approves again, publisher publishes -> v3!
        rec_res = c_kl.post(f'/api/cms/studio/proposals/{prop_id}/reconcile/', {}, format='json')
        self.assertEqual(rec_res.status_code, 201, rec_res.content)
        rec_id = rec_res.json()['id']
        self.assertEqual(rec_res.json()['base_core_version'], 2)
        self.assertEqual(rec_res.json()['status'], 'DRAFT')

        # Cannot publish reconciled draft without fresh review
        self.assertEqual(c_pub.post(f'/api/cms/studio/proposals/{rec_id}/publish/', {}, format='json').status_code, 400)

        rec_sub = c_kl.post(f'/api/cms/studio/proposals/{rec_id}/submit/', {}, format='json').json()
        c_rev.post(f'/api/cms/studio/proposals/{rec_id}/verify-evidence/', {'evidence_id': rec_sub['evidences'][0]['id']}, format='json')
        c_rev.post(f'/api/cms/studio/proposals/{rec_id}/review/', {'decision': 'APPROVED'}, format='json')
        pub_ok = c_pub.post(f'/api/cms/studio/proposals/{rec_id}/publish/', {}, format='json')
        self.assertEqual(pub_ok.status_code, 200, pub_ok.content)

        # Public cache busted automatically via versioned namespace -> returns nirf_rank=62, version=3!
        public_detail = anon.get(f'/api/colleges/{self.kl_college.slug}/').json()
        self.assertEqual(public_detail['nirf_rank'], 62)
        self.assertEqual(public_detail['version'], 3)
        self.assertEqual(public_detail['website_url'], 'https://www.cet.ac.in')

        # 7. Compensating Rollback to v2 snapshot advances version to v4 and keeps audit intact
        v2_snap = CoreVersionSnapshot.objects.get(target_type='college', target_id=self.kl_college.id, version=2)
        rb_res = c_pub.post(
            f'/api/cms/studio/colleges/rollback/{v2_snap.id}/',
            {'reason': 'Reverting NIRF 2026 rank temporarily pending re-verification'},
            format='json',
        )
        self.assertEqual(rb_res.status_code, 200, rb_res.content)
        self.assertEqual(rb_res.json()['version'], 4)
        self.assertEqual(anon.get(f'/api/colleges/{self.kl_college.slug}/').json()['nirf_rank'], 75)
        self.assertGreaterEqual(CoreVersionSnapshot.objects.filter(target_type='college', target_id=self.kl_college.id).count(), 3)

    def test_fee_schedule_normalization_evidence_gate_and_backfill(self):
        # Reset cc_ka_unknown to literal raw DB legacy 0.00 via QuerySet.update to test backfill
        CollegeCourse.objects.filter(pk=self.cc_ka_unknown.pk).update(tuition_fee=Decimal('0.00'), tuition_status='unknown', normalized_annual_tuition=None)
        CollegeCourse.objects.filter(pk=self.cc_kl.pk).update(tuition_status='unknown', normalized_annual_tuition=None)

        call_command('backfill_offering_fee_schedules')
        self.cc_ka_unknown.refresh_from_db()
        self.cc_kl.refresh_from_db()

        self.assertEqual(self.cc_ka_unknown.tuition_status, 'unknown')
        self.assertIsNone(self.cc_ka_unknown.tuition_fee)
        self.assertIsNone(self.cc_ka_unknown.normalized_annual_tuition)
        self.assertEqual(self.cc_kl.tuition_status, 'known')
        self.assertEqual(self.cc_kl.normalized_annual_tuition, Decimal('120000.00'))
        self.assertEqual(OfferingFeeSchedule.objects.filter(tuition_status='confirmed_zero').count(), 0)

        # Propose confirmed_zero on cc_ka_unknown and semester fee on cc_kl
        c_kl = self._client('kl_editor')
        c_rev = self._client('kl_reviewer')
        c_pub = self._client('pub_global')

        # Semester fee proposal: ₹65,000 / per_semester -> normalized ₹130,000 / year
        sem_prop = c_kl.post(
            '/api/cms/studio/proposals/',
            {
                'target_type': 'college_course',
                'action': 'update',
                'target_college_course_id': self.cc_kl.id,
                'title': 'Update CSE Semester Tuition 2026-27',
                'proposed_payload': {
                    'tuition_status': 'known',
                    'tuition_amount': '65000.00',
                    'fee_billing_period': 'per_semester',
                    'fee_academic_year': '2026-27',
                },
                'evidences': [
                    {
                        'field_path': 'tuition_amount',
                        'claim_statement': 'Govt Kerala prospectus 2026-27 lists 65000 per semester',
                        'source_url': 'https://cee.kerala.gov.in/fee-schedule-2026',
                        'source_type': 'gazette_notification',
                        'applicable_year': '2026-27',
                    }
                ],
            },
            format='json',
        ).json()
        sub = c_kl.post(f"/api/cms/studio/proposals/{sem_prop['id']}/submit/", {}, format='json').json()
        c_rev.post(f"/api/cms/studio/proposals/{sem_prop['id']}/verify-evidence/", {'evidence_id': sub['evidences'][0]['id']}, format='json')
        c_rev.post(f"/api/cms/studio/proposals/{sem_prop['id']}/review/", {'decision': 'APPROVED'}, format='json')
        c_pub.post(f"/api/cms/studio/proposals/{sem_prop['id']}/publish/", {}, format='json')

        self.cc_kl.refresh_from_db()
        self.assertEqual(self.cc_kl.normalized_annual_tuition, Decimal('130000.00'))
        self.assertEqual(self.cc_kl.fee_billing_period, 'per_semester')

        # Compare API returns null (NOT 0!) for unknown fee, and 130000 annualized for semester fee
        cmp_res = APIClient().get(f'/api/colleges/compare/?ids={self.kl_college.id},{self.ka_college.id}').json()
        by_id = {c['id']: c for c in cmp_res['colleges']}
        self.assertEqual(by_id[self.kl_college.id]['min_fee'], 130000.0)
        self.assertEqual(by_id[self.kl_college.id]['top_courses'][0]['raw_amount'], 65000.0)
        self.assertEqual(by_id[self.kl_college.id]['top_courses'][0]['billing_period'], 'per_semester')
        self.assertIsNone(by_id[self.ka_college.id]['min_fee'])
        self.assertIsNone(by_id[self.ka_college.id]['top_courses'][0]['tuition_fee'])

        # Public Course mapping filter (/api/colleges/?public_course_id=1&state=Kerala) excludes draft_college & Karnataka!
        filtered = APIClient().get('/api/colleges/?public_course_id=1&state=Kerala').json()
        self.assertEqual([c['id'] for c in filtered['results']], [self.kl_college.id])

    @patch('colleges.search_service.get_meilisearch_client')
    def test_outbox_recovery_and_published_only_indexing(self, mock_meili_factory):
        # First delivery fails (Meilisearch offline) -> stored as FAILED for retry
        mock_meili_factory.side_effect = ConnectionError('Meilisearch offline')
        c_kl = self._client('kl_editor')
        c_rev = self._client('kl_reviewer')
        c_pub = self._client('pub_global')

        prop = c_kl.post(
            '/api/cms/studio/proposals/',
            {
                'target_type': 'college',
                'action': 'update',
                'target_college_id': self.kl_college.id,
                'title': 'Minor Contact Update',
                'proposed_payload': {'phone_number': '+91-471-2515555'},
            },
            format='json',
        ).json()
        c_kl.post(f"/api/cms/studio/proposals/{prop['id']}/submit/", {}, format='json')
        c_rev.post(f"/api/cms/studio/proposals/{prop['id']}/review/", {'decision': 'APPROVED'}, format='json')

        pub = c_pub.post(f"/api/cms/studio/proposals/{prop['id']}/publish/", {}, format='json')
        self.assertEqual(pub.status_code, 200)
        # Live Core committed despite Meilisearch outage, and outbox event persisted cleanly!
        self.kl_college.refresh_from_db()
        self.assertEqual(self.kl_college.phone_number, '+91-471-2515555')
        self.assertTrue(
            DeliveryOutboxEvent.objects.filter(status__in=('PENDING', 'FAILED'), event_type='meilisearch_upsert').exists()
        )
        # Trigger delivery while Meilisearch still offline -> records FAILED + backoff retry timestamp
        sweep_due_outbox_events(limit=50)
        self.assertTrue(DeliveryOutboxEvent.objects.filter(status='FAILED', event_type='meilisearch_upsert').exists())

        # Restore Meilisearch & make retry due -> sweep recovers cleanly!
        DeliveryOutboxEvent.objects.filter(status='FAILED').update(next_retry_at=timezone.now())
        mock_index = MagicMock()
        mock_client = MagicMock()
        mock_client.get_index.return_value = mock_index
        mock_meili_factory.side_effect = None
        mock_meili_factory.return_value = mock_client

        sweep_res = sweep_due_outbox_events(limit=50)
        self.assertGreaterEqual(sweep_res['succeeded'], 1)
        mock_index.add_documents.assert_called()

    def test_correction_report_conversion_to_staged_proposal(self):
        cr = CollegeCorrectionReport.objects.create(
            college=self.kl_college,
            field_name='website_url',
            current_value='https://old.cet.ac.in',
            suggested_value='https://cet.ac.in',
            source_url='https://cet.ac.in/about',
        )
        c_kl = self._client('kl_editor')
        res = c_kl.post(f'/api/cms/studio/corrections/{cr.id}/convert/', {}, format='json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()['status'], 'DRAFT')
        self.assertEqual(res.json()['proposed_payload']['website_url'], 'https://cet.ac.in')
        cr.refresh_from_db()
        self.assertEqual(cr.status, 'reviewed')
