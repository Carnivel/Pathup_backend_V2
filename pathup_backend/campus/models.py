from django.db import models
from django.utils.text import slugify


class Institution(models.Model):
    TYPE_CHOICES = [
        ('College', 'College'),
        ('School', 'School'),
        ('Coaching', 'Coaching Institute'),
    ]

    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True, blank=True)
    code = models.CharField(max_length=40, unique=True)
    city = models.CharField(max_length=100, default='')
    state = models.CharField(max_length=100, default='')
    institution_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='College')
    min_attendance_pct = models.DecimalField(max_digits=5, decimal_places=2, default=75.00)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.name)
            slug = base
            counter = 1
            while Institution.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base}-{counter}"
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.code})"


class AcademicBatch(models.Model):
    institution = models.ForeignKey(Institution, on_delete=models.CASCADE, related_name='batches')
    name = models.CharField(max_length=150)
    department = models.CharField(max_length=150, blank=True, default='')
    academic_year = models.CharField(max_length=20, default='2026-27')

    class Meta:
        ordering = ['institution__name', 'name']
        unique_together = ('institution', 'name', 'academic_year')

    def __str__(self):
        return f"{self.institution.code} - {self.name} ({self.academic_year})"


class CampusStudent(models.Model):
    batch = models.ForeignKey(AcademicBatch, on_delete=models.CASCADE, related_name='students')
    roll_number = models.CharField(max_length=40)
    full_name = models.CharField(max_length=200)
    email = models.EmailField(blank=True, default='')
    phone = models.CharField(max_length=30, blank=True, default='')
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['roll_number', 'full_name']
        unique_together = ('batch', 'roll_number')

    def __str__(self):
        return f"{self.roll_number} - {self.full_name}"


class AttendanceSession(models.Model):
    batch = models.ForeignKey(AcademicBatch, on_delete=models.CASCADE, related_name='attendance_sessions')
    date = models.DateField(db_index=True)
    subject_name = models.CharField(max_length=150)
    period_label = models.CharField(max_length=50, default='Period 1')
    marked_by = models.CharField(max_length=150, blank=True, default='Faculty')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-date', '-created_at']
        unique_together = ('batch', 'date', 'subject_name', 'period_label')

    def __str__(self):
        return f"{self.batch.name} | {self.date} | {self.subject_name} ({self.period_label})"


class AttendanceRecord(models.Model):
    STATUS_CHOICES = [
        ('Present', 'Present'),
        ('Absent', 'Absent'),
        ('Late', 'Late'),
    ]

    session = models.ForeignKey(AttendanceSession, on_delete=models.CASCADE, related_name='records')
    student = models.ForeignKey(CampusStudent, on_delete=models.CASCADE, related_name='attendance_records')
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='Present', db_index=True)
    remarks = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        unique_together = ('session', 'student')

    def __str__(self):
        return f"{self.student.roll_number} -> {self.status}"


class InstitutionDemoLead(models.Model):
    institution_name = models.CharField(max_length=255)
    contact_name = models.CharField(max_length=150)
    email = models.EmailField()
    phone = models.CharField(max_length=30)
    institution_type = models.CharField(max_length=40, default='College')
    student_count = models.CharField(max_length=50, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.institution_name} ({self.contact_name})"
