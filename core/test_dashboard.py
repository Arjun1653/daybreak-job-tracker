import base64
from email import policy
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .mail_tracking import READ, SEND, finish_auth, import_mail
from .models import Application, DiscoveryRun, JobMatch, Profile, WebApproval
from .web_apply import fulfill_approval, LANMEA_JOB
from .workspace import RESUME, inventory


class DashboardTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "private").mkdir()
        (root / "private" / RESUME).write_bytes(b"%PDF-1.4 fixture")
        override = self.settings(BASE_DIR=root)
        override.enable()
        self.addCleanup(override.disable)
        p = Profile.objects.create(full_name="Test Person", application_email="candidate@example.org")
        self.job = JobMatch.objects.create(profile=p, board="careers:lanmea", posting_id="123",
            url=LANMEA_JOB, title="Software Intern", status="match", internship=True, score=80,
            last_seen=timezone.now(), description="Application email internship@lanmea.com")
        self.detail = reverse("detail", args=[self.job.pk])
        self.approve = reverse("approve", args=[self.job.pk])

    @patch("core.dashboard.fulfill_approval.delay")
    def test_approval_preview_and_post_once(self, delay):
        response = self.client.post(self.detail, {"label":"Email body","value":"My approved application"})
        token = response.context["sealed"]
        self.assertFalse(WebApproval.objects.exists())
        self.client.post(self.approve, {"packet":token})
        self.client.post(self.approve, {"packet":token})
        delay.assert_called_once()
        self.assertEqual(WebApproval.objects.get().answers["Email body"], "My approved application")
        self.assertFalse(inventory().exists())
        self.assertContains(self.client.get(reverse("tracking")), "Software Intern")
        self.assertFalse(Application.objects.exists())

    @patch("core.web_apply.refresh")
    def test_closed_after_approval_is_blocked_without_sending(self, refresh):
        from .web_apply import signed_packet
        answers = {"Email body":"Test"}
        token = signed_packet(self.job, "email", answers)[3]
        req = WebApproval.objects.create(job=self.job, token=token, method="email", answers=answers)
        refresh.side_effect = lambda *args: JobMatch.objects.filter(pk=self.job.pk).update(active=False)
        fulfill_approval(req.pk, token)
        req.refresh_from_db()
        self.assertEqual(req.state, "blocked")
        self.assertFalse(Application.objects.exists())

    def test_applied_variants_and_stale_not_offered(self):
        job = self.job
        self.client.post(reverse("record_applied", args=[job.pk]), {"confirmed":"yes"})
        job.pk = None
        job.posting_id = "other"
        job.url += "/?utm_source=web"
        job.save()
        self.assertFalse(inventory().exists())
        Application.objects.all().delete()
        DiscoveryRun.objects.create(state="partial")
        self.assertFalse(inventory().exists())

    def test_matching_mail_updates_once_and_keeps_tracking_after_closure(self):
        msg = {"id":"abc123","subject":"Lanmea Software Intern — application received",
               "sender":"Hiring <hiring@lanmea.com>", "time":timezone.now().isoformat()}
        self.assertEqual(import_mail([msg, msg]), 1)
        self.assertFalse(inventory().exists())
        msg.update(id="abc124",subject="Lanmea Software Intern interview invitation",time=timezone.now().isoformat())
        self.assertEqual(import_mail([msg]), 1)
        self.assertEqual(Application.objects.get().stage, "interview")
        JobMatch.objects.update(active=False)
        self.assertContains(self.client.get(reverse("tracking")), "Posting closed")

    @patch("core.web_apply.request_json")
    @patch("core.web_apply.access", return_value="test-access")
    @patch("core.web_apply.connection_info", return_value={"scope": READ + " " + SEND, "email": "candidate@example.org"})
    @patch("core.web_apply.refresh")
    def test_web_approval_sends_pdf_once_and_tracks_thread_reply(self, refresh, connection, access, api):
        api.return_value = {"id": "sent123", "threadId": "thread123"}
        with patch("core.dashboard.fulfill_approval.delay", side_effect=fulfill_approval.run):
            response = self.client.post(self.detail, {"label": "Email body", "value": "My reviewed note"})
            form = {"packet": response.context["sealed"]}
            self.client.post(self.approve, form)
            self.client.post(self.approve, form)
        api.assert_called_once()
        raw = base64.urlsafe_b64decode(api.call_args.kwargs["payload"]["raw"])
        email = BytesParser(policy=policy.default).parsebytes(raw)
        self.assertEqual(str(email["To"]), "internship@lanmea.com")
        self.assertEqual(str(email["Subject"]), "Application for Software Intern")
        self.assertEqual(email.get_body().get_content().strip(), "My reviewed note")
        attachment, = email.iter_attachments()
        self.assertEqual(attachment.get_filename(), RESUME)
        self.assertEqual(attachment.get_payload(decode=True), b"%PDF-1.4 fixture")
        self.assertContains(self.client.get(reverse("tracking")), "sent123")
        self.assertFalse(Application.objects.exists())
        msg = {"id": "reply123", "thread_id": "thread123", "subject": "Interview invitation",
               "sender": "hr@lanmea.com", "time": timezone.now().isoformat()}
        self.assertEqual(import_mail([dict(msg, sender="hr@elsewhere.invalid")]), 0)
        self.assertEqual(import_mail([msg, msg]), 1)
        self.assertEqual(Application.objects.get().stage, "interview")
        self.assertEqual(WebApproval.objects.get().state, "confirmed")

    @patch("core.mail_tracking.save_private")
    @patch("core.mail_tracking.request_json", return_value={"emailAddress": "someoneelse@example.org"})
    @patch("core.mail_tracking.exchange", return_value={"scope": READ + " " + SEND, "refresh_token": "test", "access_token": "test"})
    def test_oauth_rejects_different_sender(self, exchange, profile, save):
        with self.assertRaisesMessage(ValueError, "application profile"):
            finish_auth("code", "verifier", "candidate@example.org")
        save.assert_not_called()
