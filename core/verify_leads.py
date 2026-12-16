"""Resolve review leads to a brand homepage and follow its own hiring links."""
import json
import logging
import re
from datetime import timedelta
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit

from django.conf import settings
from django.db.models import F, Q
from django.utils import timezone

from .boards import Posting, fetch, plain
from .company_discovery import ats_board
from .deadlines import closing_time, described_deadline
from .employer_pages import employer_reader
from .matching import INTERN, evaluate, pay_bounds, posting_pay
from .models import CompanyWatch, JobMatch, Profile
from .screenloop import internships
from .scan_session import SearchPaused
from .web_discovery import lead_identity, search

logger = logging.getLogger(__name__)
KNOWN = {"lexsi labs": "https://lexsi.ai/"}


def words(s):
    return " ".join(re.findall(r"[a-z0-9]+", s.casefold()))


def identity(lead):
    if lead.verification.get("employer") and lead.verification.get("role"):
        return lead.verification["employer"], lead.verification["role"]
    parsed = lead_identity(lead.company)
    if parsed:
        return parsed["employer"], parsed["role"]
    # Human-readable web result titles or a company name from the internship index.
    match = re.match(r"(.+?)\s+at\s+(.+?)(?:\s*[|•–—]\s*|$)", lead.company, re.I)
    if match and INTERN.search(match[1]):
        return match[2].strip(), match[1].strip()
    job = JobMatch.objects.filter(url=lead.source_url, internship=True, active=True).first()
    return (lead.company, job.title) if job else ("", "")


def home_candidates(company, previous):
    if company.casefold() in KNOWN:
        yield KNOWN[company.casefold()]
        return
    brand = re.sub(r"\s+(labs|technologies|technology|inc|limited|ai)$", "", company, flags=re.I)
    labels = {words(s).replace(" ", "") for s in (company, brand)}
    def allowed(url):
        host = urlsplit(url).netloc.lower().removeprefix("www.")
        return any(host == label + "." + suffix for label in labels if len(label) >= 3
                   for suffix in ("com", "ai", "io", "in", "co", "co.in", "tech", "dev", "org"))
    if previous and allowed(previous):
        yield previous
        return
    seen = set()
    for result in search(f'"{company}" official website careers internships', settings.BRAVE_SEARCH_API_KEY):
        url = result.get("url", "")
        if allowed(url):
            home = "https://" + urlsplit(url).netloc + "/"
            if home not in seen:
                seen.add(home)
                yield home


def linked_board(url):
    p = urlsplit(url)
    if p.scheme != "https" or p.port not in (443, None) or p.username is not None or p.password is not None:
        return None
    if p.netloc == "app.screenloop.com":
        m = re.fullmatch(r"/careers/([\w-]+)(?:/.*)?", p.path)
        return "screenloop:" + m[1] if m else None
    return ats_board(url)


def direct_posts(read, index, title=None):
    soup = read(index)
    pages = [(index, soup)]
    for a in soup.select("a[href]"):
        if title and words(title) not in words(a.get_text(" ", strip=True)):
            continue
        if not title and not re.search(r"\b(job|intern|engineer|developer|career|position)\b", a.get_text(" ", strip=True), re.I):
            continue
        url = urljoin(index, a["href"])
        if urlsplit(url).netloc == urlsplit(index).netloc and url not in {p[0] for p in pages} and len(pages) < 5:
            pages.append((url, read(url)))
    return [post for url, page in pages for job in job_nodes(page)
            if (not title or words(job["title"]) == words(title))
            and (post := structured_post(url, job))]


def job_nodes(page):
    for script in page.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.get_text())
        except ValueError:
            continue
        nodes = data if isinstance(data, list) else [data] + data.get("@graph", []) if isinstance(data, dict) else []
        for job in nodes:
            if isinstance(job, dict) and job.get("@type") == "JobPosting" and job.get("title"):
                yield job


def structured_post(url, job):
    closes_at = closing_time(job.get("validThrough"))
    if closes_at and closes_at <= timezone.now():
        return None
    loc = job.get("jobLocation") or {}
    loc = loc[0] if isinstance(loc, list) and loc else loc
    address = loc.get("address", {}) if isinstance(loc, dict) else {}
    city = address.get("addressLocality", "") if isinstance(address, dict) else ""
    salary = job.get("baseSalary") or {}
    amount = salary.get("value", {}) if isinstance(salary, dict) else {}
    pay = ""
    period = str(amount.get("unitText", "")).lower() if isinstance(amount, dict) else ""
    if isinstance(salary, dict) and salary.get("currency") == "INR" and period in {"month", "year"}:
        low = amount.get("minValue", amount.get("value"))
        high = amount.get("maxValue", low)
        if isinstance(low, (int, float)) and isinstance(high, (int, float)):
            pay = f"INR {low}-{high} per {period}"
    employment = job.get("employmentType") or ""
    if isinstance(employment, list):
        employment = ", ".join(employment)
    requirement = job.get("experienceRequirements")
    months = requirement.get("monthsOfExperience") if isinstance(requirement, dict) else None
    if isinstance(requirement, str):
        description = plain(job.get("description")) + "\nExperience required: " + plain(requirement)
    else:
        description = plain(job.get("description"))
    return Posting(url, job["title"], url, city, description, employment, pay,
                   closes_at=closes_at, experience_months=int(months) if re.fullmatch(r"\d{1,4}", str(months)) else None)


