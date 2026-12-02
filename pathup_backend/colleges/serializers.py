from rest_framework import serializers
from .models import (
    College, CollegeImage, CollegeVideo, Course, CollegeCourse, 
    University, Facility, Accreditation, EntranceExam, Stream, Specialization, Degree,
    Skill, Career, Job, Placement, StudentReview, ExamCutoff, CollegeCorrectionReport
)

class StreamSerializer(serializers.ModelSerializer):
    class Meta:
        model = Stream
        fields = '__all__'

class SpecializationSerializer(serializers.ModelSerializer):
    stream = StreamSerializer(read_only=True)
    class Meta:
        model = Specialization
        fields = '__all__'

class DegreeSerializer(serializers.ModelSerializer):
    class Meta:
        model = Degree
        fields = '__all__'

class CourseSerializer(serializers.ModelSerializer):
    degree = DegreeSerializer(read_only=True)
    specialization = SpecializationSerializer(read_only=True)
    class Meta:
        model = Course
        fields = '__all__'

def extract_offering_fee_info(cc: CollegeCourse) -> dict:
    """
    Canonical student-safe fee metadata extracted from a CollegeCourse offering.
    Never converts 'unknown' / 'on_enquiry' fees into literal 0.
    """
    status_val = getattr(cc, 'tuition_status', 'unknown') or 'unknown'
    period = getattr(cc, 'fee_billing_period', 'per_year') or 'per_year'
    acad_year = getattr(cc, 'fee_academic_year', '') or ''
    raw_val = float(cc.tuition_fee) if cc.tuition_fee is not None else None
    annual_val = float(cc.normalized_annual_tuition) if cc.normalized_annual_tuition is not None else None

    if status_val == 'unknown' and raw_val and raw_val > 0:
        status_val = 'known'
        annual_val = raw_val
    elif status_val == 'confirmed_zero':
        raw_val = 0.0
        annual_val = 0.0
    elif status_val in ('unknown', 'on_enquiry'):
        raw_val = None
        annual_val = None

    return {
        'tuition_status': status_val,
        'billing_period': period,
        'academic_year': acad_year,
        'raw_amount': raw_val,
        'annual_equivalent': annual_val,
    }


class CollegeCourseSerializer(serializers.ModelSerializer):
    course = CourseSerializer(read_only=True)
    entrance_exam_name = serializers.CharField(source='entrance_exam.name', read_only=True, default=None)
    tuition_fee = serializers.SerializerMethodField()
    fee_details = serializers.SerializerMethodField()

    class Meta:
        model = CollegeCourse
        fields = [
            'id', 'course', 'aicte_id', 'seat_intake',
            'entrance_exam', 'entrance_exam_name', 'entrance_exam_requirements',
            'cutoff_rank', 'course_duration', 'study_mode',
            'tuition_fee', 'hostel_fee', 'tuition_status', 'hostel_status',
            'fee_billing_period', 'fee_academic_year', 'normalized_annual_tuition',
            'fee_details', 'placement_rate', 'average_salary', 'highest_salary',
        ]

    def get_tuition_fee(self, obj):
        info = extract_offering_fee_info(obj)
        return info['annual_equivalent']

    def get_fee_details(self, obj):
        return extract_offering_fee_info(obj)


class UniversitySerializer(serializers.ModelSerializer):
    class Meta:
        model = University
        fields = ['id', 'name', 'location', 'established_year']


class AccreditationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Accreditation
        fields = ['id', 'body_name', 'grade']


def compute_reviews_summary(college):
    """Aggregate rating totals and sub-category averages for a College."""
    reviews = list(college.reviews.all())
    if not reviews:
        return {'total_reviews': 0, 'avg_rating': None}

    def _avg(attr):
        vals = [float(getattr(r, attr)) for r in reviews if getattr(r, attr) is not None]
        return round(sum(vals) / len(vals), 1) if vals else None

    return {
        'total_reviews': len(reviews),
        'avg_rating': _avg('rating_score'),
        'avg_faculty': _avg('rating_faculty'),
        'avg_placement': _avg('rating_placement'),
        'avg_infrastructure': _avg('rating_infrastructure'),
        'avg_campus_life': _avg('rating_campus_life'),
    }


