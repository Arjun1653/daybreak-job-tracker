from datetime import timedelta
from urllib.error import HTTPError
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from .boards import Posting, fetch
from .directory_discovery import discover_directory
from .discovery import refresh
from .models import CompanyWatch, DiscoveryRun, EvidenceItem, JobMatch, Profile
from .ollama import OllamaError
from .scan_session import SearchPaused, scan_session
from .search_plan import choose_query, query_plan
from .test_discovery import PREFS
from .verify_leads import verify_pending
from .web_discovery import lead_identity, run_web_discovery, search, useful_lead


@override_settings(DAYBREAK_OLLAMA_SEARCH=False)
class SearchPlanTests(TestCase):
    def setUp(self):
        self.profile = Profile.objects.create(full_name="Candidate", search_preferences=PREFS)

    def test_rotation_rewards_verified_results_and_explores_other_skills(self):
        for skill in ["Python", "Flutter", "PyTorch", "Private sample evidence"]:
            EvidenceItem.objects.create(profile=self.profile, category="skill", subject=skill)
        first = query_plan([self.profile])
        DiscoveryRun.objects.create(state="complete", search_stats={"queries": [
            {"family": "backend", "boards": 0, "leads": 2},
            {"family": "machine learning", "boards": 1, "leads": 0},
        ]})
        second = query_plan([self.profile])
        self.assertIn("Hyderabad", first[0][1])
        self.assertIn("Bengaluru", second[0][1])
        self.assertNotEqual(first[1], second[1])
        self.assertEqual([name for name, query in second],
                         ["machine learning", "hosted", "mobile developer", "graduate"])
        self.assertNotIn("Private", str(second))

    @override_settings(DAYBREAK_OLLAMA_SEARCH=True)
    @patch("core.search_plan.structured_chat")
    @patch("core.web_discovery.urlopen")
    def test_rate_limit_is_shared_with_verification_and_resets_each_scan(self, open_url, chat):
        open_url.side_effect = HTTPError("https://api.tavily.com/search", 429, "quota", {}, None)
        with scan_session() as stats:
            self.assertEqual(run_web_discovery(), ["Web search returned HTTP 429."])
            with self.assertRaises(SearchPaused):
                search("another query", "")
            self.assertEqual(stats["search_requests"], 1)
        with scan_session():
            with self.assertRaises(HTTPError):
                search("next scan", "")
        self.assertEqual(open_url.call_count, 2)
        chat.assert_not_called()

    @override_settings(DAYBREAK_OLLAMA_SEARCH=True, JOB_BOARDS=["lever:known"])
    @patch("core.search_plan.structured_chat", return_value={"option": 2})
    @patch("core.web_discovery.search")
    def test_ollama_replaces_one_query_using_observed_results(self, provider, chat):
        EvidenceItem.objects.create(profile=self.profile, category="skill", subject="Private sample evidence")
        hit = {"url": "https://jobs.lever.co/known/1", "title": "Backend Intern"}
        provider.side_effect = [[hit], [hit], [], []]
        baseline = query_plan([self.profile])

        with scan_session() as stats:
            self.assertEqual(run_web_discovery(), [])
        self.assertEqual(provider.call_count, 4)
        chat.assert_called_once()
        content = chat.call_args.args[1]
        self.assertEqual(content["observed"][0]["known_results"], 1)
        self.assertEqual(content["observed"][1]["duplicate_urls"], 1)
        self.assertNotIn("Private", str(content))
        actual = [call.args[0] for call in provider.call_args_list]
        expected = [query for _, query in baseline]
        expected[2] = content["options"][2]
        self.assertEqual(actual, expected)
        self.assertEqual(stats["queries"][2]["planner"], "ollama")

    @override_settings(DAYBREAK_OLLAMA_SEARCH=True)
    @patch("core.search_plan.structured_chat")
    @patch("core.web_discovery.search", return_value=[])
    def test_ollama_outage_or_invalid_option_uses_standard_query(self, provider, chat):
        baseline = query_plan([self.profile])
        for error, result in [(OllamaError("Offline"), None), (None, {"option": 999}), (None, {"option": True})]:
            with self.subTest(error=error, result=result), scan_session() as stats:
                provider.reset_mock()
                chat.side_effect, chat.return_value = error, result
                self.assertEqual(run_web_discovery(), [])
                self.assertEqual([call.args[0] for call in provider.call_args_list],
                                 [query for _, query in baseline])
                self.assertEqual(stats["queries"][2]["planner"], "fallback")

    @override_settings(DAYBREAK_OLLAMA_SEARCH=True)
    @patch("core.search_plan.structured_chat", return_value={"option": 1})
    def test_recent_unproductive_query_is_removed_from_choices(self, chat):
        previous = {"family": "backend", "query": "previous query", "boards": 0, "leads": 0}
        baseline = query_plan([self.profile])
        query, planner = choose_query(["PREVIOUS QUERY", "new query"], baseline,
                                      [{"queries": [previous]}], [previous])
        self.assertEqual((query, planner), ("new query", "ollama"))
        self.assertEqual(chat.call_args.args[1]["options"], {1: "new query"})

    @override_settings(JOB_BOARDS=[])
    @patch("core.web_discovery.search")
    @patch("core.boards.read_json")
    def test_board_root_discovers_graduate_and_reuses_feed_without_restamping(self, read_json, provider):
        provider.return_value = [{"url": "https://jobs.lever.co/demo/", "title": "Openings"}]
        read_json.return_value = [{"id": "grad", "text": "New Grad Software Engineer",
                                  "hostedUrl": "https://jobs.lever.co/demo/grad",
                                  "categories": {"location": "Pune"}, "descriptionPlain": "15 LPA"}]
        with scan_session() as stats:
            run_web_discovery()
            self.assertEqual(CompanyWatch.objects.get().source_url, "https://jobs.lever.co/demo/grad")
            cutoff = timezone.now()
            refresh(self.profile, "lever:demo")
            self.assertLessEqual(JobMatch.objects.get().last_seen, cutoff)
            self.assertEqual(stats["queries"][0]["boards"], 1)
            read_json.assert_called_once()
        fetch("lever:demo")
        self.assertEqual(read_json.call_count, 2)

    @patch("core.web_discovery.fetch")
    @patch("core.web_discovery.search")
    def test_disabled_board_and_unverified_snippet(self, provider, read):
        CompanyWatch.objects.create(company="Skip", board="lever:skip", state="disabled",
                                    source_url="https://example.org/skip", last_seen=timezone.now())
        provider.return_value = [{"url": "https://jobs.lever.co/skip/1"},
                                 {"url": "https://jobs.lever.co/new/1", "description": "INR 50000/month"}]
        read.return_value = [Posting("1", "Software Intern", "https://jobs.lever.co/new/1", "Pune", "Pay undisclosed")]
        run_web_discovery()
        read.assert_called_once_with("lever:new")
        self.assertFalse(CompanyWatch.objects.filter(state="watching").exists())

    def test_skip_salary_surveys_and_parse_hiring_titles(self):
        self.assertFalse(useful_lead("Backend Intern salaries in India", "INR 45000/month", [self.profile]))
        self.assertFalse(useful_lead("Software Internship 2020", "INR 45000/month", [self.profile]))
        self.assertTrue(useful_lead("New Grad Software Engineer at Example", "15 LPA", [self.profile]))
        self.assertEqual(lead_identity("Example is hiring Python Backend Intern ₹40k/month"),
                         {"employer": "Example", "role": "Python Backend Intern"})

    @patch("core.verify_leads.resolve")
    def test_review_budget_skips_unidentified_recent_and_duplicate_leads(self, resolve):
        resolve.return_value = {"verification": {"result": "Checked"}}
        for number, name in enumerate(["Salary report", "Developer Intern at Recent",
                                       "Backend Intern at Example", "Backend Intern at Example"]):
            CompanyWatch.objects.create(company=name, source_url=f"https://example.org/{number}",
                                        last_seen=timezone.now(), verified_at=timezone.now() if number == 1 else None)
        verify_pending(limit=2)
        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.args[0].company, "Backend Intern at Example")

    @patch("core.directory_discovery.check_directory_company")
    @patch("core.directory_discovery.read_directory")
    def test_hiring_signals_and_oldest_pending_get_slots(self, directory, check):
        directory.return_value = [
            {"name": name, "status": "Active", "regions": ["India"], "isHiring": hiring,
             "all_locations": city, "website": f"https://{name}.example/",
             "url": "https://www.ycombinator.com/companies/" + name}
            for name, hiring, city in [("old", False, "Pune"), ("next", True, "Mumbai"), ("top", True, "Hyderabad")]
        ]
        discover_directory(limit=2)
        self.assertEqual([call.args[0].company for call in check.call_args_list], ["top", "old"])
        CompanyWatch.objects.filter(company="top").update(verified_at=timezone.now() - timedelta(hours=2))
        check.reset_mock()
        discover_directory(limit=2)
        self.assertEqual([call.args[0].company for call in check.call_args_list], ["next", "old"])
