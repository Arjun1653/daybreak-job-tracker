import hashlib
import json
from datetime import timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit

from django.db.models.functions import Substr
from django.utils import timezone

from .models import Application, CompanyWatch, DiscoveryRun, InboxDismissal, JobMatch, SubmissionAttempt, WebApproval

RESUME = "resume.pdf"


def freshness():
    latest = DiscoveryRun.objects.exclude(state__in=["queued", "interrupted"]).order_by("-pk").first()
    cutoff = timezone.now() - timedelta(hours=24)
    return max(cutoff, latest.started_at) if latest else cutoff


def company_names():
    names = {"lanmea": "Lanmea", "mytribe": "mytribe", "josys": "Josys", "fampay": "Fam",
             "fourkites": "FourKites", "hevodata": "Hevo Data", "sarvam": "Sarvam"}
    for board, company in CompanyWatch.objects.filter(state="watching").exclude(board="").values_list("board", "company"):
        if len(company) < 65 or board.startswith("workday:"):
            names[board] = company
    return names


def employer(job, names):
    if job.board == "careers:go-careers":
        text = job.index_description if hasattr(job, "index_description") else job.description
        return text.removeprefix("Index lists employer: ").splitlines()[0][:100] if text else "Go Careers"
    slug = job.board.partition(":")[2]
    return names.get(job.board) or names.get(slug) or slug.replace("-", " ").title() or urlsplit(job.url).hostname


def opening_key(url):
    u = urlsplit(url)
    host = u.netloc.lower().removesuffix(":443")
    if host == "boards.greenhouse.io":
        host = "job-boards.greenhouse.io"
    query = sorted((k, v) for k, v in parse_qsl(u.query) if not k.lower().startswith("utm_") and k != "gh_src")
    return (host, u.path.rstrip("/"), urlencode(query))


def dismissal_identity(job, scope, company):
    value = company.casefold().strip() if scope == InboxDismissal.Scope.COMPANY else opening_key(job.url)
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def visible_openings(jobs):
    rules = list(InboxDismissal.objects.select_related("job").only(
        "profile_id", "scope", "identity", "job_id", "job__board", "job__url"))
    if not rules:
        return jobs
    hidden_openings, hidden_jobs, hidden_companies, hidden_boards = set(), set(), set(), set()
    for rule in rules:
        if rule.scope == InboxDismissal.Scope.OPENING:
            hidden_jobs.add(rule.job_id)
            hidden_openings.add((rule.profile_id, rule.identity))
            hidden_openings.add((rule.profile_id, dismissal_identity(rule.job, rule.scope, "")))
        else:
            hidden_companies.add((rule.profile_id, rule.identity))
            if rule.job.board != "careers:go-careers":
                hidden_boards.add((rule.profile_id, rule.job.board))
    names = company_names() if hidden_companies else {}
    candidates = jobs.exclude(pk__in=hidden_jobs).only("pk", "profile_id", "url", "board").annotate(
        index_description=Substr("description", 1, 180))
    for job in candidates.iterator():
        if (job.profile_id, job.board) in hidden_boards:
            hidden_jobs.add(job.pk)
            continue
        if hidden_openings:
            key = dismissal_identity(job, InboxDismissal.Scope.OPENING, "")
            if (job.profile_id, key) in hidden_openings:
                hidden_jobs.add(job.pk)
                continue
        if hidden_companies:
            key = dismissal_identity(job, InboxDismissal.Scope.COMPANY, employer(job, names))
            if (job.profile_id, key) in hidden_companies:
                hidden_jobs.add(job.pk)
    return jobs.exclude(pk__in=hidden_jobs)


def inventory():
    tracked = Application.objects.values_list("job__url", flat=True)
    approved = WebApproval.objects.exclude(state__in=["blocked", "cancelled"]).values_list("job__url", flat=True)
    in_flight = SubmissionAttempt.objects.filter(state__in=["preparing", "submitting", "uncertain", "confirmed"]).values_list("job__url", flat=True)
    occupied = {opening_key(url) for group in (tracked, approved, in_flight) for url in group}
    jobs = JobMatch.objects.filter(active=True, last_seen__gte=freshness())
    if occupied:
        excluded = [pk for pk, url in jobs.values_list("pk", "url") if opening_key(url) in occupied]
        jobs = jobs.exclude(pk__in=excluded)
    return visible_openings(jobs)


def decorate(job, names):
    job.company = employer(job, names)
    job.monogram = "".join(x[0] for x in job.company.split()[:2]).upper() or "·"
    job.pay = next((r.split(": ", 1)[1] for r in job.reasons if r.startswith(("Advertised pay: ", "Indexed pay: "))), "")
    job.listed_pay = any(r.startswith("Indexed pay:") for r in job.reasons)
    return job
