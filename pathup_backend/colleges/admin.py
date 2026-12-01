from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.html import format_html

from .catalog_apply import CoreCatalogApplyService
from .models import (
    Accreditation,
    Career,
    College,
    CollegeCorrectionReport,
    CollegeCourse,
    CollegeImage,
    CollegeVideo,
    Course,
    CourseAlias,
    CoursePublicMapping,
    Degree,
    EntranceExam,
    ExamCutoff,
    Facility,
    Job,
    OfferingFeeSchedule,
    Placement,
    Skill,
    Specialization,
    Stream,
    StudentReview,
    SystemVersionCounter,
    University,
)


# ─── Audited Superuser Emergency Override Forms ─────────────────────────────


class AuditedCollegeAdminForm(forms.ModelForm):
    emergency_override_reason = forms.CharField(
        required=True,
        min_length=8,
        widget=forms.Textarea(attrs={'rows': 2, 'placeholder': 'Mandatory audit reason (min 8 chars) for direct Django Admin mutation.'}),
        help_text='Normal catalog edits should go through PathUp Studio (/studio/colleges). Direct Admin saves are superuser-only and audited.',
    )

    class Meta:
        model = College
        fields = '__all__'


class AuditedCollegeCourseAdminForm(forms.ModelForm):
    emergency_override_reason = forms.CharField(
        required=True,
        min_length=8,
        widget=forms.Textarea(attrs={'rows': 2, 'placeholder': 'Mandatory audit reason (min 8 chars) for direct Django Admin mutation.'}),
    )

    class Meta:
        model = CollegeCourse
        fields = '__all__'


# ─── Inlines (Read-Only in Admin; Use Studio for Governance) ──────────────────


class CollegeImageInline(admin.TabularInline):
    model = CollegeImage
    extra = 0
    fields = ('image', 'caption', 'is_primary', 'display_order')


class CollegeVideoInline(admin.TabularInline):
    model = CollegeVideo
    extra = 0
    fields = ('video_url', 'title')


class CollegeCourseInline(admin.TabularInline):
    """Read-only summary of offerings; direct fee mutations belong in Studio proposals."""
    model = CollegeCourse
    extra = 0
    fields = ('course', 'tuition_status', 'tuition_fee', 'fee_billing_period', 'seat_intake', 'entrance_exam', 'is_offered')
    readonly_fields = ('course', 'tuition_status', 'tuition_fee', 'fee_billing_period', 'seat_intake', 'entrance_exam', 'is_offered')
    can_delete = False
    show_change_link = True

    def has_add_permission(self, request, obj=None):
        return False


class StudentReviewInline(admin.StackedInline):
    model = StudentReview
    extra = 0
    fields = ('reviewer_role', 'rating_score', 'review_text', 'year_of_study_or_graduation')


# ─── College Admin (Governed: Superuser-Only Override w/ Mandatory Reason) ───


