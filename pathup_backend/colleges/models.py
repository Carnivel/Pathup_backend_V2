from decimal import Decimal, ROUND_HALF_UP
from django.db import models
from django.utils.text import slugify
from .image_utils import optimize_image


FEE_STATUS_CHOICES = [
    ('known', 'Known'),
    ('confirmed_zero', 'Confirmed Zero Fee'),
    ('unknown', 'Unknown'),
    ('on_enquiry', 'Fee on Enquiry'),
]

HOSTEL_STATUS_CHOICES = [
    ('known', 'Known'),
    ('confirmed_zero', 'Confirmed Zero'),
    ('unknown', 'Unknown'),
    ('not_applicable', 'Not Applicable'),
]

BILLING_PERIOD_CHOICES = [
    ('per_year', 'Per Year'),
    ('per_semester', 'Per Semester'),
    ('total_program', 'Total Program'),
    ('one_time', 'One Time'),
]


def compute_normalized_annual_tuition(amount, billing_period='per_year', duration_years=None):
    """
    Normalize a raw fee figure into an annual INR Decimal equivalent for consistent
    cross-college comparison and sorting. Returns None when amount is None.
    """
    if amount is None:
        return None
    dec_amount = Decimal(str(amount))
    if dec_amount < Decimal('0'):
        return None
    if dec_amount == Decimal('0'):
        return Decimal('0.00')
    if billing_period == 'per_semester':
        return (dec_amount * Decimal('2')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if billing_period in ('total_program', 'one_time'):
        dur = Decimal(str(duration_years or 1))
        if dur <= Decimal('0'):
            dur = Decimal('1')
        return (dec_amount / dur).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return dec_amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

class University(models.Model):
    name = models.CharField(max_length=255, db_index=True)
    location = models.CharField(max_length=255, blank=True, null=True)
    established_year = models.IntegerField(blank=True, null=True)

    class Meta:
        ordering = ['name']
        verbose_name_plural = 'Universities'

    def __str__(self):
        return self.name

class Facility(models.Model):
    name = models.CharField(max_length=100, unique=True)
    
    class Meta:
        ordering = ['name']
        verbose_name_plural = 'Facilities'

    def __str__(self):
        return self.name

class Accreditation(models.Model):
    body_name = models.CharField(max_length=100) # e.g. NAAC, NBA
    grade = models.CharField(max_length=50) # e.g. A++, A
    
    class Meta:
        ordering = ['body_name', 'grade']

    def __str__(self):
        return f"{self.body_name} - {self.grade}"

class EntranceExam(models.Model):
    name = models.CharField(max_length=100, unique=True, db_index=True)
    description = models.TextField(blank=True, null=True)
    slug = models.SlugField(max_length=255, unique=True, blank=True, null=True, db_index=True)

    class Meta:
        ordering = ['name']

    def save(self, *args, **kwargs):
        if not self.slug:
            base_slug = slugify(self.name)
            slug = base_slug
            counter = 1
            while EntranceExam.objects.filter(slug=slug).exists():
                slug = f"{base_slug}-{counter}"
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name

class Stream(models.Model):
    name = models.CharField(max_length=100, unique=True, db_index=True) # e.g. Engineering, Arts
    slug = models.SlugField(max_length=255, unique=True, blank=True, null=True, db_index=True)

    class Meta:
        ordering = ['name']

    def save(self, *args, **kwargs):
        if not self.slug:
            base_slug = slugify(self.name)
            slug = base_slug
            counter = 1
            while Stream.objects.filter(slug=slug).exists():
                slug = f"{base_slug}-{counter}"
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name

class Specialization(models.Model):
    name = models.CharField(max_length=200, db_index=True)
    stream = models.ForeignKey(Stream, on_delete=models.CASCADE, related_name='specializations', null=True, blank=True)
    slug = models.SlugField(max_length=255, unique=True, blank=True, null=True, db_index=True)

    class Meta:
        ordering = ['name']

    def save(self, *args, **kwargs):
        if not self.slug:
            base_slug = slugify(self.name)
            slug = base_slug
            counter = 1
            while Specialization.objects.filter(slug=slug).exists():
                slug = f"{base_slug}-{counter}"
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.stream.name})"

