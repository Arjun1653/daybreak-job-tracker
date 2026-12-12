from types import SimpleNamespace
from unittest.mock import patch

from bs4 import BeautifulSoup
from django.test import TestCase

from .models import CompanyWatch
from .test_discovery import PREFS, posting
from .verify_leads import resolve


class VerificationTest(TestCase):
    @patch("core.verify_leads.fetch")
    @patch("core.verify_leads.employer_reader")
    @patch("core.verify_leads.search")
    def test_employer_link_role_and_lower_pay_bound(self, search, reader, feed):
        lead = CompanyWatch(company="Software Engineer Intern at Example Labs | listing",
                            source_url="https://index.example/1", stipend="INR 50000/month")
        search.return_value = [{"url": "https://example.com.evil.org/jobs"},
                               {"url": "https://example.com/hiring"}]
        reader.return_value.return_value = BeautifulSoup(
            '<title>Example Labs</title><a href="https://jobs.lever.co/legacy-name">Careers</a>', "html.parser")
        profile = SimpleNamespace(search_preferences=PREFS)
        for title, pay, expected in [
            ("Software Engineer Intern", "₹30,000/month", True),
            ("Software Engineer Intern", "₹20,000–50,000/month", False),
            ("Software Engineer Intern", "Competitive stipend", False),
            ("Software Engineer Intern", "Performance-based stipend of ₹40,000/month", False),
            ("Data Engineer Intern", "₹50,000/month", False),
        ]:
            with self.subTest(pay=pay, title=title):
                feed.return_value = [posting(title=title, description=pay)]
                result = resolve(lead, [profile])
                self.assertEqual(result.get("state") == "watching", expected)
                self.assertEqual(result["verification"]["homepage"], "https://example.com/")
                if expected:
                    self.assertEqual(result["board"], "lever:legacy-name")
                    self.assertEqual(result["verification"]["monthly_low"], 30000)