class CollegeAdmin(admin.ModelAdmin):
    form = AuditedCollegeAdminForm
    list_display = (
        'name', 'city', 'state', 'ownership_type',
        'status', 'is_archived', 'version', 'status_badge', 'studio_link',
    )
    list_filter = ('status', 'is_archived', 'state', 'ownership_type')
    search_fields = ('name', 'city', 'state', 'aicte_id', 'slug')
    autocomplete_fields = ['university', 'accreditations', 'facilities']
    readonly_fields = ('version', 'last_verified_at', 'archived_at', 'created_at', 'updated_at')
    list_per_page = 50
    list_select_related = ('university',)
    prepopulated_fields = {'slug': ('name',)}
    ordering = ('-status', 'name')

    fieldsets = (
        ('Governed Audit Control', {
            'fields': ('emergency_override_reason', ('version', 'is_archived', 'archived_at'), ('last_verified_at', 'next_review_date')),
        }),
        ('General Information', {
            'fields': (
                ('name', 'slug'),
                'logo',
                'description',
                ('city', 'district', 'state', 'country'),
                'address_line',
                ('latitude', 'longitude'),
                ('established_year', 'university', 'ownership_type'),
                ('nirf_rank', 'nirf_year', 'nirf_category'),
                ('website_url', 'email', 'phone_number'),
                ('aicte_id', 'rating', 'status'),
            )
        }),
        ('Campus & Facilities', {
            'fields': ('facilities', 'accreditations'),
        }),
    )

    inlines = [CollegeCourseInline, CollegeImageInline, CollegeVideoInline, StudentReviewInline]

    def has_add_permission(self, request):
        return bool(request.user and request.user.is_superuser)

    def has_change_permission(self, request, obj=None):
        return bool(request.user and request.user.is_superuser)

    def has_delete_permission(self, request, obj=None):
        return bool(request.user and request.user.is_superuser)

    def save_model(self, request, obj, form, change):
        if not request.user.is_superuser:
            raise PermissionError("Only superusers may perform direct Admin overrides.")
        reason = (form.cleaned_data.get('emergency_override_reason') or '').strip()
        if not change:
            super().save_model(request, obj, form, change)
            return
        changes = {k: form.cleaned_data[k] for k in form.changed_data if k != 'emergency_override_reason' and k in form.cleaned_data}
        if 'university' in changes:
            changes['university_id'] = changes.pop('university').id if changes['university'] else None
        if 'accreditations' in changes:
            changes['accreditation_ids'] = [a.id for a in changes.pop('accreditations')]
        if 'facilities' in changes:
            changes['facility_ids'] = [f.id for f in changes.pop('facilities')]
        try:
            CoreCatalogApplyService.apply_direct_admin_change(request.user, obj, changes, reason)
            self.message_user(
                request,
                f"Audited Admin override applied cleanly to '{obj.name}' (Core version bumped & CMS notifications sent).",
                level=messages.WARNING,
            )
        except DjangoValidationError as exc:
            raise forms.ValidationError(exc.messages)

    @admin.display(description='Status', ordering='status')
    def status_badge(self, obj):
        if obj.is_archived:
            color, label = '#6c757d', 'Archived'
        elif obj.status == 'completed':
            color, label = '#28a745', 'Completed'
        else:
            color, label = '#dc3545', 'Draft'
        return format_html(
            '<span style="background:{}; color:#fff; padding:3px 10px; border-radius:12px; font-size:11px; font-weight:600;">{}</span>',
            color,
            label,
        )

    @admin.display(description='Studio')
    def studio_link(self, obj):
        return format_html(
            '<a href="/studio/colleges/{}/edit" style="color:#46583b;font-weight:600;">Open in Studio</a>',
            obj.pk,
        )


class CollegeCourseAdmin(admin.ModelAdmin):
    form = AuditedCollegeCourseAdminForm
    list_display = ('college', 'course', 'tuition_status', 'tuition_fee', 'fee_billing_period', 'seat_intake', 'is_offered', 'version')
    list_filter = ('tuition_status', 'fee_billing_period', 'is_offered')
    search_fields = ('college__name', 'course__degree__name', 'course__specialization__name')
    readonly_fields = ('version', 'normalized_annual_tuition', 'tuition_status', 'tuition_fee', 'hostel_fee', 'fee_academic_year', 'updated_at')

    def has_add_permission(self, request):
        return bool(request.user and request.user.is_superuser)

    def has_change_permission(self, request, obj=None):
        return bool(request.user and request.user.is_superuser)

    def has_delete_permission(self, request, obj=None):
        return bool(request.user and request.user.is_superuser)

    def save_model(self, request, obj, form, change):
        reason = (form.cleaned_data.get('emergency_override_reason') or '').strip()
        if not change:
            super().save_model(request, obj, form, change)
            return
        changes = {k: form.cleaned_data[k] for k in ('seat_intake', 'cutoff_rank', 'study_mode') if k in form.changed_data}
        CoreCatalogApplyService.apply_direct_admin_change(request.user, obj, changes, reason)


class CourseAdmin(admin.ModelAdmin):
    list_display = ('degree', 'specialization', 'duration_years', 'version', 'is_archived')
    list_filter = ('degree', 'is_archived')
    search_fields = ('specialization__name', 'degree__name', 'slug')
    prepopulated_fields = {'slug': ('degree', 'specialization')}