class Degree(models.Model):
    name = models.CharField(max_length=50, unique=True, db_index=True) # e.g. B.Tech, MBA
    slug = models.SlugField(max_length=255, unique=True, blank=True, null=True, db_index=True)

    class Meta:
        ordering = ['name']

    def save(self, *args, **kwargs):
        if not self.slug:
            base_slug = slugify(self.name)
            slug = base_slug
            counter = 1
            while Degree.objects.filter(slug=slug).exists():
                slug = f"{base_slug}-{counter}"
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name

class Course(models.Model):
    degree = models.ForeignKey(Degree, on_delete=models.CASCADE, related_name='courses', null=True, blank=True)
    specialization = models.ForeignKey(Specialization, on_delete=models.CASCADE, related_name='courses', null=True, blank=True)
    duration_years = models.DecimalField(max_digits=4, decimal_places=1, default=4.0) # e.g., 4.0 or 3.5
    slug = models.SlugField(max_length=255, unique=True, blank=True, null=True, db_index=True)
    overview_summary = models.TextField(blank=True, default='')
    eligibility_summary = models.TextField(blank=True, default='')
    career_outcomes = models.JSONField(default=list, blank=True)
    is_archived = models.BooleanField(default=False, db_index=True)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['degree__name', 'specialization__name']
        unique_together = ('degree', 'specialization')

    def save(self, *args, **kwargs):
        if not self.slug:
            deg = self.degree.name if self.degree else 'course'
            spec = self.specialization.name if self.specialization else 'general'
            base_slug = slugify(f"{deg} {spec}") or 'course'
            slug = base_slug
            counter = 1
            while Course.objects.filter(slug=slug).exists():
                slug = f"{base_slug}-{counter}"
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)

    def __str__(self):
        deg = self.degree.name if self.degree else ''
        spec = self.specialization.name if self.specialization else ''
        return f"{deg} in {spec}".strip()