def compute_placements_summary(college):
    """Aggregate placement stats prioritizing college-level fields, falling back to Placement/CollegeCourse."""
    offerings = list(college.offered_courses.all())
    placement_rows = [p for cc in offerings for p in cc.placements.all()]

    rates = [float(p.placement_percentage) for p in placement_rows if p.placement_percentage is not None]
    if not rates:
        rates = [float(cc.placement_rate) for cc in offerings if cc.placement_rate is not None]
    college_rate = float(college.placement_rate) if getattr(college, 'placement_rate', None) is not None else None

    avgs = [float(p.average_salary) for p in placement_rows if p.average_salary is not None]
    if not avgs:
        avgs = [float(cc.average_salary) for cc in offerings if cc.average_salary is not None]
    college_avg = float(college.average_salary) if getattr(college, 'average_salary', None) is not None else None

    highs = [float(p.highest_salary) for p in placement_rows if p.highest_salary is not None]
    if not highs:
        highs = [float(cc.highest_salary) for cc in offerings if cc.highest_salary is not None]
    college_high = float(college.highest_salary) if getattr(college, 'highest_salary', None) is not None else None

    recruiters = []
    seen = set()
    if getattr(college, 'major_recruiters', ''):
        for item in college.major_recruiters.split(','):
            name = item.strip()
            if name and name.lower() not in seen:
                seen.add(name.lower())
                recruiters.append(name)
    for p in placement_rows:
        if p.major_recruiters:
            for item in p.major_recruiters.split(','):
                name = item.strip()
                if name and name.lower() not in seen:
                    seen.add(name.lower())
                    recruiters.append(name)

    return {
        'avg_placement_rate': round(college_rate, 1) if college_rate is not None else (round(sum(rates) / len(rates), 1) if rates else None),
        'avg_salary': round(college_avg, 2) if college_avg is not None else (round(sum(avgs) / len(avgs), 2) if avgs else None),
        'highest_salary': round(college_high, 2) if college_high is not None else (max(highs) if highs else None),
        'placement_year': getattr(college, 'placement_year', '') or '',
        'placement_image_url': (getattr(college, 'placement_image_url', '') or '').strip(),
        'recruiters': recruiters,
    }

class CollegeListSerializer(serializers.ModelSerializer):
    """Ultra-lightweight serializer for list pages — reads annotations, zero relation traversals."""
    university_name = serializers.CharField(source='university.name', read_only=True, default=None)
    course_count = serializers.IntegerField(read_only=True, default=0)
    min_fee = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True, default=None)
    logo_url = serializers.SerializerMethodField()

    class Meta:
        model = College
        fields = [
            'id', 'name', 'slug', 'city', 'state', 'district',
            'ownership_type', 'rating', 'nirf_rank', 'established_year',
            'university_name', 'course_count', 'min_fee', 'website_url', 'logo_url'
        ]

    def get_logo_url(self, obj):
        request = self.context.get('request')
        if obj.logo and request:
            return request.build_absolute_uri(obj.logo.url)
        elif obj.logo:
            return obj.logo.url
        return None

class CollegeImageSerializer(serializers.ModelSerializer):
    image = serializers.SerializerMethodField()

    class Meta:
        model = CollegeImage
        fields = ['id', 'image', 'caption', 'is_primary']

    def get_image(self, obj):
        request = self.context.get('request')
        if obj.image and request:
            return request.build_absolute_uri(obj.image.url)
        elif obj.image:
            return obj.image.url
        return None


class CollegeVideoSerializer(serializers.ModelSerializer):
    class Meta:
        model = CollegeVideo
        fields = ['id', 'video_url', 'title']

def build_media_url(file_field, request=None):
    """Return an absolute URL for a Django ImageField/FileField when available."""
    if not file_field:
        return None
    if request:
        return request.build_absolute_uri(file_field.url)
    return file_field.url


class SkillSerializer(serializers.ModelSerializer):
    class Meta:
        model = Skill
        fields = '__all__'


class CareerSerializer(serializers.ModelSerializer):
    skills = SkillSerializer(many=True, read_only=True)
    courses = CourseSerializer(many=True, read_only=True)

    class Meta:
        model = Career
        fields = '__all__'


