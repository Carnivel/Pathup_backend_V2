import tempfile
import time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from colleges.models import College, CollegeCourse, Course, Degree, Specialization, Stream
from cms.mfa import _totp_at, encrypt_totp_secret, generate_totp_secret
from cms.models import (
    CMSNotification,
    EditorialAuditLog,
    LoginAuditEvent,
    UserEditorialScope,
    UserSecurityProfile,
    UserSessionRecord,
)
from cms.permissions import (
    ROLE_ANALYST,
    ROLE_CONTENT_MANAGER,
    ROLE_CONTENT_WRITER,
    ROLE_DATA_EDITOR,
    ROLE_DATA_REVIEWER,
    ROLE_PUBLISHER,
    ROLE_SEO_MANAGER,
    ROLE_SUPER_ADMIN,
    ensure_cms_groups,
)

User = get_user_model()


class Phase1SecurityRBACAndGovernanceTests(TestCase):
    def setUp(self):
        self._temp_media = tempfile.TemporaryDirectory()
        self._override = override_settings(
            MEDIA_ROOT=self._temp_media.name,
            CMS_ENFORCE_PRIVILEGED_MFA=True,
            CACHES={
                'default': {
                    'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                    'LOCATION': 'cms-phase1-cache',
                }
            },
        )
        self._override.enable()
        self.addCleanup(self._override.disable)
        self.addCleanup(self._temp_media.cleanup)

        call_command('seed_cms_roles')
        self.groups = ensure_cms_groups()
        self.password = 'Phase1Pass#2026!'

        # Sample Colleges across Kerala and Karnataka for regional scoping checks
        self.kerala_college = College.objects.create(
            name='CET Trivandrum', city='Thiruvananthapuram', state='Kerala', status='completed'
        )
        self.karnataka_college = College.objects.create(
            name='RVCE Bangalore', city='Bengaluru', state='Karnataka', status='completed'
        )
        stream = Stream.objects.create(name='Engineering')
        spec = Specialization.objects.create(name='CS', stream=stream)
        deg = Degree.objects.create(name='B.Tech')
        course = Course.objects.create(degree=deg, specialization=spec, duration_years=4.0)
        CollegeCourse.objects.create(college=self.kerala_college, course=course, tuition_fee=50000)

        self.secrets = {}

    def _create_staff(self, username, roles, *, enroll_mfa=True, all_states=True, allowed_states=None):
        user = User.objects.create_user(username=username, email=f'{username}@pathup.in', password=self.password, is_staff=True)
        for r in roles:
            user.groups.add(self.groups[r])
        UserEditorialScope.objects.create(
            user=user, all_states=all_states, allowed_states=allowed_states or []
        )
        sec = UserSecurityProfile.objects.create(user=user)
        if enroll_mfa:
            raw_secret = generate_totp_secret()
            sec.totp_secret_encrypted = encrypt_totp_secret(raw_secret)
            sec.mfa_enabled = True
            sec.mfa_enrolled_at = timezone.now()
            sec.save()
            self.secrets[username] = raw_secret
        return user

    def _auth_client(self, username):
        client = APIClient()
        payload = {'username': username, 'password': self.password}
        if username in self.secrets:
            payload['totp_code'] = _totp_at(self.secrets[username], int(time.time()) // 30)
        res = client.post('/api/cms/auth/login/', payload, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {data['access']}")
        return client, data

    def test_privileged_mfa_enrollment_gate_and_qr_verification(self):
        self._create_staff('unenrolled_pub', [ROLE_PUBLISHER], enroll_mfa=False)
        client = APIClient()

        # Password login returns mfa_setup_required token
        login_res = client.post(
            '/api/cms/auth/login/',
            {'username': 'unenrolled_pub', 'password': self.password},
            format='json',
        )
        self.assertEqual(login_res.status_code, 200)
        data = login_res.json()
        self.assertTrue(data['mfa_setup_required'])
        self.assertEqual(data['token_type'], 'mfa_setup')

        # Operational Studio endpoint rejects mfa_setup token cleanly (401/403)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {data['access']}")
        self.assertEqual(client.get('/api/cms/studio/dashboard/').status_code, 401)
        # /auth/me remains reachable to guide UI to MFA screen
        self.assertEqual(client.get('/api/cms/auth/me/').status_code, 200)

        # Enroll returns QR SVG + valid secret
        enroll_res = client.post('/api/cms/auth/mfa/enroll/', {}, format='json')
        self.assertEqual(enroll_res.status_code, 200)
        enroll = enroll_res.json()
        self.assertTrue(enroll['qr_svg'].startswith('<svg'))

        # Verify with valid 6-digit TOTP code -> returns full operational tokens + 8 recovery codes
        code = _totp_at(enroll['secret'], int(time.time()) // 30)
        verify_res = client.post('/api/cms/auth/mfa/verify/', {'code': code}, format='json')
        self.assertEqual(verify_res.status_code, 200, verify_res.content)
        full_tokens = verify_res.json()
        self.assertEqual(full_tokens['token_type'], 'access')
        self.assertEqual(len(full_tokens['backup_codes']), 8)

        # Now full operational Studio endpoint succeeds
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {full_tokens['access']}")
        dash_res = client.get('/api/cms/studio/dashboard/')
        self.assertEqual(dash_res.status_code, 200)

        # Single-use recovery code works on subsequent login, then cannot be reused
        client2 = APIClient()
        code_res = client2.post(
            '/api/cms/auth/login/',
            {'username': 'unenrolled_pub', 'password': self.password, 'totp_code': full_tokens['backup_codes'][0]},
            format='json',
        )
        self.assertEqual(code_res.status_code, 200)
        reuse_res = client2.post(
            '/api/cms/auth/login/',
            {'username': 'unenrolled_pub', 'password': self.password, 'totp_code': full_tokens['backup_codes'][0]},
            format='json',
        )
        self.assertEqual(reuse_res.status_code, 401)

    def test_fail_closed_session_revocation_during_redis_outage(self):
        self._create_staff('writer_redis', [ROLE_CONTENT_WRITER], enroll_mfa=False)
        client, tokens = self._auth_client('writer_redis')
        self.assertEqual(client.get('/api/cms/studio/dashboard/').status_code, 200)

        # Simulate Redis unavailable when revoking & authenticating
        with patch('cms.auth.get_redis_connection', side_effect=ConnectionError('Redis offline')):
            logout_res = client.post('/api/cms/auth/logout/', {'refresh': tokens['refresh']}, format='json')
            self.assertEqual(logout_res.status_code, 200)
            # Token MUST still be rejected fail-closed via DB UserSessionRecord!
            self.assertEqual(client.get('/api/cms/studio/dashboard/').status_code, 401)
            self.assertEqual(client.post('/api/cms/auth/refresh/', {'refresh': tokens['refresh']}, format='json').status_code, 401)

    def test_role_matrix_reviewer_seo_restriction_and_multi_role_override_alerts(self):
        writer = self._create_staff('w1', [ROLE_CONTENT_WRITER], enroll_mfa=False)
        reviewer = self._create_staff('rev1', [ROLE_DATA_REVIEWER])
        seo = self._create_staff('seo1', [ROLE_SEO_MANAGER])
        multi = self._create_staff('multi_pr', [ROLE_CONTENT_WRITER, ROLE_DATA_REVIEWER, ROLE_PUBLISHER])
        admin1 = self._create_staff('sadmin1', [ROLE_SUPER_ADMIN])
        admin2 = self._create_staff('sadmin2', [ROLE_SUPER_ADMIN])
        analyst = self._create_staff('analyst1', [ROLE_ANALYST], enroll_mfa=False)

        c_writer, _ = self._auth_client('w1')
        c_rev, _ = self._auth_client('rev1')
        c_seo, _ = self._auth_client('seo1')
        c_multi, _ = self._auth_client('multi_pr')
        c_admin1, _ = self._auth_client('sadmin1')
        c_analyst, _ = self._auth_client('analyst1')

        # Analyst cannot create articles or read raw audit logs CSV
        self.assertEqual(c_analyst.get('/api/cms/studio/dashboard/').status_code, 200)
        self.assertEqual(c_analyst.post('/api/cms/studio/articles/', {'title': 'Nope'}, format='json').status_code, 403)
        self.assertEqual(c_analyst.get('/api/cms/studio/audit-logs/').status_code, 403)

        # Multi-role user creates a draft and Writer edits it -> BOTH are contributors!
        art = c_multi.post(
            '/api/cms/studio/articles/',
            {
                'title': 'Multi Role Separation Check',
                'slug': 'multi-role-sep-check',
                'description': 'Test description',
                'body_blocks': [{'type': 'paragraph', 'text': 'Initial line.'}],
            },
            format='json',
        ).json()
        art_id = art['id']
        rev_id = art['working_revision']['id']

        # Writer edits & submits it so submitted_by == writer, but created_by == multi
        c_writer.patch(
            f'/api/cms/studio/articles/{art_id}/revisions/{rev_id}/',
            {'expected_draft_version': 1, 'description': 'Writer updated description'},
            format='json',
        )
        self.assertEqual(c_writer.post(f'/api/cms/studio/articles/{art_id}/revisions/{rev_id}/submit/').status_code, 200)

        # Multi-role user CANNOT self-approve despite NOT being submitter (blocked via created_by/edited_by)
        self.assertEqual(c_multi.post(f'/api/cms/studio/articles/{art_id}/revisions/{rev_id}/approve/').status_code, 403)

        # Reviewer approves cleanly
        self.assertEqual(c_rev.post(f'/api/cms/studio/articles/{art_id}/revisions/{rev_id}/approve/').status_code, 200)

        # Strict Separation: Data Reviewer and SEO Manager CANNOT publish (403)
        self.assertEqual(
            c_rev.post(f'/api/cms/studio/articles/{art_id}/publish/', {'revision_id': rev_id}, format='json').status_code,
            403,
        )
        self.assertEqual(
            c_seo.post(f'/api/cms/studio/articles/{art_id}/publish/', {'revision_id': rev_id}, format='json').status_code,
            403,
        )

        # Multi-role user ALSO cannot publish their own authored article even though Writer submitted it (403)
        self.assertEqual(
            c_multi.post(f'/api/cms/studio/articles/{art_id}/publish/', {'revision_id': rev_id}, format='json').status_code,
            403,
        )

        # Super Admin break-glass override on self-authored revision
        admin_art = c_admin1.post(
            '/api/cms/studio/articles/',
            {
                'title': 'Admin Emergency Article',
                'slug': 'admin-emergency-art',
                'description': 'Urgent release',
                'body_blocks': [{'type': 'paragraph', 'text': 'Urgent facts'}],
            },
            format='json',
        ).json()
        a_id = admin_art['id']
        r_id = admin_art['working_revision']['id']
        c_admin1.post(f'/api/cms/studio/articles/{a_id}/revisions/{r_id}/submit/')

        # Blocked without override_reason
        self.assertEqual(c_admin1.post(f'/api/cms/studio/articles/{a_id}/revisions/{r_id}/approve/', {}, format='json').status_code, 403)
        # Allowed with override_reason -> logs CRITICAL + notifies admin2 (peer Super Admin)
        ov_res = c_admin1.post(
            f'/api/cms/studio/articles/{a_id}/revisions/{r_id}/approve/',
            {'override_reason': 'Urgent exam notice deadline'},
            format='json',
        )
        self.assertEqual(ov_res.status_code, 200)
        self.assertTrue(
            CMSNotification.objects.filter(recipient=admin2, severity='critical').exists()
        )
        self.assertFalse(
            CMSNotification.objects.filter(recipient=admin1, title__icontains='Emergency Super Admin Approval Override').exists()
        )

    def test_regional_scoping_enforced_across_dashboard_search_and_tasks(self):
        self._create_staff('kerala_ed', [ROLE_DATA_EDITOR], enroll_mfa=False, all_states=False, allowed_states=['Kerala'])
        c_ke, _ = self._auth_client('kerala_ed')

        dash = c_ke.get('/api/cms/studio/dashboard/').json()
        self.assertEqual(dash['kpis']['total_colleges'], 1)
        self.assertEqual([r['region'] for r in dash['region_breakdown']], ['Kerala'])
        self.assertEqual(c_ke.get('/api/cms/studio/dashboard/?region=Karnataka').status_code, 403)

        search_res = c_ke.get('/api/cms/studio/search/?q=e').json()
        college_names = [c['name'] for c in search_res['colleges']]
        self.assertIn('CET Trivandrum', college_names)
        self.assertNotIn('RVCE Bangalore', college_names)

        self.assertEqual(
            c_ke.post('/api/cms/studio/tasks/', {'title': 'Edit Bangalore', 'target_state': 'Karnataka'}, format='json').status_code,
            403,
        )
        self.assertEqual(
            c_ke.post('/api/cms/studio/tasks/', {'title': 'Edit Trivandrum', 'target_state': 'Kerala'}, format='json').status_code,
            201,
        )

    def test_invitation_workflow_invariants_and_formula_safe_csv_export(self):
        self._create_staff('admin_main', [ROLE_SUPER_ADMIN])
        c_admin, _ = self._auth_client('admin_main')

        # Invite a Kerala Data Editor
        inv_res = c_admin.post(
            '/api/cms/studio/users/invite/',
            {'email': 'new_ed@pathup.in', 'roles': [ROLE_DATA_EDITOR], 'all_states': False, 'allowed_states': ['Kerala']},
            format='json',
        )
        self.assertEqual(inv_res.status_code, 201)
        inv_token = inv_res.json()['invite_token']

        anon = APIClient()
        acc_res = anon.post(
            '/api/cms/auth/invitations/accept/',
            {'token': inv_token, 'username': 'new_kerala_ed', 'password': 'StrongInvite#2026!'},
            format='json',
        )
        self.assertEqual(acc_res.status_code, 201)
        self.assertEqual(acc_res.json()['user']['scope']['allowed_states'], ['Kerala'])

        # Attempt to set allow_reviewer_publish=True via settings is forcefully locked to False
        set_res = c_admin.patch(
            '/api/cms/studio/settings/',
            {'settings': {'workflow': {'allow_reviewer_publish': True}}, 'role_matrix': {'analyst': {'colleges': True}}},
            format='json',
        )
        self.assertEqual(set_res.status_code, 200)
        self.assertFalse(set_res.json()['settings']['workflow']['allow_reviewer_publish'])
        self.assertFalse(set_res.json()['role_matrix']['analyst']['colleges'])

        # Audit log CSV formula injection check
        EditorialAuditLog.objects.create(
            actor_username='=CMD|"/c calc"!A0',
            actor_role='tester',
            action='test_formula_guard',
            reason='+SUM(1,2)',
        )
        csv_res = c_admin.get('/api/cms/studio/audit-logs/export/')
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn('text/csv', csv_res['Content-Type'])
        body_text = b''.join(csv_res.streaming_content).decode('utf-8')
        self.assertIn("'=CMD", body_text)
        self.assertIn("'+SUM(1,2)", body_text)