class CoursePublicMapping(models.Model):
    """Maps legacy public numeric /courses/[1..N] IDs and canonical slugs onto Core Course rows."""
    public_course_id = models.PositiveIntegerField(unique=True)
    canonical_slug = models.SlugField(max_length=255, unique=True, db_index=True)
    primary_course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name='public_mappings')
    display_name_override = models.CharField(max_length=255, blank=True, default='')
    stream_slug = models.CharField(max_length=80, blank=True, default='', db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['public_course_id']

    def __str__(self):
        return f"#{self.public_course_id} {self.canonical_slug} -> {self.primary_course}"


class CourseAlias(models.Model):
    """Links normalized duplicate Course rows to their canonical primary Course."""
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='alias_entries')
    duplicate_of = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='aliases')
    alias_slug = models.SlugField(max_length=255, unique=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['alias_slug']

    def __str__(self):
        return f"{self.alias_slug} -> {self.duplicate_of_id}"


class PublishedCollegeManager(models.Manager):
    """Custom manager that returns only completed/published, non-archived colleges for public APIs."""
    def get_queryset(self):
        return super().get_queryset().filter(status='completed', is_archived=False)


class College(models.Model):
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('completed', 'Completed'),
    ]

    GOVT_OR_PVT_CHOICES = [
        ('Government', 'Government'),
        ('Private', 'Private'),
        ('Aided', 'Aided'),
    ]

    name = models.CharField(max_length=255, db_index=True)
    aicte_id = models.CharField(max_length=50, unique=True, blank=True, null=True, db_index=True)
    city = models.CharField(max_length=100, db_index=True, default='')
    district = models.CharField(max_length=100, db_index=True, blank=True, null=True)
    state = models.CharField(max_length=100, db_index=True, default='')
    country = models.CharField(max_length=100, default="India")
    address_line = models.TextField(blank=True, default='')
    latitude = models.DecimalField(max_digits=9, decimal_places=6, blank=True, null=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, blank=True, null=True)

    established_year = models.IntegerField(blank=True, null=True)
    university = models.ForeignKey(University, on_delete=models.SET_NULL, null=True, blank=True, related_name='colleges')

    ownership_type = models.CharField(max_length=50, choices=GOVT_OR_PVT_CHOICES, db_index=True, default='Private')
    description = models.TextField(blank=True, default='')

    nirf_rank = models.PositiveIntegerField(blank=True, null=True, db_index=True)
    nirf_year = models.PositiveSmallIntegerField(blank=True, null=True)
    nirf_category = models.CharField(max_length=80, blank=True, default='')

    website_url = models.URLField(max_length=500, blank=True, null=True)
    email = models.EmailField(blank=True, null=True)
    phone_number = models.CharField(max_length=50, blank=True, null=True)

    admissions_info = models.JSONField(default=dict, blank=True)
    scholarships_info = models.JSONField(default=list, blank=True)
    college_faqs = models.JSONField(default=list, blank=True)
    placement_rate = models.DecimalField(max_digits=5, decimal_places=2, blank=True, null=True, help_text="Overall college placement percentage (0-100)")
    average_salary = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    highest_salary = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    placement_year = models.CharField(max_length=16, blank=True, default='')
    major_recruiters = models.TextField(blank=True, default='', help_text="Comma-separated top recruiter names")
    placement_image_url = models.URLField(max_length=500, blank=True, default='', help_text="Optional placement highlight/report image URL")
    seo_title = models.CharField(max_length=255, blank=True, default='')
    seo_description = models.CharField(max_length=320, blank=True, default='')

    rating = models.DecimalField(max_digits=3, decimal_places=1, blank=True, null=True, db_index=True)
    slug = models.SlugField(max_length=255, unique=True, blank=True, null=True, db_index=True)

    logo = models.ImageField(upload_to='colleges/logos/', blank=True, null=True, help_text="Upload the college logo here.")

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft', db_index=True)
    is_archived = models.BooleanField(default=False, db_index=True)
    archived_at = models.DateTimeField(blank=True, null=True)
    last_verified_at = models.DateTimeField(blank=True, null=True, db_index=True)
    next_review_date = models.DateField(blank=True, null=True, db_index=True)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    # Relationships
    accreditations = models.ManyToManyField(Accreditation, blank=True, related_name='colleges')
    facilities = models.ManyToManyField(Facility, blank=True, related_name='colleges')

    # Managers — 'objects' stays default so existing code doesn't break
    objects = models.Manager()
    published = PublishedCollegeManager()

    class Meta:
        ordering = ['name']
        indexes = [
            models.Index(fields=['name']),
            models.Index(fields=['state']),
            models.Index(fields=['status']),
            models.Index(fields=['status', 'is_archived', 'state'], name='col_pub_state_idx'),
            models.Index(fields=['status', 'is_archived', 'city'], name='col_pub_city_idx'),
            models.Index(fields=['status', 'is_archived', 'ownership_type'], name='col_pub_owner_idx'),
            models.Index(fields=['updated_at'], name='col_updated_idx'),
        ]

    def save(self, *args, **kwargs):
        if not self.slug:
            base_slug = slugify(self.name)
            slug = base_slug
            counter = 1
            while College.objects.filter(slug=slug).exists():
                slug = f"{base_slug}-{counter}"
                counter += 1
            self.slug = slug

        # Auto-optimize logo: resize to 200x200 square, convert to WebP, name with college slug
        if self.logo and hasattr(self.logo, 'file'):
            result = optimize_image(self.logo, max_size=(200, 200), quality=85, is_logo=True)
            if result:
                _, new_content = result
                college_slug = self.slug or slugify(self.name)
                new_name = f"{college_slug}-logo.webp"
                self.logo.save(new_name, new_content, save=False)

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} - {self.city}, {self.state}"

