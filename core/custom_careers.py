"""Read employer-linked job indexes and track changes to public careers HTML."""
import hashlib
import json
import re
from urllib.parse import urldefrag, urljoin, urlsplit

from django.utils import timezone

from .boards import Posting
from .employer_pages import employer_reader
from .matching import INTERN
from .models import CompanyWatch
from .verify_leads import job_nodes, structured_post

HIRING = re.compile(r"\b(careers?|jobs|hiring|open (?:positions|roles)|openings|join (?:us|our team))\b", re.I)
DETAIL = re.compile(r"/(?:jobs?|positions|openings)/[\w-]+/?$", re.I)
UTILITY = {"apply", "refer", "search", "login", "jobs", "openings"}


def hosted_index(url):
    u = urlsplit(url)
    return u.scheme == "https" and u.port in (None, 443) and not (u.username or u.password) and (
        (u.hostname == "careers.kula.ai" and re.fullmatch(r"/[\w-]+/?", u.path)) or
        (re.fullmatch(r"[\w-]+\.(?:careers-page\.com|keka\.com|darwinbox\.in)", u.hostname or "")
         and u.path.rstrip("/") in ("", "/careers", "/ms/candidate/careers"))
    )


def detail_links(page, index):
    base = urlsplit(index)
    urls = {}
    for a in page.select("a[href]"):
        url = urldefrag(urljoin(index, a["href"])).url
        u = urlsplit(url)
        if u.scheme != "https" or u.netloc != base.netloc:
            continue
        path = u.path.rstrip("/")
        if base.hostname == "careers.kula.ai":
            if not re.fullmatch(re.escape(base.path.rstrip("/")) + r"/\d+-[\w-]+", path):
                continue
        elif (not DETAIL.search(path) and not re.search(
                r"\b(?:engineer|developer|intern)\b", a.get_text(" ", strip=True), re.I
        )) or path.rsplit("/", 1)[-1].lower() in UTILITY:
            continue
        if path != base.path.rstrip("/"):
            urls[url] = None
    return list(urls)


def indexed_posts(read, page, url):
    links = detail_links(page, url)
    if not links:
        jobs = list(job_nodes(page))
        if jobs:
            posts = {}
            for job in jobs:
                detail = urljoin(url, job.get("url") or url)
                if urlsplit(detail).netloc != urlsplit(url).netloc or urlsplit(detail).scheme != "https" or detail in posts:
                    raise ValueError("Index has ambiguous job URLs")
                posts[detail] = structured_post(detail, job)
            return [post for post in posts.values() if post is not None]
        if re.search(r"\b(?:0 open positions|no (?:current |open )?(?:vacancies|openings|positions))\b",
                     page.get_text(" ", strip=True), re.I):
            return []
        raise ValueError("No recognizable job detail links")
    if len(links) > 60 or page.select_one('a[rel~="next"]') or any(
        re.fullmatch(r"next(?: page)?|load more(?: jobs)?", a.get_text(" ", strip=True), re.I)
        for a in page.select("a[href],button") if not a.has_attr("disabled")
    ):
        raise ValueError("Job index exceeds supported single-page coverage")
    posts = {}
    host = urlsplit(url).hostname
    if host == "careers.kula.ai" or host.endswith(".careers-page.com"):
        return card_posts(read, page, url, links)
    for detail in links:
        doc = read(detail)
        nodes = list(job_nodes(doc))
        if len(nodes) != 1:
            raise ValueError("Job detail is missing a unique JobPosting")
        post = structured_post(doc.employer_url or detail, nodes[0])
        if post:
            posts[post.key] = post
    return list(posts.values())


def card_posts(read, page, url, links):
    kula = urlsplit(url).hostname == "careers.kula.ai"
    posts = {}
    for card in page.select(".chakra-card" if kula else "article.job-card"):
        a = card.select_one("a[href]" if kula else "a.job-title-link[href]")
        if a is None:
            raise ValueError("Job card has no detail link")
        detail = urljoin(url, a["href"])
        if kula:
            fields = [p.get_text(" ", strip=True) for p in card.select("p.chakra-text")]
            if len(fields) < 2:
                raise ValueError("Unrecognized Kula job card")
            title, location = fields[:2]
            employment = " ".join(fields[2:])
        else:
            title = a.get_text(" ", strip=True)
            city = card.select_one("li")
            location = city.get_text(" ", strip=True) if city else ""
            employment = ""
        if not title or detail in posts or detail not in links:
            raise ValueError("Incomplete or repeated job card")
        post = Posting(detail, title, detail, location, card.get_text(" ", strip=True), employment,
                       review_note="Only the employer's listing card has been checked")
        posts[detail] = post
    if set(posts) != set(links):
        raise ValueError("Job cards do not cover all visible detail links")
    # Read internship details for stipend evidence. The other cards can be tracked in one request.
    for detail, post in list(posts.items()):
        if INTERN.search(post.title + " " + post.employment):
            doc = read(detail)
            nodes = list(job_nodes(doc))
            if len(nodes) == 1:
                full = structured_post(detail, nodes[0])
                if full is None:
                    del posts[detail]
                else:
                    posts[detail] = full
    return list(posts.values())


def career_snapshot(page, url):
    fragment = urlsplit(url).fragment
    if fragment:
        anchor = page.find(id=fragment)
        if anchor is None:
            raise ValueError("Careers section missing")
        elements = [anchor]
        if anchor.name in ("h1", "h2", "h3", "h4"):
            for sibling in anchor.find_next_siblings():
                if sibling.name in ("h1", "h2", "h3", "h4"):
                    break
                elements.append(sibling)
    else:
        elements = [page.find("main") or page.body or page]
    texts, links = [], set()
    for el in elements:
        for tag in el.select("header,footer,nav,script,style,noscript,template,[hidden]"):
            tag.decompose()
        texts.append(" ".join(el.stripped_strings))
        for a in el.select("a[href],iframe[src]"):
            href = a.get("href") or a.get("src")
            target = urljoin(url, href)
            if HIRING.search(a.get_text(" ", strip=True) + " " + target) and urlsplit(target).scheme == "https":
                links.add(target)
    body = " ".join(" ".join(texts).split())
    hiring_copy = re.search(r"\b(join (?:us|our team)|hir(?:e|ing)|open (?:positions|roles)|openings|explore jobs|apply (?:now|for))\b", body, re.I)
    if len(body) < 60 or not hiring_copy:
        raise ValueError("No readable hiring section")
    content = json.dumps([body, sorted(links)], ensure_ascii=False)
    return hashlib.sha256(content.encode()).hexdigest()


def refresh_page(pk):
    item = CompanyWatch.objects.get(pk=pk, state="watching")
    page = employer_reader(item.career_url)(item.career_url)
    if urlsplit(item.career_url).path.strip("/") and not urlsplit(page.employer_url).path.strip("/"):
        raise ValueError("Careers page now redirects to the homepage")
    digest = career_snapshot(page, item.career_url)
    evidence = dict(item.verification)
    changed = digest != evidence.get("page_digest")
    now = timezone.now()
    if changed:
        evidence.update(page_digest=digest, page_changed_at=now.isoformat(), result="Careers page content changed")
    updated = CompanyWatch.objects.filter(pk=pk, state="watching", verified_at=item.verified_at).update(
        verification=evidence, verified_at=now, last_seen=now)
    if updated and changed:
        from .directory_discovery import check_directory_company
        item.refresh_from_db()
        check_directory_company(item)
    return changed
