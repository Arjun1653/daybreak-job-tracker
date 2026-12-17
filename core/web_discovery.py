"""Search public job pages and add supported boards to the watchlist."""
import json
import logging
import re
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from django.conf import settings
from django.utils import timezone

from .boards import fetch
from .company_discovery import ats_board
from .deleted_openings import identifiers
from .matching import FRESHER, INTERN, TECH, evaluate, pay_bounds
from .models import CompanyWatch, DeletedOpeningKey, Profile
from .scan_session import SearchPaused, current_scan, provider_request
from .search_plan import discovery_queries
from .workspace import opening_key

logger = logging.getLogger(__name__)


@provider_request
def search(query, key):
    if not key:
        payload = {"query": query, "search_depth": "basic", "max_results": 10}
        request = Request("https://api.tavily.com/search", data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json", "X-Tavily-Access-Mode": "keyless"})
        with urlopen(request, timeout=25) as response:
            return [{"url": item["url"], "title": item.get("title", ""),
                     "description": item.get("content") or ""} for item in json.load(response)["results"]]
    params = urlencode({"q": query, "country": "IN", "count": 20})
    request = Request("https://api.search.brave.com/res/v1/web/search?" + params,
                      headers={"Accept": "application/json", "X-Subscription-Token": key})
    with urlopen(request, timeout=20) as response:
        return json.load(response).get("web", {}).get("results", [])


def candidate_url(raw):
    try:
        parsed = urlsplit(raw)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.port not in (None, 443)
                or parsed.username is not None or parsed.password is not None or len(raw) > 2048):
            return ""
    except (ValueError, TypeError):
        return ""
    host, path, query = opening_key(raw)
    return urlunsplit(("https", host, path or "/", query, ""))


def result_priority(item):
    """Spend feed lookups on technical, entry-level results before generic boards."""
    title = item.get("title") or ""
    text = title + " " + (item.get("description") or "")
    return (bool(INTERN.search(title)), bool(TECH.search(title)), bool(FRESHER.search(text)),
            bool(pay_bounds(text, True) or pay_bounds(text, False)))


def lead_identity(title):
    headline = re.split(r"\s*(?:[|•₹]|https?://|\bINR\b)", title, maxsplit=1, flags=re.I)[0].strip()
    match = re.fullmatch(r"(.{2,100}?)\s+at\s+(.{2,65})", headline, re.I)
    if match:
        role, company = match.groups()
    else:
        match = re.fullmatch(r"(.{2,65}?)\s+(?:is\s+)?hiring(?:\s+for)?\s*[:\-–]?\s+(.{2,100})", headline, re.I)
        if not match:
            return {}
        company, role = match.groups()
    role = re.split(r"\s+(?:in|for|[-–—])\s+", role, maxsplit=1, flags=re.I)[0]
    company = re.split(r"\s+(?:in|for|[-–—])\s+", company, maxsplit=1, flags=re.I)[0]
    if not TECH.search(role) or not re.fullmatch(r"[\w &.'+-]{2,65}", company):
        return {}
    return {"employer": company.strip(), "role": role.strip()}


def useful_lead(title, snippet, profiles):
    text = title + " " + snippet
    if re.search(r"\b(?:salaries|salary (?:guide|survey|report)|average (?:pay|salary)|interview questions)\b", title, re.I):
        return False
    if re.search(r"\b(?:applications? closed|application fee|unpaid|whatsapp|telegram)\b", text, re.I):
        return False
    if re.search(r"\b(?:internship|hiring|opening|batch)\s+(20\d{2})\b", title, re.I):
        if max(map(int, re.findall(r"\b20\d{2}\b", title))) < timezone.localdate().year:
            return False
    internship = bool(INTERN.search(title))
    if not internship and not (FRESHER.search(text) and lead_identity(title)):
        return False
    quote = pay_bounds(snippet, internship) or pay_bounds(title, internship)
    if not quote:
        return False
    if internship:
        return any(quote[0] >= p.search_preferences["internship"]["minimum_monthly_inr"] for p in profiles)
    return any(quote[0] > p.search_preferences["full_time"]["annual_inr_must_exceed"] for p in profiles)


