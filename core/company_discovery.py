"""Find employers in a public internship index and verify supported ATS feeds."""
import logging
import re
from datetime import timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup
from django.utils import timezone

from .boards import fetch
from .career_pages import CRAWLER_NAME, SITES, fetch_careers, read_page
from .matching import evaluate, pay_bounds
from .models import CompanyWatch, Profile
from .workspace import opening_key

logger = logging.getLogger(__name__)
HOSTS = {
    "jobs.lever.co": "lever",
    "jobs.ashbyhq.com": "ashby",
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
}


def ats_board(url):
    parsed = urlsplit(url)
    parts = parsed.path.strip("/").split("/")
    provider = HOSTS.get(parsed.hostname)
    if parsed.scheme != "https" or not provider or not parts or not re.fullmatch(r"[A-Za-z0-9_-]+", parts[0]):
        return None
    return provider + ":" + parts[0]


def discover_companies():
    profiles = list(Profile.objects.exclude(search_preferences={}))
    if not profiles:
        return
    leads = fetch_careers("go-careers")
    existing = {watch.source_url: watch for watch in CompanyWatch.objects.filter(
        source_url__in=[lead.url for lead in leads])}
    cutoff = timezone.now() - timedelta(days=2)
    candidates = []
    for lead in leads:
        watch = existing.get(lead.url)
        if watch and (watch.state != "review" or (watch.last_seen > cutoff and watch.stipend == lead.compensation)):
            continue
        pay = pay_bounds(lead.compensation, True)
        if not pay or not any(pay[0] >= p.search_preferences["internship"]["minimum_monthly_inr"] for p in profiles):
            continue
        matches = [evaluate(lead, p.search_preferences) for p in profiles]
        scores = [match["score"] for match in matches if match["status"] != "skip"]
        if not scores:
            continue
        candidates.append((watch is None, max(scores), pay[0], lead))
    candidates.sort(key=lambda row: row[:3], reverse=True)
    if not candidates:
        return
    robots = RobotFileParser()
    robots.parse(read_page("https://go-careers.github.io/robots.txt").splitlines())
    for _, _, _, lead in candidates[:20]:
        company = lead.description.removeprefix("Index lists employer: ")
        try:
            if not robots.can_fetch(CRAWLER_NAME, lead.url):
                continue
            detail = BeautifulSoup(read_page(lead.url), "html.parser")
            link = detail.select_one("a#apply-link[href]")
            career_url = link["href"] if link and link["href"].startswith("https://") else ""
            board = ats_board(career_url)
            if board:
                posts = fetch(board)
                if not any(post.title.casefold() == lead.title.casefold()
                           and opening_key(post.url) == opening_key(career_url)
                           and any(evaluate(post, p.search_preferences)["status"] == "match" for p in profiles)
                           for post in posts):
                    board = None
        except (HTTPError, URLError, TimeoutError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Could not verify %s: %s", lead.url, exc)
            continue
        current, created = CompanyWatch.objects.get_or_create(
            source_url=lead.url,
            defaults={"company": company, "stipend": lead.compensation, "last_seen": timezone.now(),
                      "verification": {"employer": company, "role": lead.title},
                      "career_url": career_url, "board": board or "", "state": "watching" if board else "review"},
        )
        if not created and current.state != "disabled":
            current.company = company
            current.stipend = lead.compensation
            current.last_seen = timezone.now()
            if board and current.state == "review":
                current.career_url, current.board, current.state = career_url, board, "watching"
            current.save()
        logger.info("Company discovery: %s %s", company, current.state)
