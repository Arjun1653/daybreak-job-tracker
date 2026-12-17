from datetime import timedelta
from unittest.mock import patch
from urllib.error import URLError

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from .boards import Posting
from .discovery import refresh
from .matching import evaluate
from .models import JobMatch, Profile
from .models import CompanyWatch
from .company_discovery import ats_board, discover_companies
from .web_discovery import run_web_discovery
from django.test import override_settings
from .career_pages import employer_job, index_leads, same_origin
from bs4 import BeautifulSoup


PREFS = {
    "internship": {"minimum_monthly_inr": 30000, "preferred_end_month": "2027-06"},
    "full_time": {"annual_inr_must_exceed": 1200000, "annual_inr_prefer_above": 1500000},
    "professional_experience_months": 0, "remote_from_india": True,
    "onsite_or_hybrid_cities_ranked": ["Hyderabad", "Bengaluru", "Pune", "Mumbai"],
}


def posting(title="Software Engineer Intern", location="Bangalore", description="₹30,000/month"):
    return Posting("123", title, "https://example.org/jobs/123", location, description)


class MatchingTests(SimpleTestCase):
    def test_company_and_index_stipends(self):
        self.assertEqual(evaluate(posting(description="₹40,000–60,000 / month"), PREFS)["status"], "match")
        role = posting(description="Full-time internship with a monthly stipend of INR 30,000")
        self.assertEqual(evaluate(role, PREFS)["status"], "match")
        role.review_note = "Third-party estimate"
        self.assertEqual(evaluate(role, PREFS)["status"], "review")
        role.review_note = ""
        role.description = "Monthly stipend of INR 20,000–40,000."
        self.assertEqual(evaluate(role, PREFS)["status"], "review")
        role.description = "₹40,000/month performance-based incentive"
        self.assertEqual(evaluate(role, PREFS)["status"], "review")

    def test_external_and_expired_listings(self):
        self.assertIsNone(same_origin("https://a.example/careers", "//elsewhere.example/job"))
        html = '<script type="application/ld+json">{"@type":"JobPosting","validThrough":"2026-01-01"}</script>'
        self.assertIsNone(employer_job("lanmea", "https://example.org/job", BeautifulSoup(html, "html.parser"), "2026-12-11"))
        html = '<article class="job-card" data-window-end="2026-01-01"></article>'
        self.assertEqual(index_leads(BeautifulSoup(html, "html.parser"), "https://example.org", "2026-12-11"), [])

    def test_compensation_boundaries(self):
        for value, expected in [("INR 30k/month", "match"), ("₹29,999/month", "skip"),
                                ("₹25k–35k/month", "review"), ("up to INR 40000/month", "review"),
                                ("competitive stipend", "review"), ("USD 40000/month", "review")]:
            with self.subTest(value=value):
                self.assertEqual(evaluate(posting(description=value), PREFS)["status"], expected)
        for pay, expected in [("12 LPA", "skip"), ("12.1 LPA", "match"), ("10–16 LPA", "review")]:
            self.assertEqual(evaluate(posting(title="New Grad Software Engineer", description=pay), PREFS)["status"], expected)

    def test_location_experience_and_end_date(self):
        status = lambda job: evaluate(job, PREFS)["status"]
        self.assertEqual(status(posting(location="US Remote")), "skip")
        self.assertEqual(status(posting(location="Remote")), "review")
        self.assertEqual(status(posting(location="India Remote")), "match")
        self.assertEqual(status(posting(location="Delhi")), "skip")
        self.assertEqual(status(posting(description="INR 40000/month; minimum 2 years of work experience")), "skip")
        self.assertEqual(status(posting(title="SDE II")), "skip")
        june = evaluate(posting(description="INR 30000/month through June 2027"), PREFS)
        self.assertGreater(june["score"], evaluate(posting(), PREFS)["score"])

    def test_shortlist_requires_comparable_employer_pay(self):
        for description, status in [
            ("Monthly stipend of INR 25,000 to 40,000.", "review"),
            ("Performance-based stipend of ₹45,000/month.", "review"),
            ("Base stipend ₹30,000/month plus a bonus of ₹10,000/month.", "match"),
            ("Monthly stipend of INR 30,000.", "match"),
        ]:
            with self.subTest(description=description):
                self.assertEqual(evaluate(posting(description=description), PREFS)["status"], status)
        job = posting(description="₹40,000/month.")
        official = evaluate(job, PREFS)
        job.compensation = "INR 40000/month"
        self.assertEqual(evaluate(job, PREFS)["status"], "match")
        job.review_note = "Third-party estimate"
        indexed = evaluate(job, PREFS)
        self.assertEqual(indexed["status"], "review")
        self.assertLess(indexed["score"], official["score"])
        job.review_note = ""
        job.compensation = "INR 35000/month"
        self.assertEqual(evaluate(job, PREFS)["status"], "review")
        job = posting(title="New Grad Software Engineer", description="18 LPA CTC")
        self.assertEqual(evaluate(job, PREFS)["status"], "review")

    def test_experience_is_read_with_its_own_qualification(self):
        for requirement, status in [
            ("Experience: 2 to 3 years. Python preferred.", "skip"),
            ("2–3 years of backend engineering. AWS preferred.", "skip"),
            ("5+ years building infrastructure or platform software.", "skip"),
            ("Must have 6 months of software development experience.", "skip"),
            ("6 months of experience preferred.", "review"),
            ("0–1 years in software development.", "match"),
            ("Our team has 10 years of industry experience. This is a new grad role.", "match"),
        ]:
            with self.subTest(requirement=requirement):
                job = posting(title="Software Engineer", description=f"15 LPA.\n{requirement}")
                self.assertEqual(evaluate(job, PREFS)["status"], status)