def run_web_discovery():
    profiles = list(Profile.objects.exclude(search_preferences={}))
    if not profiles:
        return []
    deleted = {p.pk: set(DeletedOpeningKey.objects.filter(profile=p).values_list("digest", flat=True))
               for p in profiles}
    watches = CompanyWatch.objects.exclude(board="").values_list("board", "state")
    known = set(settings.JOB_BOARDS) | {board for board, state in watches if state in {"watching", "disabled"}}
    seen = set()
    checked = set()
    failures = set()
    scan = current_scan.get()
    observed = scan["stats"]["queries"] if scan else []
    for family, query, planner in discovery_queries(profiles, observed):
        try:
            results = search(query, settings.BRAVE_SEARCH_API_KEY)
        except SearchPaused as exc:
            failures.add(str(exc))
            break
        except HTTPError as exc:
            failures.add(f"Web search returned HTTP {exc.code}.")
            if exc.code in (401, 402, 403, 429, 432, 433):
                break
            continue
        except Exception:
            failures.add("Some web searches did not complete.")
            logger.exception("Web search failed")
            continue
        stats = {"family": family, "query": query, "planner": planner, "results": len(results),
                 "boards": 0, "leads": 0, "duplicate_urls": 0, "known_results": 0, "boards_checked": 0}
        observed.append(stats)
        for result in sorted(results, key=result_priority, reverse=True):
            url = candidate_url(result.get("url") or "")
            if not url:
                continue
            if url in seen:
                stats["duplicate_urls"] += 1
                continue
            seen.add(url)
            board = ats_board(url)
            title = (result.get("title") or "")[:200]
            snippet = result.get("description") or ""
            if board:
                if board in known:
                    stats["known_results"] += 1
                    continue  # The regular refresh already covers this employer.
                if board in checked or len(checked) >= 12:
                    continue
                checked.add(board)
                stats["boards_checked"] += 1
                try:
                    posts = fetch(board)
                except Exception:
                    logger.exception("Could not verify board %s", board)
                    failures.add(f"Could not check {board}.")
                    continue
                # Search can return an expired posting or the board root. Check the
                # current feed for another qualifying opening at the same employer.
                eligible = []
                for post in posts:
                    keys = identifiers(board, post.key, post.url)
                    for profile in profiles:
                        if not deleted[profile.pk].isdisjoint(keys):
                            continue
                        match = evaluate(post, profile.search_preferences)
                        if match["status"] == "match":
                            eligible.append((match["internship"], match["score"], post))
                if not eligible:
                    continue
                post = max(eligible, key=lambda row: row[:2])[2]
                url = candidate_url(post.url)
                if not url:
                    continue
                title = board.partition(":")[2].replace("-", " ")
                snippet = post.compensation or post.description
            elif not useful_lead(title, snippet, profiles):
                continue
            elif all(not deleted[p.pk].isdisjoint(identifiers("", "", url)) for p in profiles):
                continue
            defaults = {"company": title or urlsplit(url).hostname, "stipend": snippet[:200],
                        "last_seen": timezone.now(), "career_url": url, "board": board or "",
                        "state": "watching" if board else "review"}
            if not board:
                defaults["verification"] = lead_identity(title)
            company, created = CompanyWatch.objects.get_or_create(source_url=url, defaults=defaults)
            if company.state == "disabled":
                continue
            promoted = board and company.state == "review"
            if promoted:
                CompanyWatch.objects.filter(pk=company.pk, state="review").update(**defaults)
            elif not created:
                CompanyWatch.objects.filter(pk=company.pk).update(last_seen=timezone.now())
            if board:
                known.add(board)
            if promoted or (created and (board or defaults.get("verification"))):
                stats["boards" if board else "leads"] += 1
    return sorted(failures)
