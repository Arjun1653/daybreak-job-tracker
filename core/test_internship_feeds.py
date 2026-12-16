import json
from unittest.mock import patch

from bs4 import BeautifulSoup
from django.test import TestCase, override_settings

from .boards import Posting
from .deleted_openings import delete_opening
from .discovery import refresh
from .employer_pages import EmployerPageGone
from .internship_feeds import discover_internships, read_index, workday_posting
from .models import CompanyWatch, DiscoveryRun, JobMatch, Profile
from .scan_session import scan_session
from .test_discovery import PREFS


@override_settings(JOB_BOARDS=[])
class InternshipFeedTests(TestCase):
    def setUp(self):
        self.profile = Profile.objects.create(full_name="Example Candidate", search_preferences=PREFS)
        self.url = "https://jobs.lever.co/example/one"
        self.lead = Posting("", "Backend Intern", self.url, "Pune", "", compensation="INR 80000/month")

    @patch("core.internship_feeds.urlopen")
    def test_admits_only_open_india_rows_and_ignores_directory_pay(self, get):
        response = get.return_value.__enter__.return_value
        row = {"title": self.lead.title, "url": self.url, "location": "Pune", "locationCountryCode": "IN",
               "locations": ["Pune"], "status": "open", "compensation": "INR 80000/month"}
        response.read.return_value = json.dumps({"listings": [row, dict(row, locationCountryCode="US")]}).encode()
        self.assertEqual([item.url for item in read_index("Open Tech Internships")], [self.url])
        response.read.return_value = json.dumps([row, dict(row, status="closed"), dict(row, url="file:///bad")]).encode()
        lead, = list(read_index("India Tech Internships"))
        self.assertEqual(lead.compensation, "")

    @patch("core.boards.read_json")
    @patch("core.internship_feeds.read_index")
    def test_exact_job_only_reuse_live_pay_and_delete(self, index, read):
        index.return_value = [self.lead]
        row = {"id": "one", "hostedUrl": self.url, "text": self.lead.title,
               "categories": {"location": "Pune"}, "descriptionPlain": "Build Python services"}
        read.return_value = [row, dict(row, id="other", hostedUrl=self.url + "-other")]
        with scan_session() as stats:
            discover_internships()
            refresh(self.profile, "lever:example")
        self.assertEqual(stats["internship_feeds"]["checked"], 1)
        read.assert_called_once()
        job = JobMatch.objects.get()
        self.assertEqual(job.status, "review")
        row["descriptionPlain"] = "INR 45000/month"
        refresh(self.profile, job.board)
        job.refresh_from_db()
        self.assertEqual(job.status, "match")
        delete_opening(job)
        refresh(self.profile, "lever:example")
        self.assertFalse(JobMatch.objects.exists())

    @patch("core.internship_feeds.fetch")
    @patch("core.internship_feeds.read_index")
    def test_one_source_down_title_mismatch_and_retry_window(self, index, fetch):
        index.side_effect = [TimeoutError(), [self.lead]]
        fetch.return_value = [Posting("one", "Other Intern", self.url, "Pune", "INR 50000/month")]
        with scan_session() as stats:
            self.assertEqual(discover_internships(), ["India Tech Internships index unavailable."])
        self.assertFalse(CompanyWatch.objects.exists())
        DiscoveryRun.objects.create(state="partial", search_stats=stats)
        index.side_effect = None
        index.return_value = [self.lead]
        discover_internships()
        fetch.assert_called_once()

    @patch("core.internship_feeds.employer_reader")
    @patch("core.internship_feeds.read_index")
    def test_workday_requires_matching_employer_posting_and_expires(self, index, reader):
        self.lead.url = "https://example.wd5.myworkdayjobs.com/Careers/job/Pune/Backend-Intern_R10"
        index.return_value = [self.lead]
        job = {"@type": "JobPosting", "identifier": {"value": "R10"}, "title": self.lead.title,
               "description": "INR 40000/month", "hiringOrganization": {"name": "Example"},
               "jobLocation": {"address": {"addressLocality": "Pune"}}}
        def render():
            return BeautifulSoup(f'<script type="application/ld+json">{json.dumps(job)}</script>', "html.parser")
        reader.return_value.side_effect = lambda url: render()
        with scan_session():
            discover_internships()
            board = CompanyWatch.objects.get().board
            refresh(self.profile, board)
        self.assertEqual(JobMatch.objects.get().status, "match")
        self.assertEqual(reader.call_count, 1)
        job["validThrough"] = "2099-01-02T02:30:00+05:30"
        refresh(self.profile, board)
        self.assertEqual(JobMatch.objects.get().closes_at.isoformat(), "2099-01-01T21:00:00+00:00")
        job["validThrough"] = "2020-01-01"
        refresh(self.profile, board)
        self.assertFalse(JobMatch.objects.get().active)
        job["identifier"]["value"] = "R11"
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            workday_posting(self.lead.url)
        with self.assertRaisesRegex(ValueError, "Invalid Workday"):
            workday_posting(self.lead.url.replace(".com/", ".com.example/"))
        reader.return_value.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            workday_posting(self.lead.url)
        reader.return_value.side_effect = EmployerPageGone("Employer page returned 410")
        self.assertEqual(workday_posting(self.lead.url), (None, ""))