class CollegeImage(models.Model):
    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name='images')
    image = models.ImageField(upload_to='colleges/images/')
    caption = models.CharField(max_length=255, blank=True, null=True)
    is_primary = models.BooleanField(default=False)
    display_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-is_primary', 'display_order', 'id']

    def save(self, *args, **kwargs):
        # Auto-optimize gallery images: resize to max 1200x800, convert to WebP
        # Auto-name with college slug + image number
        if self.image and hasattr(self.image, 'file'):
            result = optimize_image(self.image, max_size=(1200, 800), quality=80, is_logo=False)
            if result:
                _, new_content = result
                college_slug = self.college.slug or slugify(self.college.name)
                # Count existing images for this college to generate a sequential number
                existing_count = CollegeImage.objects.filter(college=self.college).exclude(pk=self.pk).count()
                img_number = existing_count + 1
                new_name = f"{college_slug}-{img_number}.webp"
                self.image.save(new_name, new_content, save=False)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Image for {self.college.name}"

class CollegeVideo(models.Model):
    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name='videos')
    video_url = models.URLField(max_length=500, help_text="Enter the full YouTube video URL")
    title = models.CharField(max_length=255, blank=True, null=True, help_text="Optional title for the video")

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f"Video for {self.college.name}"

class CollegeCourse(models.Model):
    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name='offered_courses', null=True, blank=True)
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='colleges_offering', null=True, blank=True)
    aicte_id = models.CharField(max_length=50, blank=True, null=True, db_index=True)

    seat_intake = models.IntegerField(blank=True, null=True)
    entrance_exam = models.ForeignKey(EntranceExam, on_delete=models.SET_NULL, null=True, blank=True, related_name='required_for_courses')
    entrance_exam_requirements = models.TextField(blank=True, null=True)
    cutoff_rank = models.CharField(max_length=100, blank=True, null=True)

    course_duration = models.DecimalField(max_digits=4, decimal_places=1, blank=True, null=True, help_text="Duration in years")
    study_mode = models.CharField(max_length=30, blank=True, default='Full-Time')

    tuition_fee = models.DecimalField(max_digits=12, decimal_places=2, help_text="Cached tuition fee (null if unknown)", db_index=True, blank=True, null=True, default=None)
    hostel_fee = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="Cached hostel fee")
    tuition_status = models.CharField(max_length=20, choices=FEE_STATUS_CHOICES, default='unknown', db_index=True)
    hostel_status = models.CharField(max_length=20, choices=HOSTEL_STATUS_CHOICES, default='unknown')
    fee_billing_period = models.CharField(max_length=20, choices=BILLING_PERIOD_CHOICES, default='per_year')
    fee_academic_year = models.CharField(max_length=16, blank=True, default='')
    normalized_annual_tuition = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, db_index=True)

    placement_rate = models.DecimalField(max_digits=5, decimal_places=2, blank=True, null=True, help_text="0-100 percentage")
    average_salary = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    highest_salary = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    is_offered = models.BooleanField(default=True, db_index=True)
    version = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('college', 'course')
        ordering = ['college__name', 'course__degree__name']
        indexes = [
            models.Index(fields=['tuition_fee']),
            models.Index(fields=['college', 'is_offered'], name='cc_col_offered_idx'),
            models.Index(fields=['tuition_status', 'normalized_annual_tuition'], name='cc_fee_norm_idx'),
        ]

    def __str__(self):
        return f"{self.college.name if self.college else 'N/A'} - {self.course}"

    def save(self, *args, **kwargs):
        if self.tuition_fee is not None and Decimal(str(self.tuition_fee)) > Decimal('0'):
            if self.tuition_status == 'unknown':
                self.tuition_status = 'known'
            dur = self.course_duration or (self.course.duration_years if self.course else Decimal('4.0'))
            self.normalized_annual_tuition = compute_normalized_annual_tuition(
                self.tuition_fee,
                self.fee_billing_period or 'per_year',
                dur,
            )
        elif self.tuition_status in ('unknown', 'on_enquiry'):
            self.tuition_fee = None
            self.normalized_annual_tuition = None
        super().save(*args, **kwargs)


