"""Read-only public ATS feeds. One complete feed is one refresh unit."""
import json
import re
from dataclasses import dataclass
from datetime import datetime
from html import unescape
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .deadlines import closing_time
from .scan_session import scan_read


@dataclass
class Posting:
    key: str
    title: str
    url: str
    location: str
    description: str
    employment: str = ""
    compensation: str = ""
    review_note: str = ""
    closes_at: datetime | None = None
    experience_months: int | None = None


def plain(value):
    return unescape(re.sub(r"<[^>]+>", " ", unescape(value or ""))).strip()


def read_json(url):
    request = Request(url, headers={"User-Agent": "Daybreak/0.1 (personal job discovery)", "Accept": "application/json"})
    with urlopen(request, timeout=25) as response:
        return json.load(response)


@scan_read
def fetch(board):
    source, slug = board.split(":", 1)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", slug):
        raise ValueError("Invalid board name")
    posts = []
    if source == "workday":
        from .internship_feeds import workday_watch
        return workday_watch(board)
    if source == "screenloop":
        from .screenloop import internships
        return internships(slug)
    if source == "official":
        from .verify_leads import direct_watch
        return direct_watch(int(slug))
    if source == "directory":
        from .verify_leads import directory_watch
        return directory_watch(int(slug))
    if source == "careers":
        from .career_pages import fetch_careers
        return fetch_careers(slug)
    if source == "greenhouse":
        data = read_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true")
        for row in data["jobs"]:
            posts.append(Posting(str(row["id"]), row["title"], row["absolute_url"], row["location"]["name"],
                                 plain(row.get("content"))))
    elif source == "ashby":
        data = read_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true")
        for row in data["jobs"]:
            if row.get("isListed") is False:
                continue
            address = (row.get("address") or {}).get("postalAddress") or {}
            location = ", ".join(filter(None, [row.get("location"), address.get("addressCountry"),
                                               "Remote" if row.get("isRemote") else ""]))
            pay = (row.get("compensation") or {}).get("compensationTierSummary") or ""
            posts.append(Posting(row["jobUrl"], row["title"], row["jobUrl"], location,
                                 row.get("descriptionPlain") or "", row.get("employmentType") or "", pay,
                                 closes_at=closing_time(row.get("applicationDeadline"))))
    elif source == "lever":
        offset = 0
        seen = set()
        while True:
            rows = read_json(f"https://api.lever.co/v0/postings/{slug}?mode=json&limit=100&skip={offset}")
            if not isinstance(rows, list):
                raise ValueError("Unexpected Lever response")
            for row in rows:
                if row["id"] in seen:
                    raise ValueError("Repeated Lever posting during pagination")
                seen.add(row["id"])
                cat = row.get("categories") or {}
                pay = row.get("salaryRange") or {}
                pay_text = (f"{pay.get('currency')} {pay.get('min')}-{pay.get('max')} per {pay.get('interval')}"
                            if pay else "")
                body = [row.get("descriptionPlain"), *(plain(part.get("content")) for part in row.get("lists") or []),
                        row.get("additionalPlain")]
                location = ", ".join(filter(None, [cat.get("location"), row.get("workplaceType")]))
                posts.append(Posting(row["id"], row["text"], row["hostedUrl"], location,
                                     "\n".join(filter(None, body)), cat.get("commitment") or "", pay_text))
            if len(rows) < 100:
                break
            offset += len(rows)
    else:
        raise ValueError(f"Unknown board provider {source}")
    for post in posts:
        if not post.key or not post.title or urlsplit(post.url).scheme != "https":
            raise ValueError("Incomplete posting in feed")
    return posts
