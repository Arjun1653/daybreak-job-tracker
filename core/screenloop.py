import json
from bs4 import BeautifulSoup

from .boards import Posting, plain
from .employer_pages import employer_reader
from .matching import INTERN


def props(soup, field):
    for node in soup.select("[data-react-props]"):
        data = json.loads(node["data-react-props"])
        if field in data:
            return data
    raise ValueError(f"Missing Screenloop {field}")


def internships(slug, title=None):
    base = f"https://app.screenloop.com/careers/{slug}/"
    read = employer_reader(base)
    rows = props(read(base), "jobPosts")["jobPosts"]
    posts = []
    for row in rows:
        if not INTERN.search(row["name"]) or (title and row["name"].casefold() != title.casefold()):
            continue
        url = base + "job_posts/" + str(int(row["id"]))
        data = props(read(url), "jobPostHtmlString")
        job = data["previewJobPost"]
        if data.get("previewMode") or job["name"] != row["name"]:
            continue
        location = ", ".join(filter(None, [job.get("location"), job.get("locationType")]))
        salary = job.get("salary")
        posts.append(Posting(str(row["id"]), job["name"], url, location, plain(data["jobPostHtmlString"]),
                             "Internship", salary if isinstance(salary, str) else ""))
    return posts
