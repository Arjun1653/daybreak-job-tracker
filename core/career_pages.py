"""Public, read-only career indexes. Only configured origins and listing paths are fetched."""
import json
import re
from time import sleep
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup
from django.utils import timezone

from .boards import Posting, plain
from .deadlines import closing_time
from .scan_session import scan_read


SITES = {
    "lanmea": "https://www.lanmea.com/careers",
    "mytribe": "https://mytribe.in/careers",
    "go-careers": "https://go-careers.github.io/browse/engineering-internships-india/",
}
CRAWLER_NAME = "Daybreak"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@scan_read
def read_page(url):
    req = Request(url, headers={"User-Agent": CRAWLER_NAME + "/0.1 (personal job discovery)"})
    with build_opener(NoRedirect()).open(req, timeout=15) as response:
        raw = response.read(4_000_001)
        if len(raw) > 4_000_000:
            raise ValueError("Public page exceeds download limit")
        return raw.decode(response.headers.get_content_charset() or "utf-8")


def same_origin(base, href):
    target = urlsplit(urljoin(base, href))
    if target.scheme == "https" and target.netloc == urlsplit(base).netloc:
        return target._replace(fragment="", query="").geturl()


def index_leads(soup, base, today):
    cards = soup.select("article.job-card")
    if not cards:
        raise ValueError("Internship index has no recognizable job cards")
    posts = []
    for card in cards:
        if any(card.get(key) and card[key][:10] < today for key in ("data-expiry", "data-window-end")):
            continue
        a = card.select_one("h3 a[href]")
        salary = card.select_one("p.salary")
        if not a:
            raise ValueError("Incomplete internship card")
        if not salary:
            continue
        link = same_origin(base, a["href"])
        if not link or not urlsplit(link).path.startswith("/jobs/"):
            raise ValueError("Unexpected index link")
        pay = salary.get_text(" ", strip=True)
        posts.append(Posting(card["data-id"], a.get_text(" ", strip=True), link,
                             " ".join([card["data-location"], card.get("data-mode", "")]),
                             "Index lists employer: " + card["data-company"], card["data-type"], pay,
                             review_note="Third-party listing: verify opening and stipend with employer"))
    return posts


def employer_job(slug, url, soup, today):
    body = (soup.find("main") or soup).get_text(" ", strip=True)
    if re.search(r"applications (?:closed|disabled)|position (?:is )?closed|no longer accepting applications", body, re.I):
        return None
    if slug == "lanmea":
        entries = [json.loads(s.get_text()) for s in soup.select('script[type="application/ld+json"]')]
        job = next((e for e in entries if isinstance(e, dict) and e.get("@type") == "JobPosting"), None)
        if not job:
            if soup.find(string=lambda s: s and s.strip().lower() == "closed"):
                return None
            raise ValueError("Expected employer JobPosting data")
        closes_at = closing_time(job.get("validThrough"))
        if closes_at and timezone.localdate(closes_at).isoformat() < today:
            return None
        location = job["jobLocation"]["address"]["addressLocality"]
        return Posting(urlsplit(url).path, job["title"], url, location, plain(job["description"]),
                       job.get("employmentType", ""), closes_at=closes_at)
    heading = soup.find("h1")
    if not heading:
        raise ValueError("Missing company job heading")
    # This employer puts workplace terms in the introductory badges after the role summary.
    loc = re.search(r"\b(Bengaluru|Hyderabad|Mumbai|Pune)\s+(On-site|Hybrid|Remote)\b", body, re.I)
    return Posting(urlsplit(url).path, heading.get_text(" ", strip=True), url, loc.group() if loc else "", body)


@scan_read
def fetch_careers(slug):
    base = SITES[slug]
    robots = RobotFileParser()
    try:
        robots.parse(read_page(urljoin(base, "/robots.txt")).splitlines())
    except HTTPError as exc:
        if exc.code != 404:
            raise
        robots.parse([])
    def soup_for(url):
        if not robots.can_fetch(CRAWLER_NAME, url):
            raise ValueError("Page disallowed by robots.txt")
        return BeautifulSoup(read_page(url), "html.parser")
    today = timezone.localdate().isoformat()
    index = soup_for(base)
    if slug == "go-careers":
        return index_leads(index, base, today)
    anchors = index.select("a[href]")
    closed = {same_origin(base, a["href"]) for a in anchors
              if re.search(r"position (?:is )?closed|applications closed", a.get_text(" ", strip=True), re.I)}
    links = {same_origin(base, a["href"]) for a in anchors}
    jobs = sorted(u for u in links if u and re.fullmatch(r"/careers/[\w-]+/?", urlsplit(u).path))
    if not jobs and re.search(r"\bno (?:current |open )?(?:positions|openings|vacancies)\b", index.get_text(" ", strip=True), re.I):
        return []
    if not 0 < len(jobs) <= 30:
        raise ValueError("Career index requires review: unexpected number of job links")
    posts = []
    for url in jobs:
        if url in closed:
            continue
        sleep(max(0.4, robots.crawl_delay(CRAWLER_NAME) or 0))
        try:
            detail = soup_for(url)
        except HTTPError as exc:
            if exc.code in (404, 410):
                continue
            raise
        post = employer_job(slug, url, detail, today)
        if post:
            posts.append(post)
    return posts
