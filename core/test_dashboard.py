import base64
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .mail_tracking import READ, SEND, finish_auth, import_mail
from .models import Application, DiscoveryRun, InboxDismissal, JobMatch, Profile, WebApproval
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

    def test_shortlist_shows_deadlines_and_fit_and_orders_by_source(self):
        now = timezone.now()
        self.job.status = "review"
        self.job.score = 20
        self.job.closes_at = now + timedelta(days=2)
        self.job.reasons = ["Check whether stated experience is mandatory", "Profile skill overlap: Python, Django"]
        self.job.save()
        for slug, board, score, closes in [
            ("regular", "lever:example", 60, None),
            ("index", "careers:go-careers", 95, now + timedelta(days=1)),
            ("expired", "lever:example", 99, now - timedelta(minutes=1)),
        ]:
            JobMatch.objects.create(profile=self.job.profile, board=board, posting_id=slug, title=slug,
                url=f"https://example.org/jobs/{slug}", status="review", internship=True, score=score,
                last_seen=now, closes_at=closes)
        response = self.client.get(reverse("openings"))
        self.assertEqual([job.title for job in response.context["page"]], ["Software Intern", "regular", "index"])
        self.assertContains(response, "Apply by")
        self.assertContains(response, "Check whether stated experience is mandatory")
        self.assertContains(response, "Python, Django")
        expired = JobMatch.objects.get(posting_id="expired")
        self.assertContains(self.client.get(reverse("detail", args=[expired.pk])), "Closed")

    def test_delete_removes_duplicate_rows_and_skips_rediscovery(self):
        from .boards import Posting
        from .discovery import refresh
        from .test_discovery import PREFS

        profile = self.job.profile
        profile.search_preferences = PREFS
        profile.save()
        other_profile = Profile.objects.create(full_name="Second candidate", search_preferences=PREFS)
        original = self.job.url
        clone = JobMatch.objects.get(pk=self.job.pk)
        clone.pk = None
        clone.posting_id = "mirror"
        clone.url = original + "/?utm_source=feed"
        clone.save()
        action = reverse("decline_opening", args=[self.job.pk])
        self.assertContains(self.client.get(action), "Delete this role?")
        self.assertEqual(self.client.post(action).status_code, 400)
        self.assertEqual(JobMatch.objects.count(), 2)
        self.client.post(action, {"confirm": "delete", "url": original})
        self.assertFalse(JobMatch.objects.exists())
        self.assertFalse(InboxDismissal.objects.exists())
        roles = [Posting("123", "Software Intern", original + "-moved", "Pune", ""),
                 Posting("new-id", "Software Intern", original + "?utm_source=new", "Pune", ""),
                 Posting("other", "Another Intern", original + "-unrelated", "Pune", "")]
        with patch("core.discovery.fetch", return_value=roles):
            refresh(profile, self.job.board)
            refresh(other_profile, self.job.board)
        self.assertEqual(list(JobMatch.objects.filter(profile=profile).values_list("posting_id", flat=True)), ["other"])
        self.assertEqual(JobMatch.objects.filter(profile=other_profile).count(), 3)

    def test_delete_preserves_tracked_application(self):
        Application.objects.create(job=self.job, applied_on=timezone.localdate())
        response = self.client.post(reverse("decline_opening", args=[self.job.pk]),
                                    {"confirm": "delete", "url": self.job.url}, follow=True)
        self.assertContains(response, "has application activity")
        self.assertTrue(JobMatch.objects.filter(pk=self.job.pk).exists())

    @patch("core.dashboard.fulfill_approval.delay")
    def test_hidden_opening_persists_across_refresh_and_blocks_old_preview(self, delay):
        preview = self.client.post(self.detail, {"label": "Email body", "value": "Test"})
        hide = reverse("hide_opening", args=[self.job.pk])
        self.assertContains(self.client.get(reverse("openings")), hide)
        self.assertContains(self.client.get(hide), "All current and future openings at Lanmea")
        self.assertEqual(self.client.post(hide, {"scope": "company", "reason": "typo"}).status_code, 400)
        self.assertFalse(InboxDismissal.objects.exists())
        response = self.client.post(hide + "?group=all", {"scope": "opening", "reason": "link_unavailable"})
        self.assertRedirects(response, reverse("openings") + "?group=all")
        self.client.post(self.approve, {"packet": preview.context["sealed"]})
        delay.assert_not_called()
        JobMatch.objects.filter(pk=self.job.pk).update(active=True, last_seen=timezone.now())
        self.job.pk = None
        self.job.posting_id = "duplicate"
        self.job.url += "/?utm_source=mirror"
        self.job.save()
        self.assertFalse(inventory().exists())
        self.assertEqual(self.client.get(reverse("openings")).context["total"], 0)
        rule = InboxDismissal.objects.get()
        change = reverse("change_dismissal", args=[rule.pk])
        self.client.post(change, {"action": "save", "reason": "unable_to_apply"})
        rule.refresh_from_db()
        self.assertEqual(rule.reason, "unable_to_apply")
        self.assertContains(self.client.get(reverse("hidden_items")), "Software Intern")
        self.client.post(change, {"action": "restore"})
        self.assertEqual(self.client.get(reverse("openings")).context["total"], 1)
        self.assertFalse(Application.objects.exists())

    def test_company_hide_covers_new_roles_and_leaves_other_index_employers_visible(self):
        def index_job(company):
            return JobMatch.objects.create(
                profile=self.job.profile, board="careers:go-careers", posting_id=company, url="https://example.org/" + company,
                description="Index lists employer: " + company, title="Backend Intern", active=True,
                last_seen=timezone.now(), status="review", score=50, internship=True)

        rule_data = {"scope": "company", "reason": "not_working"}
        hide = reverse("hide_opening", args=[self.job.pk])
        self.client.post(hide, rule_data)
        self.client.post(hide, rule_data)
        self.assertEqual(InboxDismissal.objects.count(), 1)
        indexed = index_job("LANMEA")
        other = index_job("Other")
        self.assertEqual(list(inventory()), [other])
        self.client.post(reverse("change_dismissal", args=[InboxDismissal.objects.get().pk]), {"action": "restore"})
        self.client.post(reverse("hide_opening", args=[indexed.pk]), rule_data)
        self.assertEqual(list(inventory()), [other])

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