def direct_watch(pk):
    lead = CompanyWatch.objects.get(pk=pk)
    return direct_posts(employer_reader(lead.verification["homepage"]), lead.career_url, lead.verification["role"])


def directory_watch(pk):
    lead = CompanyWatch.objects.get(pk=pk)
    if lead.verification.get("format") == "detail_index":
        from .custom_careers import indexed_posts
        read = employer_reader(lead.career_url)
        page = read(lead.career_url)
        return indexed_posts(read, page, page.employer_url or lead.career_url)
    posts = direct_posts(employer_reader(lead.verification["homepage"]), lead.career_url)
    if not posts:
        raise ValueError("No recognizable structured jobs; preserving last scan")
    return posts


def resolve(lead, profiles):
    company, title = identity(lead)
    evidence = {"employer": company, "role": title, "result": "Employer or role could not be identified"}
    changes = {}
    if company and title:
        evidence["result"] = "No corroborated employer career link"
        for home in home_candidates(company, lead.verification.get("homepage")):
            read = employer_reader(home)
            page = read(home)
            if words(company) not in words(page.get_text(" ", strip=True)):
                continue
            links = {}
            for a in page.select("a[href]"):
                if re.search(r"\b(careers?|jobs|open positions|join us)\b", a.get_text(" ", strip=True), re.I):
                    url = urljoin(home, a["href"])
                    if linked_board(url) or urlsplit(url).netloc == urlsplit(home).netloc:
                        links[url] = linked_board(url)
            for index, board in list(links.items())[:3]:
                if not board:
                    # Some companies link to an ATS only from their internal careers page.
                    career = read(index)
                    for a in career.select("a[href]"):
                        target = urljoin(index, a["href"])
                        if linked_board(target):
                            board = linked_board(target)
                            break
                evidence.update(homepage=home, career_page=index, result="Exact role not found on public career board")
                changes["career_url"] = index
                if board and board.startswith("screenloop:"):
                    posts = internships(board.split(":", 1)[1], title)
                else:
                    posts = fetch(board) if board else direct_posts(read, index, title)
                for job in posts:
                    if words(job.title) != words(title):
                        continue
                    internship = bool(INTERN.search(job.title + " " + job.employment))
                    evidence.update(posting=job.url, location=job.location, result="Employer did not disclose comparable INR pay")
                    deadline = job.closes_at or described_deadline(job.description)
                    if (deadline and deadline <= timezone.now()) or re.search(
                        r"\b(?:applications (?:are )?closed|no longer accepting applications|position has been filled)\b",
                        job.description, re.I,
                    ):
                        evidence["result"] = "Official role closed"
                        continue
                    quotes = posting_pay(job, internship)
                    if len(quotes) > 1:
                        evidence["result"] = "Conflicting pay amounts on official posting"
                        return {**changes, "verification": evidence}
                    if quotes:
                        (low, high), label = next(iter(quotes.items()))
                        period = "monthly" if internship else "annual"
                        evidence.update(quote=label, result="Pay or eligibility needs review")
                        evidence[period + "_low"], evidence[period + "_high"] = low, high
                        if any(evaluate(job, p.search_preferences)["status"] == "match" for p in profiles):
                            changes.update(board=board or f"official:{lead.pk}", state="watching", stipend=label[:200])
                            evidence["result"] = "Verified on employer posting"
                    return {**changes, "verification": evidence}
            if links:
                break
    return {**changes, "verification": evidence}


def verify_pending(limit=8, term=None):
    profiles = list(Profile.objects.exclude(search_preferences={}))
    leads = CompanyWatch.objects.filter(state="review").exclude(
        source_url__startswith="https://www.ycombinator.com/companies/")
    if term:
        leads = leads.filter(company__icontains=term)
    else:
        leads = leads.filter(Q(verified_at__isnull=True) | Q(verified_at__lt=timezone.now() - timedelta(days=2)))
    candidates = []
    for lead in leads.order_by(F("verified_at").asc(nulls_first=True), "pk"):
        company, title = identity(lead)
        if not company or not title:
            continue
        quote = pay_bounds(lead.stipend, True)
        candidates.append((lead, words(company), words(title), quote[0] if quote else 0))
    candidates.sort(key=lambda row: (row[0].verified_at is None, bool(row[0].verification.get("homepage")), row[3]),
                    reverse=True)
    seen = set()
    for lead, company, title, _ in candidates:
        if len(seen) >= limit:
            break
        if (company, title) in seen:
            continue
        seen.add((company, title))
        try:
            changes = resolve(lead, profiles)
        except SearchPaused as exc:
            return [str(exc)]
        except HTTPError as exc:
            if exc.code in (401, 402, 403, 429, 432, 433) and exc.url and urlsplit(exc.url).hostname in {
                    "api.tavily.com", "api.search.brave.com"}:
                return [f"Web search returned HTTP {exc.code}."]
            changes = {"verification": {**lead.verification, "result": f"Employer returned HTTP {exc.code}"}}
        except Exception as exc:
            logger.warning("Lead %d verification deferred: %s", lead.pk, exc)
            changes = {"verification": {**lead.verification, "result": "Source unavailable; retry pending"}}
        CompanyWatch.objects.filter(pk=lead.pk, state="review").update(verified_at=timezone.now(), **changes)