class JobSerializer(serializers.ModelSerializer):
    associated_career = CareerSerializer(read_only=True)

    class Meta:
        model = Job
        fields = '__all__'


class PlacementSerializer(serializers.ModelSerializer):
    course_name = serializers.SerializerMethodField()

    class Meta:
        model = Placement
        fields = [
            'id', 'college_course', 'course_name', 'average_salary',
            'highest_salary', 'placement_percentage', 'major_recruiters',
            'created_at', 'updated_at',
        ]

    def get_course_name(self, obj):
        if obj.college_course and obj.college_course.course:
            return str(obj.college_course.course)
        return None


class StudentReviewSerializer(serializers.ModelSerializer):
    course_name = serializers.SerializerMethodField()

    class Meta:
        model = StudentReview
        fields = [
            'id', 'college_reference', 'course_reference', 'course_name',
            'rating_score', 'rating_faculty', 'rating_placement',
            'rating_infrastructure', 'rating_campus_life', 'review_text',
            'reviewer_role', 'year_of_study_or_graduation', 'created_at',
        ]

    def get_course_name(self, obj):
        return str(obj.course_reference) if obj.course_reference else None


class ExamCutoffSerializer(serializers.ModelSerializer):
    entrance_exam_name = serializers.CharField(source='entrance_exam.name', read_only=True)
    course_name = serializers.SerializerMethodField()

    class Meta:
        model = ExamCutoff
        fields = [
            'id', 'entrance_exam_name', 'course_name', 'year', 'round_name',
            'category', 'gender', 'quota', 'opening_rank', 'closing_rank'
        ]

    def get_course_name(self, obj):
        if obj.college_course and obj.college_course.course:
            return str(obj.college_course.course)
        return None


class CollegeSerializer(serializers.ModelSerializer):
    """Full serializer for detail pages — includes courses, media, placements, cutoffs, and reviews."""
    university = UniversitySerializer(read_only=True)
    accreditations = AccreditationSerializer(many=True, read_only=True)
    facilities = serializers.SerializerMethodField()
    courses = CollegeCourseSerializer(source='offered_courses', many=True, read_only=True)
    images = CollegeImageSerializer(many=True, read_only=True)
    videos = CollegeVideoSerializer(many=True, read_only=True)
    logo_url = serializers.SerializerMethodField()
    placements = serializers.SerializerMethodField()
    placements_summary = serializers.SerializerMethodField()
    cutoffs = serializers.SerializerMethodField()
    reviews = StudentReviewSerializer(many=True, read_only=True)
    reviews_summary = serializers.SerializerMethodField()

    class Meta:
        model = College
        fields = [
            'id', 'name', 'aicte_id', 'city', 'district', 'state', 'country',
            'address_line', 'latitude', 'longitude', 'description',
            'nirf_rank', 'nirf_year', 'nirf_category',
            'admissions_info', 'scholarships_info', 'college_faqs',
            'placement_rate', 'average_salary', 'highest_salary',
            'placement_year', 'major_recruiters', 'placement_image_url',
            'seo_title', 'seo_description', 'last_verified_at', 'version',
            'established_year', 'university', 'ownership_type', 'website_url',
            'email', 'phone_number', 'rating', 'slug', 'logo', 'logo_url',
            'status', 'accreditations', 'facilities', 'courses', 'images',
            'videos', 'placements', 'placements_summary', 'cutoffs',
            'reviews', 'reviews_summary',
        ]

    def get_logo_url(self, obj):
        request = self.context.get('request')
        if obj.logo and request:
            return request.build_absolute_uri(obj.logo.url)
        elif obj.logo:
            return obj.logo.url
        return None

    def get_facilities(self, obj):
        return [fac.name for fac in obj.facilities.all()]

    def get_placements(self, obj):
        rows = [
            p
            for cc in obj.offered_courses.all()
            for p in cc.placements.all()
        ]
        return PlacementSerializer(rows, many=True).data

    def get_placements_summary(self, obj):
        return compute_placements_summary(obj)

    def get_cutoffs(self, obj):
        rows = [
            c
            for cc in obj.offered_courses.all()
            for c in cc.cutoffs.all()
        ]
        rows.sort(key=lambda c: (-c.year, c.closing_rank))
        return ExamCutoffSerializer(rows, many=True).data

    def get_reviews_summary(self, obj):
        return compute_reviews_summary(obj)


