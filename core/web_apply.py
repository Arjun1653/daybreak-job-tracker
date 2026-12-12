"""Fulfill an exact application packet approved in the local workspace."""
import base64
from email.message import EmailMessage

from celery import shared_task
from django.utils import timezone

from .application_browser import submit_application
from .discovery import refresh
from .mail_tracking import API, SEND, access, connection_info, request_json
from .models import WebApproval
from .submission import SubmissionError, already_applied, packet, send, target_for
from .workspace import RESUME

LANMEA_JOB = "https://www.lanmea.com/careers/ai-software-engineering-intern"
LANMEA_MAIL = "internship@lanmea.com"


def method_for(job):
    if job.board == "careers:lanmea" and job.url.rstrip("/") == LANMEA_JOB:
        return "email"
    try:
        target_for(job)
        return "browser"
    except SubmissionError:
        return "assisted"


def signed_packet(job, method, answers):
    return packet(job, RESUME, answers, None if method == "browser" else job.url)


@shared_task
def fulfill_approval(pk, token):
    now = timezone.now()
    if WebApproval.objects.filter(pk=pk, state="queued", token=token).update(state="checking", changed_at=now) != 1:
        return
    req = WebApproval.objects.select_related("job__profile").get(pk=pk)
    job = req.job
    def status(state, message):
        WebApproval.objects.filter(pk=pk, token=token).exclude(state="confirmed").update(state=state, message=message, changed_at=timezone.now())
    try:
        refresh(job.profile, job.board)
        job.refresh_from_db()
        target, _, upload, expected = signed_packet(job, req.method, req.answers)
        if token != expected or already_applied(job, target):
            raise SubmissionError("The opening, application details or tracking record changed. Review it again.")
        if req.method == "browser":
            receipt = send(job, RESUME, req.answers, token, submit_application)
            status("confirmed", receipt)
        elif req.method == "assisted":
            status("assisted", "Approved for assisted browser submission.")
        else:
            if LANMEA_MAIL.casefold() not in job.description.casefold():
                raise SubmissionError("The current employer posting does not confirm the email address.")
            info = connection_info()
            if SEND not in info.get("scope", "").split() or info.get("email", "").casefold() != job.profile.application_email.casefold():
                status("blocked", "Connect your application Gmail account with sending enabled in Tracking, then review the opening again.")
                return
            bearer = access(SEND)
            msg = EmailMessage()
            msg["From"] = job.profile.application_email
            msg["To"] = LANMEA_MAIL
            msg["Subject"] = "Application for " + job.title
            msg.set_content(req.answers["Email body"])
            msg.add_attachment(upload["buffer"], maintype="application", subtype="pdf", filename=upload["name"])
            send(job, RESUME, req.answers, token, None, job.url)
            status("sending", "Awaiting Gmail delivery acknowledgement.")
            result = request_json(API + "messages/send", payload={
                "raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()}, bearer=bearer)
            if not result.get("id"):
                raise ValueError("No Gmail message ID")
            WebApproval.objects.filter(pk=pk, token=token).update(
                gmail_message_id=result["id"], gmail_thread_id=result.get("threadId", ""))
            status("sent", "Gmail accepted your résumé. Awaiting an employer reply.")
    except Exception as exc:
        from .models import SubmissionAttempt
        uncertain = SubmissionAttempt.objects.filter(job=job, state__in=["uncertain", "submitting"]).exists()
        status("uncertain" if uncertain else "blocked", "Check delivery before retrying." if uncertain else
               str(exc)[:350] if isinstance(exc, SubmissionError) else "The source or submission service was unavailable. Recheck before retrying.")