class OfferingFeeSchedule(models.Model):
    """Academic-year and billing-period ledger tied to an immutable CollegeCourse offering."""
    college_course = models.ForeignKey(CollegeCourse, on_delete=models.CASCADE, related_name='fee_schedules')
    academic_year = models.CharField(max_length=16, db_index=True)
    billing_period = models.CharField(max_length=20, choices=BILLING_PERIOD_CHOICES, default='per_year')
    tuition_status = models.CharField(max_length=20, choices=FEE_STATUS_CHOICES, default='unknown', db_index=True)
    tuition_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    hostel_status = models.CharField(max_length=20, choices=HOSTEL_STATUS_CHOICES, default='unknown')
    hostel_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    development_fee = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    exam_fee = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    other_fee = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    normalized_annual_tuition = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, db_index=True)
    is_current = models.BooleanField(default=True, db_index=True)
    source_url = models.URLField(max_length=500, blank=True, default='')
    source_proposal_id = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_current', '-academic_year', '-updated_at']
        constraints = [
            models.UniqueConstraint(fields=['college_course', 'academic_year'], name='uniq_fee_sched_cc_year'),
        ]
        indexes = [
            models.Index(fields=['college_course', 'is_current'], name='fee_sched_curr_idx'),
        ]

    def __str__(self):
        return f"FeeSchedule #{self.college_course_id} [{self.academic_year}: {self.tuition_status}]"


class SystemVersionCounter(models.Model):
    """Durable namespace version counter backed in MySQL + synced to Redis for fail-safe cache invalidation."""
    namespace = models.CharField(max_length=64, primary_key=True)
    version = models.PositiveBigIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.namespace}:v{self.version}"

class Skill(models.Model):
    skill_name = models.CharField(max_length=200, db_index=True)
    description = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['skill_name']

    def __str__(self):
        return self.skill_name

class Career(models.Model):
    career_name = models.CharField(max_length=200, db_index=True)
    slug = models.SlugField(max_length=255, unique=True, blank=True, null=True, db_index=True)
    description = models.TextField(blank=True, null=True)
    industry_sector = models.CharField(max_length=200, blank=True, null=True)
    average_salary_range = models.CharField(max_length=150, blank=True, null=True)
    demand_growth_rate = models.CharField(max_length=100, blank=True, null=True)
    future_outlook = models.TextField(blank=True, null=True)
    
    courses = models.ManyToManyField('Course', related_name='careers', blank=True)
    skills = models.ManyToManyField('Skill', related_name='careers', blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['career_name']

    def save(self, *args, **kwargs):
        if not self.slug:
            base_slug = slugify(self.career_name)
            slug = base_slug
            counter = 1
            while Career.objects.filter(slug=slug).exists():
                slug = f"{base_slug}-{counter}"
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)

    def __str__(self):
        return self.career_name

