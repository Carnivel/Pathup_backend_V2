from django.test import TestCase, Client
from campus.models import Institution, AcademicBatch, CampusStudent, InstitutionDemoLead


class CampusAttendanceAPITests(TestCase):
    def setUp(self):
        self.client = Client()
        self.inst = Institution.objects.create(
            name='Model Engineering College', code='MEC-KOC', city='Kochi', state='Kerala'
        )
        self.batch = AcademicBatch.objects.create(
            institution=self.inst, name='B.Tech CSE Sem 3', department='CSE', academic_year='2026-27'
        )
        self.s1 = CampusStudent.objects.create(batch=self.batch, roll_number='CSE01', full_name='Aarav Nair')
        self.s2 = CampusStudent.objects.create(batch=self.batch, roll_number='CSE02', full_name='Diya Menon')

    def test_mark_attendance_and_shortage_calculation(self):
        # Session 1: s1 Present, s2 Absent -> s1=100%, s2=0% (shortage)
        res = self.client.post(
            '/api/campus/attendance/mark/',
            {
                'batch_id': self.batch.id,
                'date': '2026-11-28',
                'subject_name': 'Data Structures',
                'period_label': 'Period 1',
                'records': [
                    {'student_id': self.s1.id, 'status': 'Present'},
                    {'student_id': self.s2.id, 'status': 'Absent'},
                ],
            },
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 201)
        data = res.json()
        self.assertEqual(data['summary']['shortage_count'], 1)
        roster_map = {r['roll_number']: r for r in data['summary']['roster']}
        self.assertEqual(roster_map['CSE01']['attendance_pct'], 100.0)
        self.assertFalse(roster_map['CSE01']['below_threshold'])
        self.assertEqual(roster_map['CSE02']['attendance_pct'], 0.0)
        self.assertTrue(roster_map['CSE02']['below_threshold'])

    def test_rejects_foreign_student_in_batch(self):
        other_batch = AcademicBatch.objects.create(institution=self.inst, name='ECE Sem 3', academic_year='2026-27')
        foreign_student = CampusStudent.objects.create(batch=other_batch, roll_number='ECE01', full_name='Rohan')
        res = self.client.post(
            '/api/campus/attendance/mark/',
            {
                'batch_id': self.batch.id,
                'date': '2026-11-28',
                'subject_name': 'OS',
                'records': [{'student_id': foreign_student.id, 'status': 'Present'}],
            },
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 400)

    def test_csv_export_and_demo_lead(self):
        csv_res = self.client.get(f'/api/campus/attendance/export/?batch_id={self.batch.id}')
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn('text/csv', csv_res['Content-Type'])

        lead_res = self.client.post(
            '/api/campus/leads/',
            {
                'institution_name': 'ABC Polytechnic',
                'contact_name': 'Prof. Kumar',
                'email': 'kumar@abc.edu.in',
                'phone': '9876543210',
                'institution_type': 'College',
            },
            content_type='application/json',
        )
        self.assertEqual(lead_res.status_code, 201)
        self.assertEqual(InstitutionDemoLead.objects.count(), 1)
