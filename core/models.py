import hashlib
import json

from django.db import models


class Profile(models.Model):
    full_name = models.CharField(max_length=150)
    application_email = models.EmailField(blank=True)
    phone = models.CharField(max_length=40, blank=True)
    location = models.CharField(max_length=150, blank=True)
    github_url = models.URLField(blank=True)
    portfolio_url = models.URLField(blank=True)
    linkedin_url = models.URLField(blank=True)
    target_roles = models.CharField(max_length=250, blank=True)
    preferred_locations = models.CharField(max_length=250, blank=True)
    work_mode = models.CharField(max_length=100, blank=True)
    available_from = models.DateField(null=True, blank=True)
    notice_period = models.CharField(max_length=100, blank=True)
    work_authorization = models.CharField(max_length=250, blank=True)
    stipend_expectation = models.CharField(max_length=150, blank=True)
    search_preferences = models.JSONField(default=dict, blank=True)
    resume_sources = models.JSONField(default=list, blank=True)

    def __str__(self):
        return self.full_name


class EvidenceItem(models.Model):
    class Category(models.TextChoices):
        EDUCATION = "education", "Education"
        PROJECT = "project", "Project"
        EXPERIENCE = "experience", "Experience"
        SKILL = "skill", "Skill or proficiency"
        CERTIFICATE = "certificate", "Certificate"
        ACHIEVEMENT = "achievement", "Achievement"

    profile = models.ForeignKey(Profile, related_name="evidence", on_delete=models.PROTECT)
    category = models.CharField(max_length=20, choices=Category)
    subject = models.CharField(max_length=200, help_text="Project, employer, skill, or qualification.")
    claim = models.TextField(help_text="One fact you could use in an application.")
    fact_period = models.CharField(max_length=100, blank=True, help_text="Use the precision in the source, e.g. Summer 2025.")
    source_reference = models.CharField(max_length=1000, help_text="URL or document name with a page, section, or other locator.")
    recorded_at = models.DateTimeField(auto_now_add=True)
    reviewed_digest = models.CharField(max_length=64, editable=False, blank=True)

    def __str__(self):
        return f"{self.subject} — {self.claim[:70]}"

    def content_digest(self):
        values = [self.profile_id, self.category, self.subject, self.claim, self.fact_period, self.source_reference]
        return hashlib.sha256(json.dumps(values).encode()).hexdigest()

    @property
    def is_confirmed(self):
        return self.reviewed_digest == self.content_digest()

    @classmethod
    def confirmed_for(cls, profile):
        candidates = cls.objects.filter(profile=profile).exclude(reviewed_digest="")
        return [item for item in candidates.order_by("pk") if item.is_confirmed]


class JobMatch(models.Model):
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE)
    board = models.CharField(max_length=160)
    posting_id = models.CharField(max_length=200)
    title = models.TextField()
    url = models.URLField(max_length=2048)
    location = models.TextField(blank=True)
    description = models.TextField(blank=True)
    internship = models.BooleanField()
    status = models.CharField(max_length=12, choices=[("match", "Match"), ("review", "Needs review"), ("skip", "Skip")])
    score = models.PositiveSmallIntegerField()
    closes_at = models.DateTimeField(null=True, blank=True)
    reasons = models.JSONField(default=list)
    review_evidence = models.JSONField(default=dict, blank=True, editable=False)
    active = models.BooleanField(default=True)
    last_seen = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["profile", "board", "posting_id"], name="unique_profile_posting")]
        ordering = ["-internship", "status", "-score", "title", "pk"]

    def __str__(self):
        return self.title


class DeletedOpeningKey(models.Model):
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE)
    digest = models.CharField(max_length=64)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["profile", "digest"], name="unique_deleted_opening_key")]


class CompanyBackground(models.Model):
    key = models.CharField(max_length=255, primary_key=True)
    facts = models.JSONField(default=dict)
    checked_at = models.DateTimeField()


class InboxDismissal(models.Model):
    class Scope(models.TextChoices):
        OPENING = "opening", "This opening"
        COMPANY = "company", "All openings at this company"

    class Reason(models.TextChoices):
        NOT_WORKING = "not_working", "No longer working"
        LINK_UNAVAILABLE = "link_unavailable", "Link unavailable"
        UNABLE_TO_APPLY = "unable_to_apply", "Unable to apply"

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE)
    job = models.ForeignKey(JobMatch, on_delete=models.CASCADE)
    company = models.CharField(max_length=255)
    scope = models.CharField(max_length=8, choices=Scope)
    identity = models.CharField(max_length=64)
    reason = models.CharField(max_length=24, choices=Reason)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["profile", "scope", "identity"], name="unique_inbox_dismissal")]


class Application(models.Model):
    job = models.OneToOneField(JobMatch, on_delete=models.PROTECT)
    applied_on = models.DateField()
    stage = models.CharField(max_length=16, default="applied", choices=[
        (s, s.title()) for s in ("applied", "assessment", "interview", "offer", "rejected", "withdrawn")
    ])
    follow_up_on = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)

    def __str__(self):
        return f"{self.job.title} ({self.stage})"


class CompanyWatch(models.Model):
    company = models.CharField(max_length=200)
    source_url = models.URLField(max_length=2048, unique=True)
    career_url = models.URLField(max_length=2048, blank=True)
    board = models.CharField(max_length=160, blank=True)
    state = models.CharField(max_length=16, default="review", choices=[
        ("review", "Needs career page"), ("watching", "Watching"), ("disabled", "Disabled")
    ])
    stipend = models.CharField(max_length=200)
    verification = models.JSONField(default=dict, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    last_seen = models.DateTimeField()

    def __str__(self):
        return self.company


class SubmissionAttempt(models.Model):
    job = models.ForeignKey(JobMatch, on_delete=models.PROTECT)
    profile = models.ForeignKey(Profile, on_delete=models.PROTECT)
    target = models.URLField(max_length=2048)
    approval = models.CharField(max_length=64)
    attempt_id = models.UUIDField()
    state = models.CharField(max_length=16, choices=[(s, s.title()) for s in (
        "preparing", "blocked", "submitting", "uncertain", "confirmed"
    )])
    updated_at = models.DateTimeField(auto_now=True)
    message = models.TextField(blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["profile", "target"], name="unique_submission_target")]


class DiscoveryRun(models.Model):
    search_stats = models.JSONField(default=dict, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)
    state = models.CharField(max_length=16, default="queued")
    detail = models.TextField(blank=True)


class WebApproval(models.Model):
    job = models.OneToOneField(JobMatch, on_delete=models.PROTECT)
    token = models.CharField(max_length=64)
    method = models.CharField(max_length=20)
    answers = models.JSONField(default=dict)
    state = models.CharField(max_length=20, default="queued")
    message = models.TextField(blank=True)
    gmail_message_id = models.CharField(max_length=200, blank=True)
    gmail_thread_id = models.CharField(max_length=200, blank=True, db_index=True)
    changed_at = models.DateTimeField(auto_now=True)


class TrackingEvent(models.Model):
    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name="events")
    source = models.CharField(max_length=20)
    reference = models.CharField(max_length=250, unique=True)
    summary = models.CharField(max_length=300)
    occurred_at = models.DateTimeField()


class MailSync(models.Model):
    source = models.CharField(max_length=24, unique=True)
    checked_at = models.DateTimeField()
    matched = models.PositiveIntegerField(default=0)