class Job(models.Model):
    job_title = models.CharField(max_length=200, db_index=True)
    associated_career = models.ForeignKey(Career, on_delete=models.CASCADE, related_name='jobs', null=True, blank=True)
    average_salary_range = models.CharField(max_length=150, blank=True, null=True)
    industry_demand_level = models.CharField(max_length=100, blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['job_title']

    def __str__(self):
        return self.job_title

class Placement(models.Model):
    college_course = models.ForeignKey(CollegeCourse, on_delete=models.CASCADE, related_name='placements', null=True, blank=True)
    average_salary = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    highest_salary = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    placement_percentage = models.DecimalField(max_digits=5, decimal_places=2, blank=True, null=True, help_text="0-100 percentage")
    major_recruiters = models.TextField(blank=True, null=True, help_text="Comma-separated company names")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-placement_percentage']

    def __str__(self):
        return f"Placements for {self.college_course}"

class StudentReview(models.Model):
    ROLE_CHOICES = [
        ('Student', 'Student'),
        ('Alumni', 'Alumni'),
    ]

    college_reference = models.ForeignKey(College, on_delete=models.CASCADE, related_name='reviews', null=True, blank=True)
    course_reference = models.ForeignKey(Course, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviews')
    
    rating_score = models.DecimalField(max_digits=3, decimal_places=1, help_text="Overall rating", db_index=True, default=0.0)
    rating_faculty = models.DecimalField(max_digits=3, decimal_places=1, blank=True, null=True)
    rating_placement = models.DecimalField(max_digits=3, decimal_places=1, blank=True, null=True)
    rating_infrastructure = models.DecimalField(max_digits=3, decimal_places=1, blank=True, null=True)
    rating_campus_life = models.DecimalField(max_digits=3, decimal_places=1, blank=True, null=True)
    
    review_text = models.TextField(default='')
    reviewer_role = models.CharField(max_length=50, choices=ROLE_CHOICES, default='Student')
    year_of_study_or_graduation = models.IntegerField(blank=True, null=True)
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Review for {self.college_reference.name} by {self.reviewer_role}"


class ExamCutoff(models.Model):
    CATEGORY_CHOICES = [
        ('OPEN', 'OPEN'),
        ('EWS', 'EWS'),
        ('OBC-NCL', 'OBC-NCL'),
        ('SC', 'SC'),
        ('ST', 'ST'),
        ('OPEN-PwD', 'OPEN (PwD)'),
        ('EWS-PwD', 'EWS (PwD)'),
        ('OBC-NCL-PwD', 'OBC-NCL (PwD)'),
        ('SC-PwD', 'SC (PwD)'),
        ('ST-PwD', 'ST (PwD)'),
    ]
    GENDER_CHOICES = [
        ('Gender-Neutral', 'Gender-Neutral'),
        ('Female-only', 'Female-only'),
    ]
    QUOTA_CHOICES = [
        ('AI', 'All India'),
        ('HS', 'Home State'),
        ('OS', 'Other State'),
    ]

    college_course = models.ForeignKey(CollegeCourse, on_delete=models.CASCADE, related_name='cutoffs')
    entrance_exam = models.ForeignKey(EntranceExam, on_delete=models.CASCADE, related_name='cutoffs')
    year = models.PositiveIntegerField(db_index=True)
    round_name = models.CharField(max_length=50, default='Final')
    category = models.CharField(max_length=30, choices=CATEGORY_CHOICES, default='OPEN', db_index=True)
    gender = models.CharField(max_length=25, choices=GENDER_CHOICES, default='Gender-Neutral', db_index=True)
    quota = models.CharField(max_length=10, choices=QUOTA_CHOICES, default='AI', db_index=True)
    opening_rank = models.PositiveIntegerField(blank=True, null=True)
    closing_rank = models.PositiveIntegerField(db_index=True)

    class Meta:
        ordering = ['-year', 'closing_rank']
        indexes = [
            models.Index(fields=['entrance_exam', 'category', 'gender', 'closing_rank']),
            models.Index(fields=['college_course', 'year']),
        ]

    def __str__(self):
        return f"{self.college_course} | {self.entrance_exam.name} {self.year} ({self.category}): {self.closing_rank}"


class CollegeCorrectionReport(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('reviewed', 'Reviewed'),
        ('resolved', 'Resolved'),
    ]

    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name='correction_reports')
    field_name = models.CharField(max_length=100)
    current_value = models.CharField(max_length=255, blank=True, default='')
    suggested_value = models.CharField(max_length=255)
    source_url = models.URLField(max_length=500, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    reporter_email = models.EmailField(blank=True, default='')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Correction ({self.field_name}) for {self.college.name} [{self.status}]"
