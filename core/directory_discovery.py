"""Discover employer sites from the public, independently maintained YC directory."""
import json
import logging
import re
from copy import copy
from datetime import timedelta
from urllib.parse import urljoin, urlsplit, urldefrag
from urllib.request import Request, urlopen

from django.db.models import F, Q
from django.utils import timezone

from .boards import fetch
from .custom_careers import HIRING, career_snapshot, detail_links, hosted_index, indexed_posts
from .employer_pages import EmployerRedirect, employer_reader, employer_url
from .models import CompanyWatch, Profile
from .scan_session import scan_read
from .verify_leads import job_nodes, linked_board, words

logger = logging.getLogger(__name__)
DIRECTORY = "https://yc-oss.github.io/api/companies/all.json"
# Verified same-domain entry point for a directory homepage with no server-rendered text.
CAREER_HINTS = {"khatabook.com": "/en/hiring/"}


@scan_read
def read_directory():
    request = Request(DIRECTORY, headers={"User-Agent": "Daybreak/0.1", "Accept": "application/json"})
    with urlopen(request, timeout=25) as response:
        data = json.load(response)
    if not isinstance(data, list) or not data:
        raise ValueError("Company directory returned no companies")
    return data


def discover_directory(limit=8):
    data = read_directory()
    created = 0
    priorities = {}
    cities = {}
    for prefs in Profile.objects.exclude(search_preferences={}).values_list("search_preferences", flat=True):
        ranked = prefs["onsite_or_hybrid_cities_ranked"]
        for position, city in enumerate(ranked):
            cities[city.casefold()] = max(cities.get(city.casefold(), 0), len(ranked) - position)
    for company in data:
        region = " ".join(company.get("regions") or []) + " " + (company.get("all_locations") or "")
        if company.get("status") != "Active" or not re.search(r"\b(india|bengaluru|bangalore|hyderabad|pune|mumbai)\b", region, re.I):
            continue
        home = company.get("website") or ""
        parsed = urlsplit(home)
        source = company.get("url") or ""
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or not source.startswith("https://www.ycombinator.com/companies/") or len(source) > 2048):
            continue
        _, new = CompanyWatch.objects.get_or_create(
            source_url=source,
            defaults={"company": company["name"][:200], "stipend": "",
                      "verification": {"homepage": home, "source": DIRECTORY, "result": "Career page not checked"},
                      "last_seen": timezone.now()},
        )
        created += int(new)
        locations = region.casefold().replace("bangalore", "bengaluru")
        city_score = max((weight for city, weight in cities.items() if city in locations), default=0)
        priorities[source] = (bool(company.get("isHiring") or company.get("is_hiring")), city_score)
    pending = CompanyWatch.objects.filter(
        Q(verified_at__isnull=True) | Q(verified_at__lt=timezone.now() - timedelta(days=7)),
        state="review", source_url__in=priorities,
    ).order_by(F("verified_at").asc(nulls_first=True), "pk")
    # Keep one place for the oldest unchecked employer outside the top picks.
    queue = list(pending)
    ranked = sorted(queue, key=lambda item: priorities[item.source_url], reverse=True)
    selected = ranked[:max(0, limit - 1)] if limit > 1 else ranked[:max(0, limit)]
    if limit > 1 and len(queue) > len(selected):
        selected.append(next(item for item in queue if item not in selected))
    for item in selected:
        check_directory_company(item)
    return created


def hiring_links(page, base):
    links = {}
    for a in page.select("a[href],iframe[src]"):
        url = urljoin(base, a.get("href") or a.get("src"))
        label = a.get_text(" ", strip=True)
        path = urlsplit(url).path
        if urlsplit(url).hostname in ("vahan.ai", "www.vahan.ai") and (path.rstrip("/") == "/jobs" or path.startswith("/jobs/")):
            continue  # Delivery roles advertised for other employers.
        if urlsplit(url).hostname in ("acciojob.com", "www.acciojob.com") and path.rstrip("/") == "/jobs":
            continue  # AccioJob's public placement marketplace.
        if (urlsplit(url).scheme != "https" or len(url) > 2048 or
                re.search(r"/(?:hiring-drives|job-board|jobs-board)(?:/|$)", path, re.I) or
                re.search(r"jobs for freshers|job drives", label, re.I)):
            continue
        if (HIRING.search(label) or linked_board(url) or hosted_index(url) or
                re.search(r"/(?:careers?|hiring|jobs)/?$", path, re.I)):
            # Prefer an employer's Careers link over generic Jobs navigation.
            links[url] = min(links.get(url, 2), 0 if re.search(r"\bcareers?\b", label, re.I) else 1)
    return sorted(links, key=links.get)