class RefreshTests(TestCase):
    @override_settings(BRAVE_SEARCH_API_KEY="test")
    @patch("core.web_discovery.fetch")
    @patch("core.web_discovery.search")
    @override_settings(DAYBREAK_OLLAMA_SEARCH=False)
    def test_search_verifies_ats_and_preserves_other_leads(self, search, fetch):
        Profile.objects.create(full_name="Candidate", search_preferences=PREFS)
        search.return_value = [
            {"url": "https://jobs.lever.co/example/123", "title": "Example internship", "description": "Internship"},
            {"url": "https://example.com/careers/intern", "title": "Company internship",
             "description": "INR 40000/month internship"},
        ]
        job = posting()
        job.url = "https://jobs.lever.co/example/123"
        fetch.return_value = [job]
        run_web_discovery()
        self.assertEqual(CompanyWatch.objects.get(board="lever:example").state, "watching")
        self.assertEqual(CompanyWatch.objects.get(board="").state, "review")
        self.assertEqual(search.call_count, 4)
        run_web_discovery()
        self.assertEqual(CompanyWatch.objects.count(), 2)

    @patch("core.company_discovery.fetch")
    @patch("core.company_discovery.read_page")
    @patch("core.company_discovery.fetch_careers")
    def test_company_discovery_only_adds_verified_boards_and_preserves_disabled(self, leads, pages, fetch_board):
        Profile.objects.create(full_name="Candidate", search_preferences=PREFS)
        lead = posting(description="Index lists employer: Example")
        lead.compensation = "₹40,000/month"
        lead.url = "https://go-careers.github.io/jobs/example/"
        lead.review_note = "Index"
        leads.return_value = [lead]
        pages.side_effect = lambda url: ("User-agent: *\nAllow: /" if url.endswith("robots.txt") else
                                         '<a id="apply-link" href="https://jobs.lever.co/example/123">Apply</a>')
        verified = posting()
        verified.url = "https://jobs.lever.co/example/123"
        fetch_board.return_value = [verified]
        discover_companies()
        company = CompanyWatch.objects.get()
        self.assertEqual((company.board, company.state), ("lever:example", "watching"))
        company.state = "disabled"
        company.save()
        discover_companies()
        company.refresh_from_db()
        self.assertEqual(company.state, "disabled")
        self.assertEqual(CompanyWatch.objects.count(), 1)
        self.assertIsNone(ats_board("https://jobs.lever.co.attacker.example/example"))

    @patch("core.discovery.fetch")
    def test_refresh_persists_application_deadline_and_closes_expired_role(self, fetch):
        profile = Profile.objects.create(full_name="Candidate", search_preferences=PREFS)
        deadline = timezone.localdate() + timedelta(days=2)
        job = posting(description=f"₹30,000/month. Apply by {deadline}. Internship runs through June 2099.")
        fetch.return_value = [job]
        refresh(profile, "lever:example")
        record = JobMatch.objects.get()
        self.assertEqual(timezone.localtime(record.closes_at).date(), deadline)

        expired = timezone.localdate() - timedelta(days=1)
        job.description = f"₹30,000/month. Application deadline: {expired}."
        refresh(profile, "lever:example")
        record.refresh_from_db()
        self.assertFalse(record.active)

    @patch("core.discovery.fetch")
    def test_refresh_updates_closes_reopens_and_preserves_on_failure(self, fetch):
        profile = Profile.objects.create(full_name="Candidate", search_preferences=PREFS)
        def run():
            refresh(profile, "lever:example")
        fetch.return_value = [posting()]
        run()
        run()
        self.assertEqual(JobMatch.objects.count(), 1)
        fetch.side_effect = URLError("unavailable")
        with self.assertRaises(URLError):
            run()
        self.assertTrue(JobMatch.objects.get().active)
        fetch.side_effect = None
        fetch.return_value = []
        run()
        self.assertFalse(JobMatch.objects.get().active)
        fetch.return_value = [posting(description="Unpaid internship")]
        run()
        job = JobMatch.objects.get()
        self.assertTrue(job.active)
        self.assertEqual(job.status, "skip")
