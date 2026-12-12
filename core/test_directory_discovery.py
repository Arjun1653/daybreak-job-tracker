import json
from unittest.mock import MagicMock, patch
from django.test import TestCase
from bs4 import BeautifulSoup
from .directory_discovery import discover_directory, hiring_links
from .custom_careers import career_snapshot, indexed_posts
from .employer_pages import employer_reader
from .models import CompanyWatch


class DirectoryTests(TestCase):
    @patch("core.employer_pages.read_public")
    def test_canonical_redirect_checks_destination_robots(self, get):
        pages = {
            "https://acme.example/robots.txt": (404, "", None),
            "https://acme.example/jobs": (301, "", "https://www.acme.example/careers/"),
            "https://www.acme.example/robots.txt": (200, "User-agent: *\nDisallow: /careers", None),
        }
        get.side_effect = pages.__getitem__
        with self.assertRaisesRegex(ValueError, "disallowed"):
            employer_reader("https://acme.example")("https://acme.example/jobs")
        self.assertEqual(get.call_count, 3)

    @patch("core.employer_pages.read_public")
    def test_redirect_loop_and_outside_origin_are_bounded(self, get):
        for target, reason in [("/jobs", "loop"), ("https://elsewhere.example/jobs", "outside")]:
            get.side_effect = [(404, "", None), (302, "", target)]
            with self.assertRaisesRegex(ValueError, reason):
                employer_reader("https://acme.example")("https://acme.example/jobs")

    def test_hash_tracks_only_named_hiring_section(self):
        url = "https://acme.example/about#careers"
        def snapshot(status, news):
            html = (f'<main><h2 id="careers">Careers</h2><p>{status} hiring for the operations team'
                    f' at our Bangalore office.</p><h2>News</h2><p>{news}</p></main>')
            return career_snapshot(BeautifulSoup(html, "html.parser"), url)
        self.assertEqual(snapshot("Actively", "old"), snapshot("Actively", "new"))
        self.assertNotEqual(snapshot("Actively", "old"), snapshot("Paused", "old"))

    def test_partial_job_index_is_rejected(self):
        base = "https://acme.example/jobs"
        page = BeautifulSoup('<a href="/jobs/one">One</a><a href="/jobs/two">Two</a>', "html.parser")
        good = BeautifulSoup('<script type="application/ld+json">{"@type":"JobPosting","title":"One"}</script>', "html.parser")
        with self.assertRaisesRegex(ValueError, "missing a unique"):
            indexed_posts(lambda url: good if url.endswith("/one") else page, page, base)

    def test_hosted_index_only_fetches_internship_details(self):
        base = "https://careers.kula.ai/acme"
        html = "".join(f'<div class="chakra-card"><p class="chakra-text">{role}</p>'
                       '<p class="chakra-text">Hyderabad</p>'
                       f'<a href="/acme/{slug}">Apply Now</a></div>'
                       for role, slug in [("Engineer", "1-engineer"), ("Software Intern", "2-intern")])
        job = {"@type": "JobPosting", "title": "Software Intern",
               "baseSalary": {"currency": "INR", "value": {"value": 35000, "unitText": "MONTH"}}}
        read = MagicMock(return_value=BeautifulSoup(
            f'<script type="application/ld+json">{json.dumps(job)}</script>', "html.parser"))
        posts = indexed_posts(read, BeautifulSoup(html, "html.parser"), base)
        read.assert_called_once_with(base + "/2-intern")
        self.assertEqual([p.title for p in posts], ["Engineer", "Software Intern"])
        self.assertIn("35000", posts[1].compensation)

    def test_placement_marketplace_excluded(self):
        vahan = BeautifulSoup('<a href="/jobs/">Jobs</a><a href="/jobs/mumbai/">Jobs</a>'
                              '<a href="/careers/">Careers</a>', "html.parser")
        self.assertEqual(hiring_links(vahan, "https://www.vahan.ai/"), ["https://www.vahan.ai/careers/"])
        doc = BeautifulSoup('<a href="/jobs">Jobs</a><a href="/hiring-drives">Jobs</a>'
                            '<a href="https://acciojob.keka.com/careers">Careers</a>', "html.parser")
        self.assertEqual(hiring_links(doc, "https://acciojob.com/"), ["https://acciojob.keka.com/careers"])

    @patch("core.directory_discovery.fetch", return_value=[])
    @patch("core.directory_discovery.employer_reader")
    @patch("core.directory_discovery.urlopen")
    def test_discovers_employer_board_without_matching_vacancy(self, urlopen, reader, fetch):
        response = MagicMock()
        response.read.return_value = json.dumps([{"name": "Acme", "status": "Active",
            "regions": ["India"], "website": "https://acme.example/",
            "url": "https://www.ycombinator.com/companies/acme"}]).encode()
        urlopen.return_value.__enter__.return_value = response
        reader.return_value.return_value = BeautifulSoup(
            '<title>Acme</title><a href="https://jobs.lever.co/acme">Careers</a>', "html.parser")
        discover_directory()
        row = CompanyWatch.objects.get()
        self.assertEqual((row.state, row.board), ("watching", "lever:acme"))
        row.state = "disabled"
        row.save()
        discover_directory()
        row.refresh_from_db()
        self.assertEqual(row.state, "disabled")
        self.assertEqual(CompanyWatch.objects.count(), 1)
