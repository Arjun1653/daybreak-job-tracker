"""Search public job pages and add supported boards to the watchlist."""
import json
import logging
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from django.conf import settings
from django.utils import timezone

from .boards import fetch
from .company_discovery import ats_board
from .matching import evaluate, pay_bounds
from .models import CompanyWatch, Profile

logger = logging.getLogger(__name__)
QUERIES = (
    '"software engineer intern" stipend "per month" Bengaluru Hyderabad India',
    '"AI intern" stipend "per month" Pune Mumbai remote India',
    '"software engineering internship" "30,000" OR "40,000" OR "50,000" India',
    '"backend intern" stipend per month India careers',
)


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


def run_web_discovery():
    key = settings.BRAVE_SEARCH_API_KEY
    profiles = list(Profile.objects.exclude(search_preferences={}))
    if not profiles:
        return
    seen, verified = set(), {}
    failures = set()
    for query in QUERIES:
        try:
            results = search(query, key)
        except HTTPError as exc:
            failures.add(f"Web search returned HTTP {exc.code}.")
            logger.warning("Web search returned HTTP %s", exc.code)
            if exc.code in (401, 402, 403, 429, 432, 433):
                break
            continue
        except Exception:
            failures.add("Some web searches did not complete.")
            logger.exception("Web search failed")
            continue
        for result in results:
            url = result.get("url", "")
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                continue
            url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
            if len(url) > 2048 or url in seen:
                continue
            seen.add(url)
            snippet = result.get("description", "")
            pay = pay_bounds(snippet, True)
            board = ats_board(url)
            # Search snippets are leads only; fetch supported public feeds for verification.
            if not board and (not pay or not any(
                pay[0] >= p.search_preferences["internship"]["minimum_monthly_inr"] for p in profiles
            )):
                continue
            if board and board not in verified:
                try:
                    verified[board] = fetch(board)
                except Exception:
                    logger.exception("Could not verify board %s", board)
                    verified[board] = None
            posts = verified.get(board) or []
            matched = next((post for post in posts if post.url.rstrip("/") == url.rstrip("/")
                            and any(evaluate(post, p.search_preferences)["internship"]
                                    and evaluate(post, p.search_preferences)["status"] == "match"
                                    for p in profiles)), None)
            if board and not matched:
                continue
            title = str(result.get("title", ""))[:200] or parsed.hostname
            defaults = {"company": title, "stipend": snippet[:200], "last_seen": timezone.now(),
                        "career_url": url, "board": board or "", "state": "watching" if matched else "review"}
            company, created = CompanyWatch.objects.get_or_create(source_url=url, defaults=defaults)
            if not created and company.state != "disabled":
                company.last_seen = timezone.now()
                company.save(update_fields=["last_seen"])
    return sorted(failures)
