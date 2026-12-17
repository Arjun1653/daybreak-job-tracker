from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import JobMatch, Profile
from .review_evidence import ReviewError, cached_review, review_opening


@override_settings(DAYBREAK_OLLAMA_URL="http://127.0.0.1:11434", DAYBREAK_OLLAMA_MODEL="qwen2.5-coder:7b")
class ReviewEvidenceTests(TestCase):
    def setUp(self):
        self.profile = Profile.objects.create(full_name="Test Person")
        self.job = JobMatch.objects.create(
            profile=self.profile, board="lever:example", posting_id="42", url="https://jobs.lever.co/example/42",
            title="Software Intern", internship=True, status="review", score=40,
            description="Work with the backend team. The stipend is up to INR 40,000 per month based on performance.",
            reasons=["Comparable INR compensation unverified", "Location: Bengaluru"], last_seen=timezone.now(),
        )
        self.action = reverse("qwen_review", args=[self.job.pk])
        self.detail = reverse("detail", args=[self.job.pk])

    @patch("core.review_evidence.ollama_chat", return_value={"pay": ["INR 40,000 per month", "USD 900 per week"]})
    def test_dashboard_saves_only_grounded_evidence_with_context(self, chat):
        self.assertContains(self.client.get(self.detail), "Find evidence with Qwen")
        response = self.client.post(self.action, follow=True)
        self.assertContains(response, "up to INR 40,000 per month based on performance")
        self.assertNotContains(response, "USD 900 per week")
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, "review")
        self.assertEqual(self.job.reasons[0], "Comparable INR compensation unverified")
        self.assertEqual(self.job.review_evidence["discarded"], 1)
        self.client.post(self.action)
        chat.assert_called_once()

        JobMatch.objects.filter(pk=self.job.pk).update(description="Compensation details pending.")
        self.assertNotContains(self.client.get(self.detail), "up to INR 40,000")
        self.assertContains(self.client.get(self.detail), "Find evidence with Qwen")

    @patch("core.review_evidence.ollama_chat", side_effect=ReviewError("Ollama is unavailable."))
    def test_outage_preserves_review_and_allows_retry(self, chat):
        response = self.client.post(self.action, follow=True)
        self.assertContains(response, "Ollama is unavailable.")
        self.assertContains(response, "Comparable INR compensation unverified")
        self.assertContains(response, "Find evidence with Qwen")
        self.job.refresh_from_db()
        self.assertFalse(self.job.review_evidence)

    @patch("core.review_evidence.ollama_chat", return_value={"pay": []})
    def test_batch_excludes_index_cards_and_deduplicates_mirrors(self, chat):
        for posting_id, board, url in [
            ("mirror", "lever:example", self.job.url + "?utm_source=mirror"),
            ("index", "careers:go-careers", "https://example.org/intern"),
        ]:
            JobMatch.objects.create(
                profile=self.profile, board=board, posting_id=posting_id, url=url, title="Software Intern",
                description=self.job.description, internship=True, status="review", score=35, reasons=self.job.reasons,
                last_seen=self.job.last_seen,
            )
        output = StringIO()
        call_command("review_jobs", limit=3, stdout=output)
        self.assertIn("Reviewed 1 openings", output.getvalue())
        chat.assert_called_once()
        self.job.refresh_from_db()
        self.assertEqual(cached_review(self.job)["checks"][0]["passages"], [])

    def test_result_from_an_old_posting_is_not_saved(self):
        def change_listing(fields, checks):
            JobMatch.objects.filter(pk=self.job.pk).update(description="Compensation details pending.")
            return {"pay": ["INR 40,000 per month"]}

        with patch("core.review_evidence.ollama_chat", side_effect=change_listing):
            with self.assertRaisesMessage(ReviewError, "opening changed"):
                review_opening(self.job)
        self.job.refresh_from_db()
        self.assertFalse(self.job.review_evidence)

    @patch("core.review_evidence.ollama_chat", return_value={"pay": [
        "Competitive stipend", "a guaranteed honorarium of thirty-five thousand rupees each month",
    ]})
    def test_pay_requires_specific_evidence_and_accepts_amounts_written_out(self, chat):
        self.job.description = (
            "Competitive stipend. " + "About the project. " * 12
            + "Interns receive a guaranteed honorarium of thirty-five thousand rupees each month."
        )
        self.job.save(update_fields=["description"])
        result, _ = review_opening(self.job)
        self.assertEqual(result["discarded"], 1)
        self.assertIn("thirty-five thousand rupees", result["checks"][0]["passages"][0])
