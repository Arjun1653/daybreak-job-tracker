from django import forms
from django.contrib import admin

from .models import Application, CompanyWatch, EvidenceItem, JobMatch, Profile, SubmissionAttempt
from django.utils import timezone


@admin.register(Profile)
class ProfileAdmin(admin.ModelAdmin):
    list_display = ("full_name", "application_email", "target_roles")
    fieldsets = (
        ("Contact", {"fields": ("full_name", "application_email", "phone", "location")}),
        ("Links", {"fields": ("github_url", "portfolio_url", "linkedin_url")}),
        ("Application preferences", {"fields": (
            "target_roles", "preferred_locations", "work_mode", "available_from",
            "notice_period", "work_authorization", "stipend_expectation",
            "search_preferences",
        )}),
        ("Résumé sources", {"fields": ("resume_sources",)}),
    )


class EvidenceReviewForm(forms.ModelForm):
    confirm = forms.BooleanField(
        required=False, label="I reviewed this claim against its source",
        help_text="Check to approve these exact details for applications. Saving unchecked returns the claim to draft.",
    )

    class Meta:
        model = EvidenceItem
        fields = ("profile", "category", "subject", "claim", "fact_period", "source_reference", "confirm")

    def save(self, commit=True):
        item = super().save(commit=False)
        item.reviewed_digest = item.content_digest() if self.cleaned_data["confirm"] else ""
        if commit:
            item.save()
        return item


@admin.register(EvidenceItem)
class EvidenceItemAdmin(admin.ModelAdmin):
    form = EvidenceReviewForm
    list_display = ("subject", "category", "profile", "confirmed", "recorded_at")
    list_filter = ("category", "profile")
    search_fields = ("subject", "claim", "source_reference")

    @admin.display(boolean=True, description="Confirmed")
    def confirmed(self, item):
        return item.is_confirmed


@admin.register(JobMatch)
class JobMatchAdmin(admin.ModelAdmin):
    actions = ["mark_applied"]

    @admin.action(description="Record selected jobs as applied today", permissions=["track"])
    def mark_applied(self, request, queryset):
        for job in queryset:
            Application.objects.get_or_create(job=job, defaults={"applied_on": timezone.localdate()})

    def has_track_permission(self, request):
        return request.user.has_perm("core.add_application")

    list_display = ("title", "board", "internship", "status", "score", "location", "active")
    list_filter = ("active", "status", "internship", "board")
    search_fields = ("title", "location", "description")
    readonly_fields = tuple(field.name for field in JobMatch._meta.fields)

    def has_add_permission(self, request):
        return False


@admin.register(Application)
class ApplicationAdmin(admin.ModelAdmin):
    list_display = ("job", "applied_on", "stage", "follow_up_on")
    list_filter = ("stage", "follow_up_on")
    search_fields = ("job__title", "job__board", "notes")
    autocomplete_fields = ("job",)


@admin.register(SubmissionAttempt)
class SubmissionAttemptAdmin(admin.ModelAdmin):
    list_display = ("job", "state", "updated_at")
    list_filter = ("state",)
    readonly_fields = tuple(field.name for field in SubmissionAttempt._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CompanyWatch)
class CompanyWatchAdmin(admin.ModelAdmin):
    readonly_fields = ("verification", "verified_at")
    list_display = ("company", "stipend", "state", "verification_result", "career_url", "last_seen")
    list_filter = ("state",)
    search_fields = ("company", "career_url", "source_url")

    @admin.display(description="Verification")
    def verification_result(self, item):
        return item.verification.get("result", "")
