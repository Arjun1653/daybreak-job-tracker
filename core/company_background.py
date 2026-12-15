"""Attach dated employer information to listings without making network calls in the dashboard."""
from collections import defaultdict
from datetime import timedelta
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit

from django.db.models.functions import Substr
from django.utils import timezone

from .career_pages import SITES
from .directory_discovery import read_directory
from .employer_pages import employer_reader
from .models import CompanyBackground, CompanyWatch
from .scan_session import SearchPaused
from .verify_leads import home_candidates, job_nodes, linked_board, words
from .workspace import company_names, employer


def background_key(job, company):
    if job.board.startswith("workday:"):
        return "workday:" + company.strip().casefold()
    if job.board == "careers:go-careers":
        return "index:" + company.strip().casefold()
    return job.board


def attach_backgrounds(jobs):
    jobs = list(jobs)
    records = CompanyBackground.objects.in_bulk({background_key(job, job.company) for job in jobs})
    for job in jobs:
        job.background = records.get(background_key(job, job.company))
    return jobs


def domain(url):
    if not isinstance(url, str):
        return ""
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.port in (None, 443) and parsed.hostname and not parsed.username and not parsed.password:
            return parsed.hostname.lower().removeprefix("www.")
    except ValueError:
        pass
    return ""


def company_label(name):
    return " ".join(name.casefold().split())


def posting_home(board, posting_url, company):
    """Accept the homepage named by the hiring organization on its own hosted job."""
    if linked_board(posting_url) != board:
        return ""
    try:
        page = employer_reader(posting_url)(posting_url)
        for post in job_nodes(page):
            org = post.get("hiringOrganization")
            if not isinstance(org, dict) or company_label(str(org.get("name", ""))) != company_label(company):
                continue
            website = org.get("sameAs") or org.get("url")
            host = domain(website)
            shared_hosts = {"linkedin.com", "facebook.com", "x.com", "twitter.com", "instagram.com", domain(posting_url)}
            if host and host not in shared_hosts:
                return website
    except (ValueError, OSError, HTTPException):
        pass
    return ""


def directory_indexes(rows):
    by_name, by_domain = defaultdict(list), defaultdict(list)
    for row in rows:
        if not (isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"].strip() and
                str(row.get("url", "")).startswith("https://www.ycombinator.com/companies/")):
            continue
        by_name[company_label(row["name"])].append(row)
        host = domain(row.get("website") or "")
        if host:
            by_domain[host].append(row)
    return by_name, by_domain


def website_facts(page, home, method):
    description = page.select_one('meta[name="description" i][content], meta[property="og:description"][content]')
    summary = " ".join(description["content"].split())[:350] if description else ""
    return {"method": method, "source": page.employer_url or home, "source_label": "Company website", "summary": summary}


def search_company_website(company):
    for home in home_candidates(company, ""):
        try:
            page = employer_reader(home)(home)
        except (ValueError, OSError, HTTPException):
            continue
        site = page.select_one('meta[property="og:site_name"][content]')
        title = page.title.get_text(" ", strip=True) if page.title else ""
        brand = words(company)
        if brand and (brand == words(site["content"] if site else "") or f" {brand} " in f" {words(title)} "):
            return website_facts(page, home, "Website name match")
    return None


def check_company(company, home, by_name, by_domain):
    host = domain(home)
    matches = by_domain.get(host, []) if host else by_name.get(company_label(company), [])
    if len(matches) == 1:
        row = matches[0]
        return {
            "method": "Directory website match" if host else "Directory name match",
            "source": row["url"], "source_label": "Y Combinator company profile",
            "summary": str(row.get("one_liner") or "")[:350], "industry": row.get("industry") or "",
            "location": row.get("all_locations") or "", "team_size": row.get("team_size"),
            "status": row.get("status") or "", "batch": row.get("batch") or "",
        }
    if not host:
        return {"method": "Background unconfirmed"}
    try:
        page = employer_reader(home)(home)
    except (ValueError, OSError, HTTPException):
        return {"method": "Employer website unavailable", "source": home, "source_label": "Employer website"}
    return website_facts(page, home, "Employer website checked")


def refresh_backgrounds(jobs, *, force=False):
    names = company_names()
    targets = {}
    for job in jobs.only("board", "url").annotate(index_description=Substr("description", 1, 180)).iterator():
        company = employer(job, names)
        targets.setdefault(background_key(job, company), (job.board, company, job.url))
    now = timezone.now()
    existing = CompanyBackground.objects.in_bulk(targets)
    for key, record in existing.items():
        days = 7 if record.facts.get("summary") else 1
        if not force and now - record.checked_at < timedelta(days=days):
            targets.pop(key)
    if not targets:
        return []

    problems = []
    try:
        rows = read_directory()
    except (ValueError, OSError, HTTPException):
        rows = []
        problems.append("Company background directory unavailable.")
    by_name, by_domain = directory_indexes(rows)
    homes = defaultdict(set)
    for watch in CompanyWatch.objects.filter(state="watching").exclude(board="").only("board", "verification"):
        home = watch.verification.get("homepage") or ""
        if domain(home):
            homes[watch.board].add(home)
    search_available = True
    for key, (board, company, posting_url) in targets.items():
        configured = SITES.get(board.removeprefix("careers:")) if board.startswith("careers:") else None
        home = ""
        if configured and board != "careers:go-careers":
            home = urljoin(configured, "/")
        elif len(homes[board]) == 1 and board != "careers:go-careers":
            home = next(iter(homes[board]))
        elif board != "careers:go-careers" and len(by_name.get(company_label(company), [])) != 1:
            home = posting_home(board, posting_url, company)
        facts = check_company(company, home, by_name, by_domain)
        if facts["method"] == "Background unconfirmed" and search_available:
            try:
                facts = search_company_website(company) or facts
            except SearchPaused as exc:
                problems.append(str(exc))
                search_available = False
            except HTTPError as exc:
                search_available = exc.code not in {401, 402, 403, 429, 432, 433}
                problems.append(f"Company background search returned HTTP {exc.code}.")
            except (ValueError, OSError, HTTPException):
                problems.append("Company background search unavailable.")
        if not rows and facts["method"] == "Background unconfirmed":
            facts["method"] = "Directory unavailable"
        if facts["method"] in {"Directory unavailable", "Employer website unavailable"}:
            if key in existing and existing[key].facts.get("summary"):
                continue  # Keep the original source and date until a refresh succeeds.
        CompanyBackground.objects.update_or_create(key=key, defaults={"facts": facts, "checked_at": now})
    return sorted(set(problems))
