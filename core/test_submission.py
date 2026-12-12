from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import Mock

from django.test import TransactionTestCase
from django.utils import timezone

from .application_browser import submit_on_page
from .models import Application, JobMatch, Profile, SubmissionAttempt
from .submission import SubmissionError, confirm_receipt, packet, send

SLUG = "102baaa3-14fc-454a-ad8b-78631d2665cb"


class SubmissionTests(TransactionTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        (self.base / "private").mkdir()
        self.pdf = self.base / "private" / "resume.pdf"
        self.pdf.write_bytes(b"%PDF-1.4 test resume")
        self.settings_override = self.settings(BASE_DIR=self.base)
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.profile = Profile.objects.create(full_name="Test Candidate", application_email="test@example.org")
        self.job = self.make_job("lever:example", f"https://jobs.lever.co/example/{SLUG}")

    def make_job(self, board, url):
        return JobMatch.objects.create(profile=self.profile, board=board, posting_id=SLUG, title="Software Intern",
                                       url=url, internship=True, status="match", score=90, last_seen=timezone.now())

    def token(self, answers=None):
        return packet(self.job, "resume.pdf", answers or {})[3]

    def test_approval_binds_answers_file_and_opening(self):
        token = self.token()
        submit = Mock()
        with self.assertRaises(SubmissionError):
            send(self.job, "resume.pdf", {"Question": "New answer"}, token, submit)
        self.pdf.write_bytes(b"%PDF-1.4 different file")
        with self.assertRaises(SubmissionError):
            send(self.job, "resume.pdf", {}, token, submit)
        self.job.active = False
        with self.assertRaises(SubmissionError):
            send(self.job, "resume.pdf", {}, token, submit)
        submit.assert_not_called()
        self.assertFalse(SubmissionAttempt.objects.exists())

    def test_pre_click_failure_can_retry_but_ambiguous_click_cannot(self):
        token = self.token()
        with self.assertRaisesMessage(SubmissionError, "Phone"):
            send(self.job, "resume.pdf", {}, token, Mock(side_effect=SubmissionError("Phone required")))
        self.assertEqual(SubmissionAttempt.objects.get().state, "blocked")

        def timeout(*args):
            args[-1]()
            raise TimeoutError()
        with self.assertRaisesMessage(SubmissionError, "may have reached"):
            send(self.job, "resume.pdf", {}, token, timeout)
        attempt = SubmissionAttempt.objects.get()
        self.assertEqual(attempt.state, "uncertain")
        self.assertFalse(Application.objects.exists())
        with self.assertRaisesMessage(SubmissionError, "uncertain"):
            send(self.job, "resume.pdf", {}, token, timeout)
        confirm_receipt(attempt.attempt_id, self.job, "Employer confirmation #100")
        self.assertEqual(Application.objects.get().notes, "Employer confirmation #100")

    def test_assisted_receipt_and_duplicate_guard(self):
        url = "https://example.org/careers/test-123"
        token = packet(self.job, "resume.pdf", {}, url)[3]
        submit = Mock()
        send(self.job, "resume.pdf", {}, token, submit, url)
        submit.assert_not_called()
        with self.assertRaisesMessage(SubmissionError, "submitting"):
            send(self.job, "resume.pdf", {}, self.token(), submit)
        confirm_receipt(SubmissionAttempt.objects.get().attempt_id, self.job, "Received #123")
        with self.assertRaisesMessage(SubmissionError, "already has"):
            send(self.job, "resume.pdf", {}, token, submit, url)

    @skipUnless(find_spec("playwright"), "Run inside the applicant service for browser coverage")
    def test_hosted_forms_through_receipt_and_tracker(self):
        from playwright.sync_api import sync_playwright

        jobs = [self.job, self.make_job("ashby:example", f"https://jobs.ashbyhq.com/example/{SLUG}"),
                self.make_job("greenhouse:example", "https://job-boards.greenhouse.io/example/jobs/123")]
        for job in jobs:
            with self.subTest(board=job.board):
                received = []
                def with_browser(*args):
                    with sync_playwright() as pw:
                        browser = pw.chromium.launch()
                        page = browser.new_page()
    
                        def serve(route):
                            if route.request.method == "POST":
                                received.append(route.request.post_data_buffer)
                                route.fulfill(content_type="text/html", body="<h1>Application submitted!</h1>")
                                return
                            route.fulfill(content_type="text/html", body="""
                            <h1>Software Intern</h1>
                            <form method="post" enctype="multipart/form-data">
                            <label>Full name<input name="name" required></label>
                            <label>Email<input type="email" name="email" required></label>
                            <label>Resume<input type="file" name="resume" required></label>
                            <label>Start date<input name="date" required></label>
                            <button type="submit">Submit application</button></form>""")
                        page.route("**/*", serve)
                        return submit_on_page(page, *args)
                answers = {"Start date": "June 1"}
                token = packet(job, "resume.pdf", answers)[3]
                receipt = send(job, "resume.pdf", answers, token, with_browser)
                self.assertIn("Application submitted!", receipt)
                self.assertEqual(len(received), 1)
                for value in (b"Test Candidate", b"test@example.org", b"June 1", self.pdf.read_bytes()):
                    self.assertIn(value, received[0])
                self.assertTrue(Application.objects.filter(job=job).exists())
