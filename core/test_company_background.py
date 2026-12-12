from unittest.mock import patch

from bs4 import BeautifulSoup
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .company_background import check_company, directory_indexes, refresh_backgrounds
from .models import JobMatch, Profile


class BackgroundTests(TestCase):
    def test_directory_identity_and_website_fallback(self):
        row = {"name": "Copper Finch", "url": "https://www.ycombinator.com/companies/copper-finch",
               "website": "https://copper.example/", "one_liner": "Builds sensors", "team_size": 20}
        indexes = directory_indexes([row, dict(row, website="https://other.example/", one_liner="Other")])
        self.assertEqual(check_company("Copper Finch", "", *indexes)["method"], "Background unconfirmed")
        result = check_company("Copper Finch", row["website"], *indexes)
        self.assertEqual((result["method"], result["team_size"]), ("Directory website match", 20))
        with patch("core.company_background.employer_reader") as reader:
            reader.return_value.return_value = BeautifulSoup('<meta name="description" content="Builds motors">', "html.parser")
            result = check_company("Copper Finch", "https://different.example", *indexes)
            self.assertEqual(result["summary"], "Builds motors")
            self.assertEqual(result["source"], "https://different.example")

    @patch("core.company_background.search_company_website", return_value=None)
    @patch("core.company_background.read_directory")
    def test_scan_caches_results_per_index_employer_and_renders_them(self, directory, search):
        directory.return_value = [{"name": "Copper Finch", "url": "https://www.ycombinator.com/companies/copper-finch",
                                   "one_liner": "Builds sensors", "industry": "Hardware"}]
        profile = Profile.objects.create(full_name="Candidate")
        for company in ["Copper Finch", "Unmatched"]:
            JobMatch.objects.create(profile=profile, board="careers:go-careers", posting_id=company,
                                    title="Software Intern", description="Index lists employer: " + company,
                                    url="https://example.org/" + company.split()[0], last_seen=timezone.now(),
                                    internship=True, score=70, status="review")
        for _ in range(2):
            refresh_backgrounds(JobMatch.objects.all())
        directory.assert_called_once()
        search.assert_called_once_with("Unmatched")
        inbox = self.client.get(reverse("openings"))
        self.assertContains(inbox, "Directory name match")
        self.assertContains(inbox, "Background unconfirmed")
        job = JobMatch.objects.get(posting_id="Copper Finch")
        detail = self.client.get(reverse("detail", args=[job.pk]))
        self.assertContains(detail, "Builds sensors")
        self.assertContains(detail, directory.return_value[0]["url"])