class OfferingFeeScheduleAdmin(admin.ModelAdmin):
    list_display = ('college_course', 'academic_year', 'billing_period', 'tuition_status', 'tuition_amount', 'normalized_annual_tuition', 'is_current')
    list_filter = ('tuition_status', 'billing_period', 'is_current', 'academic_year')
    search_fields = ('college_course__college__name', 'college_course__course__specialization__name')


class CoursePublicMappingAdmin(admin.ModelAdmin):
    list_display = ('public_course_id', 'canonical_slug', 'primary_course', 'stream_slug', 'is_active')
    list_filter = ('stream_slug', 'is_active')
    search_fields = ('canonical_slug', 'display_name_override', 'primary_course__slug')


class CourseAliasAdmin(admin.ModelAdmin):
    list_display = ('alias_slug', 'course', 'duplicate_of', 'created_at')
    search_fields = ('alias_slug',)


class CareerAdmin(admin.ModelAdmin):
    list_display = ('career_name', 'industry_sector')
    search_fields = ('career_name', 'industry_sector')
    prepopulated_fields = {'slug': ('career_name',)}


class SkillAdmin(admin.ModelAdmin):
    list_display = ('skill_name',)
    search_fields = ('skill_name',)


class JobAdmin(admin.ModelAdmin):
    list_display = ('job_title', 'associated_career')
    search_fields = ('job_title', 'associated_career__career_name')


class PlacementAdmin(admin.ModelAdmin):
    list_display = ('college_course', 'average_salary', 'placement_percentage')
    search_fields = ('college_course__college__name', 'college_course__course__specialization__name')


class StudentReviewAdmin(admin.ModelAdmin):
    list_display = ('college_reference', 'reviewer_role', 'rating_score')
    list_filter = ('reviewer_role',)
    search_fields = ('college_reference__name', 'review_text')


class UniversityAdmin(admin.ModelAdmin):
    search_fields = ('name',)


class FacilityAdmin(admin.ModelAdmin):
    search_fields = ('name',)


class AccreditationAdmin(admin.ModelAdmin):
    search_fields = ('body_name', 'grade')


class EntranceExamAdmin(admin.ModelAdmin):
    search_fields = ('name',)


class ExamCutoffAdmin(admin.ModelAdmin):
    list_display = ('college_course', 'entrance_exam', 'year', 'category', 'gender', 'quota', 'closing_rank')
    list_filter = ('entrance_exam', 'year', 'category', 'gender', 'quota')
    search_fields = ('college_course__college__name', 'college_course__course__specialization__name')


class CollegeCorrectionReportAdmin(admin.ModelAdmin):
    list_display = ('college', 'field_name', 'suggested_value', 'status', 'created_at')
    list_filter = ('status', 'field_name')
    search_fields = ('college__name', 'suggested_value', 'notes')


admin.site.register(University, UniversityAdmin)
admin.site.register(Facility, FacilityAdmin)
admin.site.register(Accreditation, AccreditationAdmin)
admin.site.register(EntranceExam, EntranceExamAdmin)
admin.site.register(Stream)
admin.site.register(Specialization)
admin.site.register(Degree)
admin.site.register(Course, CourseAdmin)
admin.site.register(CoursePublicMapping, CoursePublicMappingAdmin)
admin.site.register(CourseAlias, CourseAliasAdmin)
admin.site.register(College, CollegeAdmin)
admin.site.register(CollegeImage)
admin.site.register(CollegeCourse, CollegeCourseAdmin)
admin.site.register(OfferingFeeSchedule, OfferingFeeScheduleAdmin)
admin.site.register(SystemVersionCounter)
admin.site.register(Skill, SkillAdmin)
admin.site.register(Career, CareerAdmin)
admin.site.register(Job, JobAdmin)
admin.site.register(Placement, PlacementAdmin)
admin.site.register(StudentReview, StudentReviewAdmin)
admin.site.register(ExamCutoff, ExamCutoffAdmin)
admin.site.register(CollegeCorrectionReport, CollegeCorrectionReportAdmin)
