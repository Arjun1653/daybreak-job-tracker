"""Use India internship indexes as hints and verify individual employer postings."""
import hashlib
import json
import re
from collections import Counter
from datetime import timedelta
from http.client import HTTPException
from urllib.parse import urlsplit
from urllib.request import urlopen

from django.conf import settings
from django.utils import timezone

from .boards import Posting, fetch
from .company_discovery import ats_board
from .deleted_openings import identifiers
from .employer_pages import EmployerPageGone, employer_reader
from .matching import INTERN, evaluate
from .models import CompanyWatch, DeletedOpeningKey, DiscoveryRun, Profile
from .scan_session import current_scan, scan_read
from .verify_leads import job_nodes, structured_post, words
from .web_discovery import candidate_url

FEEDS = {
    "India Tech Internships": "https://raw.githubusercontent.com/Sarthzk/internship-tracker/main/data/listings.json",
    "Open Tech Internships": "https://raw.githubusercontent.com/dreamworkhq/Open-Tech-Internships-2027/main/data/international-listings.json",
}
FORMAT = "indexed_opening"
READ_ERRORS = (OSError, HTTPException, ValueError, KeyError, TypeError)


def read_index(source):
    with urlopen(FEEDS[source], timeout=15) as response:
        raw = response.read(4_000_001)
    if len(raw) > 4_000_000:
        raise ValueError("Oversized internship index")
    data = json.loads(raw)
    international = source == "Open Tech Internships"
    rows = data.get("listings") if international and isinstance(data, dict) else data
    if not isinstance(rows, list) or not rows:
        raise ValueError("Missing internship listings")
    for row in rows:
        if not isinstance(row, dict):
            continue
        if international:
            if row.get("locationCountryCode") != "IN":
                continue
            location = row.get("location")
        else:
            if row.get("status") != "open" or not isinstance(row.get("locations"), list):
                continue
            location = ", ".join(str(city) for city in row["locations"])
        if not all(isinstance(field, str) and field.strip() for field in (row.get("title"), row.get("url"), location)):
            continue
        url = candidate_url(row["url"])
        if url:
            yield Posting("", row["title"], url, location, "")


def workday_board(url):
    parsed = urlsplit(url)
    if not re.fullmatch(r"[\w-]+\.wd\d+\.myworkdayjobs\.com", parsed.hostname or ""):
        return ""
    if not re.fullmatch(r"/(?:[a-z]{2}-[A-Z]{2}/)?[\w-]+/job/.+_[\w-]+", parsed.path):
        return ""
    # A Workday detail page represents a single job, never the entire employer.
    return "workday:" + hashlib.sha256(url.encode()).hexdigest()


@scan_read
def workday_posting(url):
    if candidate_url(url) != url or not workday_board(url):
        raise ValueError("Invalid Workday posting URL")
    try:
        page = employer_reader(url)(url)
    except EmployerPageGone:
        return None, ""
    nodes = list(job_nodes(page))
    if len(nodes) != 1:
        raise ValueError("No unique Workday posting")
    node = nodes[0]
    identity = node.get("identifier")
    organization = node.get("hiringOrganization")
    if not isinstance(identity, dict) or not isinstance(organization, dict):
        raise ValueError("Missing Workday employer or posting ID")
    identifier = str(identity.get("value") or "")
    company = organization.get("name")
    if not identifier or not urlsplit(url).path.casefold().endswith("_" + identifier.casefold()):
        raise ValueError("Workday posting identity mismatch")
    if not isinstance(company, str) or not company.strip():
        raise ValueError("Missing Workday employer name")
    if not isinstance(node.get("title"), str) or not isinstance(node.get("description"), str):
        raise ValueError("Incomplete Workday posting")
    company = re.sub(r"^\d{4,}\s+", "", company)
    post = structured_post(url, node)
    if post:
        post.key = identifier
    return post, company


def workday_watch(board):
    watch = CompanyWatch.objects.filter(board=board, state="watching").first()
    if not watch:
        raise ValueError("No active Workday watch")
    if workday_board(watch.career_url) != board:
        raise ValueError("Workday watch URL changed")
    post, _ = workday_posting(watch.career_url)
    return [post] if post else []


