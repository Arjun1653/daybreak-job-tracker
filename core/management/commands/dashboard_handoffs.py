import json
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.discovery import refresh
from core.models import Application, SubmissionAttempt, WebApproval
from core.submission import send
from core.web_apply import LANMEA_MAIL, signed_packet
from core.workspace import RESUME


class Command(BaseCommand):
    help = "Process only the exact website-approved packets requiring assisted submission."

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--claim", type=int)
        group.add_argument("--sent", type=int)
        parser.add_argument("--reference")

    def handle(self, claim, sent, reference, **options):
        pending = WebApproval.objects.filter(state="assisted", job__application__isnull=True).select_related("job__profile")
        if sent:
            req = WebApproval.objects.get(pk=sent, method="email", state="reserved")
            if not reference or not SubmissionAttempt.objects.filter(job=req.job, approval=req.token, state="submitting").exists():
                raise CommandError("Expected the approved attempt and Gmail delivery reference.")
            req.state, req.message = "sent", "Gmail accepted the message. Reference " + reference[:150]
            req.save()
            return
        if claim is None:
            self.stdout.write(json.dumps(list(pending.values("pk","job_id","method","job__title"))))
            return
        req = pending.get(pk=claim)
        job = req.job
        refresh(job.profile, job.board)
        job.refresh_from_db()
        target, fields, upload, expected = signed_packet(job, req.method, req.answers)
        if req.token != expected or (req.method == "email" and LANMEA_MAIL not in job.description.lower()):
            pending.filter(pk=req.pk,token=req.token).update(state="blocked", message="Listing changed. Review the application again.")
            raise CommandError("The approved packet changed.")
        send(job, RESUME, req.answers, req.token, None, target)
        pending.filter(pk=req.pk,token=req.token).update(state="reserved", changed_at=timezone.now(),
            message="This application is reserved for submission. Verify delivery before retrying.")
        attempt = SubmissionAttempt.objects.get(job=job,target=target)
        self.stdout.write(json.dumps({"job_id":job.pk,"title":job.title,"url":target,"attempt":str(attempt.attempt_id),
            "resume":upload["name"], "profile":fields,"answers":req.answers,
            "to":LANMEA_MAIL if req.method=="email" else None,"subject":"Application for "+job.title},ensure_ascii=False))