def inspect_company(item):
    home = item.verification["homepage"]
    read = employer_reader(home)
    page = read(home)
    base = page.employer_url or home
    hint = CAREER_HINTS.get(urlsplit(base).hostname.removeprefix("www."))
    brand = words(item.company)
    def branded(doc):
        return f" {brand} " in f" {words(doc.get_text(' ', strip=True))} "
    if branded(page):
        links = hiring_links(page, base)
    elif hint:
        links = []
    else:
        raise ValueError("Employer name not confirmed in readable homepage")
    if hint:
        candidate = urljoin(base, hint)
        if branded(read(candidate)):
            links.append(candidate)

    queue = [(link, 0) for link in links if link.rstrip("/") != base.rstrip("/")]
    seen = {base.rstrip("/")}
    fallback = None
    problem = "No employer careers link found"
    candidate_url = ""
    while queue and len(seen) <= 14:
        url, depth = queue.pop(0)
        if url.rstrip("/") in seen:
            continue
        seen.add(url.rstrip("/"))
        try:
            board = linked_board(url)
            if board:
                posts = fetch(board)
                return url, board, {"result": "Employer-linked board verified", "open_at_check": len(posts)}
            if employer_url(home, url):
                reader = read
            elif hosted_index(url):
                reader = employer_reader(url)
            else:
                continue
            candidate_url = url
            doc = reader(url)
            final = doc.employer_url or urldefrag(url).url
            fragment = urlsplit(url).fragment
            if final.rstrip("/") == base.rstrip("/") and not fragment:
                continue
            index = final + ("#" + fragment if fragment else "")
            if depth < 2:
                children = [u for u in hiring_links(doc, final)
                            if linked_board(u) or hosted_index(u) or
                            (employer_url(home, u) and urlsplit(u).path.rstrip("/").endswith("/jobs"))]
                queue[0:0] = [(child, depth + 1) for child in children]
            # An explicit index lists the full set. A careers landing page may show only featured roles.
            nested_index = any(employer_url(home, u) and urlsplit(u).path.rstrip("/").endswith("/jobs")
                               and urldefrag(u).url.rstrip("/") != final.rstrip("/")
                               for u in hiring_links(doc, final))
            if not fallback or hosted_index(index):
                try:
                    digest = career_snapshot(copy(doc), index)
                    fallback = index, f"page:{item.pk}", {"page_digest": digest, "result": "Watching careers page for content changes"}
                except ValueError:
                    pass
            if not nested_index and (detail_links(doc, final) or next(job_nodes(doc), None)):
                posts = indexed_posts(reader, doc, final)
                return final, f"directory:{item.pk}", {"format": "detail_index", "result": "Structured employer jobs verified",
                                                        "open_at_check": len(posts)}
            problem = "No readable hiring section or structured job index"
        except EmployerRedirect as exc:
            target = exc.destination
            if linked_board(target) or hosted_index(target):
                queue.insert(0, (target, depth + 1))
            problem = str(exc)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            problem = str(exc)
    return fallback or (candidate_url, "", {"result": problem})


def check_directory_company(item):
    upgrading = item.state == "watching" and item.board.startswith("page:")
    if item.state != "review" and not upgrading:
        return
    try:
        url, board, evidence = inspect_company(item)
    except Exception as exc:
        logger.warning("Directory company %s: %s", item.pk, exc)
        url, board, evidence = "", "", {"result": str(exc) or type(exc).__name__}
    if upgrading and (not board or board.startswith("page:")):
        return
    verification = {**item.verification, **evidence}
    if upgrading:
        verification.pop("page_digest", None)
    verification.pop("career_page", None)
    if url:
        verification["career_page"] = url
    now = timezone.now()
    CompanyWatch.objects.filter(pk=item.pk, state=item.state, verified_at=item.verified_at).update(
        verified_at=now, last_seen=now, verification=verification, state="watching" if board else "review",
        board=board, career_url=url)