def posting_path(url):
    # Tracking tags and Greenhouse embed parameters can differ across indexes.
    return candidate_url(url).partition("?")[0]


def indexed_paths(board):
    if board in settings.JOB_BOARDS or board.startswith("workday:"):
        return None
    watches = CompanyWatch.objects.filter(board=board, state="watching").values_list("verification", "career_url")
    paths = set()
    for evidence, url in watches:
        if evidence.get("format") != FORMAT:
            return None
        paths.add(posting_path(url))
    return paths or None


def verify_post(lead, board):
    if board.startswith("workday:"):
        post, company = workday_posting(lead.url)
    else:
        post = next((item for item in fetch(board) if posting_path(item.url) == lead.url), None)
        company = board.partition(":")[2].replace("-", " ").title()
    if not post or not post.description.strip() or words(post.title) != words(lead.title):
        return None
    if not INTERN.search(post.title + " " + post.employment):
        return None
    if re.search(r"\b(?:applications (?:are )?closed|no longer accepting applications|position has been filled)\b",
                 post.description, re.I):
        return None
    return post, company


def recent_checks():
    runs = DiscoveryRun.objects.filter(
        started_at__gte=timezone.now() - timedelta(days=2), state__in=["complete", "partial"]
    ).values_list("search_stats", flat=True)
    return {key for stats in runs for key in stats.get("internship_feeds", {}).get("attempted", [])}


def discover_internships(limit=12):
    profiles = list(Profile.objects.exclude(search_preferences={}))
    if not profiles:
        return []
    skills = {p.pk: list(p.evidence.filter(category="skill").values_list("subject", flat=True)) for p in profiles}
    deleted = {p.pk: set(DeletedOpeningKey.objects.filter(profile=p).values_list("digest", flat=True)) for p in profiles}
    known = set(settings.JOB_BOARDS)
    seen = set()
    for watch in CompanyWatch.objects.exclude(board="").only("board", "verification", "state", "career_url"):
        if watch.state == "disabled" or (watch.state == "watching" and watch.verification.get("format") != FORMAT):
            known.add(watch.board)
        if watch.state == "watching":
            seen.add(posting_path(watch.career_url))
    stats = Counter()
    recent = recent_checks()
    attempted = []
    issues = []
    candidates = []
    for source in FEEDS:
        try:
            leads = list(read_index(source))
        except READ_ERRORS:
            issues.append(f"{source} index unavailable.")
            continue
        stats["listings"] += len(leads)
        for lead in leads:
            lead.url = posting_path(lead.url)
            board = ats_board(lead.url) or workday_board(lead.url)
            if not board or board in known or lead.url in seen or not INTERN.search(lead.title):
                continue
            digest = hashlib.sha256(lead.url.encode()).hexdigest()
            if digest in recent:
                continue
            scores = []
            for profile in profiles:
                match = evaluate(lead, profile.search_preferences, skills[profile.pk])
                if match["status"] != "skip":
                    scores.append(match["score"])
            if scores:
                seen.add(lead.url)
                candidates.append((max(scores), source, lead, board, digest))
    candidates.sort(key=lambda row: row[0], reverse=True)
    stats["candidates"] = len(candidates)
    for _, source, lead, board, digest in candidates[:limit]:
        attempted.append(digest)
        stats["checked"] += 1
        try:
            verified = verify_post(lead, board)
        except READ_ERRORS:
            stats["unavailable"] += 1
            continue
        if not verified:
            continue
        post, company = verified
        keys = identifiers(board, post.key, post.url)
        if not any(deleted[p.pk].isdisjoint(keys) and evaluate(post, p.search_preferences)["status"] != "skip"
                   for p in profiles):
            continue
        now = timezone.now()
        _, created = CompanyWatch.objects.get_or_create(
            source_url=lead.url, defaults={
                "company": company[:200], "board": board, "career_url": post.url, "state": "watching",
                "last_seen": now, "verified_at": now, "stipend": post.compensation[:200],
                "verification": {"format": FORMAT, "source": FEEDS[source], "role": post.title,
                                 "result": "Opening checked on hiring platform"},
            })
        stats["added"] += int(created)
    scan = current_scan.get()
    if scan:
        scan["stats"]["internship_feeds"] = {**stats, "attempted": attempted}
    return issues
