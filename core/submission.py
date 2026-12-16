"""Bind an explicit approval to one opening, candidate payload and PDF."""
import hashlib
import json
import re
import uuid
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Application, JobMatch, Profile, SubmissionAttempt


class SubmissionError(ValueError):
    pass


def target_for(job):
    provider, _, company = job.board.partition(":")
    u = urlsplit(job.url)
    parts = u.path.strip("/").split("/")
    if u.scheme != "https" or u.username is not None or u.password is not None or u.port not in (None, 443):
        raise SubmissionError("The posting needs a verified HTTPS application URL.")
    if not parts or parts[0].casefold() != company.casefold() or not re.fullmatch(r"[\w-]+", parts[0]):
        raise SubmissionError("Use the employer’s application link for this opening.")
    if provider == "greenhouse" and u.hostname in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
        if len(parts) == 3 and parts[1] == "jobs" and parts[2].isdigit():
            return "https://job-boards.greenhouse.io/" + "/".join(parts)
    hosts = {"ashby": "jobs.ashbyhq.com", "lever": "jobs.lever.co"}
    if u.hostname == hosts.get(provider) and len(parts) == 2 and re.fullmatch(
            r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", parts[1]):
        return f"https://{u.hostname}/" + "/".join(parts)
    raise SubmissionError("This careers site needs an assisted application.")


def packet(job, resume_name, answers, assisted_url=None):
    folder = (settings.BASE_DIR / "private").resolve()
    resume = (folder / resume_name).resolve()
    if resume.parent != folder or resume.suffix.lower() != ".pdf" or not resume.is_file():
        raise SubmissionError("Choose a résumé PDF in the project's private folder.")
    data = resume.read_bytes()
    if not data.startswith(b"%PDF-"):
        raise SubmissionError("The selected résumé is not a PDF.")
    if not job.active:
        raise SubmissionError("The opening is inactive.")
    if job.closes_at and job.closes_at <= timezone.now():
        raise SubmissionError("The application deadline has passed.")
    p = job.profile
    if not p.full_name or not p.application_email:
        raise SubmissionError("The candidate profile needs a full name and application email.")
    first, _, last = p.full_name.strip().partition(" ")
    fields = {"name": p.full_name, "first name": first, "last name": last, "email": p.application_email,
              "phone": p.phone, "location": p.location, "linkedin": p.linkedin_url, "github": p.github_url,
              "portfolio": p.portfolio_url}
    if assisted_url:
        u = urlsplit(assisted_url)
        if u.scheme != "https" or not u.hostname or u.username is not None or u.password is not None or u.port not in (None, 443):
            raise SubmissionError("Use the employer’s verified HTTPS application URL.")
        target = u._replace(fragment="").geturl()
    else:
        target = target_for(job)
    approval_data = [p.pk, job.pk, job.title, target, job.description, job.location, job.reasons, fields,
                     resume.name, hashlib.sha256(data).hexdigest(), answers, bool(assisted_url)]
    token = hashlib.sha256(json.dumps(approval_data, sort_keys=True).encode()).hexdigest()
    upload = {"name": resume.name, "mimeType": "application/pdf", "buffer": data}
    return target, fields, upload, token


def already_applied(job, target):
    if Application.objects.filter(job=job).exists():
        return True
    other = JobMatch.objects.filter(profile_id=job.profile_id, application__isnull=False)
    for applied in other.only("board", "url"):
        if applied.url.split("?")[0].rstrip("/") == target:
            return True
        try:
            if target_for(applied) == target:
                return True
        except SubmissionError:
            continue
    return False


def confirm_receipt(attempt_id, job, receipt):
    if not receipt or not receipt.strip():
        raise SubmissionError("An employer confirmation is required.")
    with transaction.atomic():
        locked = SubmissionAttempt.objects.select_for_update().get(job=job, attempt_id=attempt_id)
        if locked.state not in {"submitting", "uncertain"}:
            raise SubmissionError("This attempt is not awaiting an employer receipt.")
        Application.objects.get_or_create(job=job, defaults={"applied_on": timezone.localdate(), "notes": receipt})
        locked.state, locked.message = "confirmed", receipt
        locked.save()
    return receipt


def send(job, resume_name, answers, approval, browser_submit, assisted_url=None):
    target, fields, upload, expected = packet(job, resume_name, answers, assisted_url)
    if approval != expected:
        raise SubmissionError("Approval does not match this opening, résumé and answers. Preview it again.")
    attempt_id = uuid.uuid4()
    with transaction.atomic():
        Profile.objects.select_for_update().get(pk=job.profile_id)
        if already_applied(job, target):
            raise SubmissionError("This opening already has an application.")
        previous = SubmissionAttempt.objects.filter(Q(job=job) | Q(target=target), profile=job.profile)
        attempt = previous.filter(Q(state__in=["submitting", "uncertain", "confirmed"]) |
                                  Q(state="preparing", updated_at__gt=timezone.now() - timedelta(minutes=15))).first()
        if attempt:
            raise SubmissionError(f"Attempt {attempt.attempt_id} is {attempt.state}. Check its receipt before taking further action.")
        previous.filter(state="preparing").update(state="blocked", message="Preparation lease expired.")
        attempt, _ = SubmissionAttempt.objects.update_or_create(profile=job.profile, target=target, defaults={
            "job": job, "approval": approval, "attempt_id": attempt_id, "state": "preparing", "message": ""})

    def before_click():
        with transaction.atomic():
            Profile.objects.select_for_update().get(pk=job.profile_id)
            current = JobMatch.objects.select_for_update().select_related("profile").get(pk=job.pk)
            if packet(current, resume_name, answers, assisted_url)[3] != approval or already_applied(current, target):
                raise SubmissionError("The opening or candidate details changed. Review it again.")
            changed = SubmissionAttempt.objects.filter(pk=attempt.pk, attempt_id=attempt_id, state="preparing").update(
                state="submitting", updated_at=timezone.now())
            if changed != 1:
                raise SubmissionError("Another attempt owns this submission.")

    try:
        if assisted_url:
            before_click()
            return f"Assisted attempt {attempt_id} reserved for {target}. Record the employer receipt after submission."
        receipt = browser_submit(job, target, fields, upload, answers, before_click)
        return confirm_receipt(attempt_id, job, receipt)
    except Exception as exc:
        attempts = SubmissionAttempt.objects.filter(pk=attempt.pk, attempt_id=attempt_id)
        # A lost response after the click is ambiguous. Never automatically send it again.
        uncertain = attempts.filter(state="submitting").update(
            state="uncertain", message="Verify receipt with the employer before retrying.", updated_at=timezone.now())
        if uncertain:
            raise SubmissionError("Submission may have reached the employer. Confirm its receipt before retrying.") from exc
        message = str(exc) if isinstance(exc, SubmissionError) else "The application form could not be completed."
        attempts.filter(state="preparing").update(state="blocked", message=message, updated_at=timezone.now())
        raise SubmissionError(message) from exc
