import json
from uuid import UUID

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.application_browser import inspect_application, submit_application
from core.models import JobMatch, SubmissionAttempt
from core.submission import SubmissionError, confirm_receipt, packet, send


class Command(BaseCommand):
    help = "Preview one application, or submit the exact packet approved by the candidate."

    def add_arguments(self, parser):
        parser.add_argument("job_id", type=int)
        parser.add_argument("--resume", default="resume.pdf", help="PDF name in private/")
        parser.add_argument("--answers", help="JSON filename in private/ mapping exact question labels to answers")
        parser.add_argument("--assisted-url", help="Verified employer URL for an assisted browser submission")
        parser.add_argument("--receipt", help="Observed employer confirmation for a pending attempt")
        parser.add_argument("--reason", help="Evidence that this attempt was never sent or was rejected before receipt")
        actions = parser.add_mutually_exclusive_group()
        actions.add_argument("--inspect", action="store_true", help="Read public form questions without filling fields")
        actions.add_argument("--approve", metavar="PREVIEW_TOKEN")
        actions.add_argument("--confirm-attempt", type=UUID, metavar="ATTEMPT_ID")
        actions.add_argument("--resolve-unsent", type=UUID, metavar="ATTEMPT_ID")

    def handle(self, job_id, resume, answers, inspect, approve, assisted_url, confirm_attempt, receipt,
               resolve_unsent, reason, **options):
        try:
            job = JobMatch.objects.select_related("profile").get(pk=job_id)
            if confirm_attempt:
                self.stdout.write(confirm_receipt(confirm_attempt, job, receipt))
                return
            if resolve_unsent:
                if not reason or not reason.strip():
                    raise SubmissionError("Record the evidence that the application was never sent.")
                updated = SubmissionAttempt.objects.filter(job=job, attempt_id=resolve_unsent,
                    state__in=["submitting", "uncertain"]).update(state="blocked", message=reason, updated_at=timezone.now())
                if not updated:
                    raise SubmissionError("No unresolved submission with that attempt ID.")
                self.stdout.write("Recorded as unsent.")
                return
            if receipt or reason or (inspect and assisted_url):
                raise SubmissionError("Use --receipt with --confirm-attempt, and inspect assisted forms in the browser.")
            values = {}
            if answers:
                folder = (settings.BASE_DIR / "private").resolve()
                path = (folder / answers).resolve()
                if path.parent != folder or path.suffix.lower() != ".json":
                    raise SubmissionError("Choose an answers JSON file in private/.")
                values = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(values, dict) or not all(isinstance(v, str) for v in values.values()):
                    raise SubmissionError("Answers must map exact question labels to text.")
            if approve is not None:
                self.stdout.write(send(job, resume, values, approve, submit_application, assisted_url))
                return
            target, fields, upload, token = packet(job, resume, values, assisted_url)
            self.stdout.write(f"Job {job.pk} | {job.title} | {job.location}\n{target}\nRésumé: {upload['name']}")
            self.stdout.write("Profile fields: " + ", ".join(k for k, v in fields.items() if v))
            for label, answer in values.items():
                self.stdout.write(f"{label}: {answer}")
            if inspect:
                for question in inspect_application(job, target):
                    self.stdout.write(question)
            self.stdout.write("Approval token: " + token)
        except (JobMatch.DoesNotExist, SubmissionAttempt.DoesNotExist, OSError, ValueError) as exc:
            raise CommandError(str(exc) or "Job not found.") from exc