class CollegeCorrectionReportSerializer(serializers.ModelSerializer):
    class Meta:
        model = CollegeCorrectionReport
        fields = [
            'id', 'field_name', 'current_value', 'suggested_value',
            'source_url', 'notes', 'reporter_email', 'status', 'created_at'
        ]
        read_only_fields = ['id', 'status', 'created_at']


class CollegeComparisonSerializer(serializers.ModelSerializer):
    """Comprehensive serializer for up to 5-college side-by-side comparison."""
    university_name = serializers.CharField(source='university.name', read_only=True, default=None)
    logo_url = serializers.SerializerMethodField()
    min_fee = serializers.SerializerMethodField()
    max_fee = serializers.SerializerMethodField()
    course_count = serializers.SerializerMethodField()
    degrees = serializers.SerializerMethodField()
    top_courses = serializers.SerializerMethodField()
    accreditations = serializers.SerializerMethodField()
    facilities = serializers.SerializerMethodField()
    reviews_summary = serializers.SerializerMethodField()
    placements_summary = serializers.SerializerMethodField()

    class Meta:
        model = College
        fields = [
            'id', 'name', 'slug', 'city', 'state', 'district',
            'ownership_type', 'rating', 'established_year', 'website_url',
            'university_name', 'logo_url', 'min_fee', 'max_fee', 'course_count',
            'degrees', 'top_courses', 'accreditations', 'facilities',
            'reviews_summary', 'placements_summary'
        ]

    def get_logo_url(self, obj):
        return build_media_url(obj.logo, self.context.get('request'))

    def get_min_fee(self, obj):
        fees = [
            info['annual_equivalent']
            for cc in obj.offered_courses.all()
            if getattr(cc, 'is_offered', True)
            for info in [extract_offering_fee_info(cc)]
            if info['annual_equivalent'] is not None
        ]
        return min(fees) if fees else None

    def get_max_fee(self, obj):
        fees = [
            info['annual_equivalent']
            for cc in obj.offered_courses.all()
            if getattr(cc, 'is_offered', True)
            for info in [extract_offering_fee_info(cc)]
            if info['annual_equivalent'] is not None
        ]
        return max(fees) if fees else None

    def get_course_count(self, obj):
        return sum(1 for cc in obj.offered_courses.all() if getattr(cc, 'is_offered', True))

    def get_degrees(self, obj):
        seen = []
        for cc in obj.offered_courses.all():
            if getattr(cc, 'is_offered', True) and cc.course and cc.course.degree and cc.course.degree.name not in seen:
                seen.append(cc.course.degree.name)
        return seen

    def get_top_courses(self, obj):
        items = []
        for cc in [c for c in obj.offered_courses.all() if getattr(c, 'is_offered', True)][:8]:
            if cc.course:
                deg = cc.course.degree.name if cc.course.degree else ''
                spec = cc.course.specialization.name if cc.course.specialization else ''
                fee_info = extract_offering_fee_info(cc)
                items.append({
                    'id': cc.id,
                    'full_name': f"{deg} in {spec}".strip(),
                    'degree': deg,
                    'specialization': spec,
                    'tuition_fee': fee_info['annual_equivalent'],
                    'tuition_status': fee_info['tuition_status'],
                    'billing_period': fee_info['billing_period'],
                    'raw_amount': fee_info['raw_amount'],
                    'academic_year': fee_info['academic_year'],
                    'seat_intake': cc.seat_intake,
                })
        return items

    def get_accreditations(self, obj):
        return [{'body_name': acc.body_name, 'grade': acc.grade} for acc in obj.accreditations.all()]

    def get_facilities(self, obj):
        return [fac.name for fac in obj.facilities.all()]

    def get_reviews_summary(self, obj):
        summary = compute_reviews_summary(obj)
        return {
            'total_reviews': summary['total_reviews'],
            'avg_rating': summary['avg_rating'],
        }

    def get_placements_summary(self, obj):
        summary = compute_placements_summary(obj)
        return {
            'avg_placement_rate': summary['avg_placement_rate'],
            'avg_salary': summary['avg_salary'],
            'highest_salary': summary['highest_salary'],
        }
