import os
import sys
import django
from django.db import connection
from django.db.models.signals import post_save, post_delete

# Set up Django environment
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'pathup_backend.settings')
django.setup()

from colleges.models import University, College, Stream, Specialization, Degree, Course, CollegeCourse
from colleges.signals import save_college_signal, delete_college_signal, update_course_signal, update_review_signal

# Runtime safety lock: legacy script disconnects Core signals and writes raw tuition_fee=0.0
if '--force-legacy-bootstrap' not in sys.argv:
    raise RuntimeError(
        "migrate_legacy_data.py is DEPRECATED because it disconnects Core signals and bypasses DataProposal governance. "
        "Use `python manage.py import_colleges --mode=stage` instead, or pass --force-legacy-bootstrap only on an empty DB."
    )

# Disconnect Meilisearch / Cache signals to prevent timeouts during migration
post_save.disconnect(save_college_signal, sender=College)
post_delete.disconnect(delete_college_signal, sender=College)
post_save.disconnect(update_course_signal, sender=CollegeCourse)
post_delete.disconnect(update_course_signal, sender=CollegeCourse)

def migrate():
    if College.objects.exists():
        raise RuntimeError("--force-legacy-bootstrap is only permitted on an empty College table.")
    print("Starting data migration from legacy tables to Django tables (Signals Bypassed)...")

    # 1. Migrate Universities & Colleges
    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM colleges")
        columns = [col[0] for col in cursor.description]
        colleges_rows = [dict(zip(columns, row)) for row in cursor.fetchall()]

    for row in colleges_rows:
        # Create University if it exists in raw data
        univ_name = row.get('affiliated_university')
        university = None
        if univ_name:
            university, _ = University.objects.get_or_create(name=univ_name.strip())
        
        # Create College
        ownership_type = row.get('ownership', 'Private')
        if not ownership_type or ownership_type == '0':
            ownership_type = 'Private'
        
        status = row.get('status')
        if not status:
            status = 'completed'
        
        college, created = College.objects.get_or_create(
            id=row['college_id'],
            defaults={
                'name': row['college_name'],
                'city': row['city'] or '',
                'state': row['state'] or '',
                'established_year': row['established_year'] if row['established_year'] and row['established_year'] > 0 else None,
                'university': university,
                'ownership_type': ownership_type,
                'website_url': row['website'] or '',
                'email': row['email'] or '',
                'phone_number': row['phone'] or '',
                'status': status,
            }
        )
        if created:
            print(f"Created College: {college.name}")
        else:
            print(f"College already exists: {college.name}")

    # 2. Migrate Courses
    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM courses")
        columns = [col[0] for col in cursor.description]
        courses_rows = [dict(zip(columns, row)) for row in cursor.fetchall()]

    course_mapping = {}
    default_stream, _ = Stream.objects.get_or_create(name="Nursing")

    for row in courses_rows:
        course_name = row['course_name']
        degree, _ = Degree.objects.get_or_create(name=course_name.strip())
        
        spec_name = "General"
        if "MSc" in course_name:
            spec_name = "Master of Science"
        elif "BSc" in course_name:
            spec_name = "Bachelor of Science"
        elif "GNM" in course_name:
            spec_name = "General Nursing and Midwifery"

        specialization, _ = Specialization.objects.get_or_create(
            name=spec_name,
            defaults={'stream': default_stream}
        )

        django_course, created = Course.objects.get_or_create(
            degree=degree,
            specialization=specialization,
            defaults={
                'duration_years': 4.0 if "BSc" in course_name else (3.0 if "GNM" in course_name else 2.0)
            }
        )
        course_mapping[row['course_id']] = django_course
        print(f"Mapped course {row['course_name']} to Django Course.")

    # 3. Migrate CollegeCourse relations
    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM college_courses")
        columns = [col[0] for col in cursor.description]
        cc_rows = [dict(zip(columns, row)) for row in cursor.fetchall()]

    for row in cc_rows:
        college_id = row['college_id']
        legacy_course_id = row['course_id']
        
        try:
            college = College.objects.get(id=college_id)
            django_course = course_mapping.get(legacy_course_id)
            if django_course:
                # Handle possible fees None or 0
                fee = row['fees_min'] if row['fees_min'] else 0.0
                
                cc, created = CollegeCourse.objects.get_or_create(
                    college=college,
                    course=django_course,
                    defaults={
                        'tuition_fee': fee,
                        'seat_intake': row['intake'] if row['intake'] else None,
                        'entrance_exam_requirements': row['exam_required'] or '',
                    }
                )
                if created:
                    print(f"Linked College '{college.name}' with Course '{django_course}'")
        except College.DoesNotExist:
            pass

    print("Data migration completed successfully!")

if __name__ == '__main__':
    migrate()
