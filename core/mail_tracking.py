"""Record role-specific recruitment mail. Gmail OAuth is optional for stand-alone scans."""
import base64
import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone as tz
from email.utils import parseaddr
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Application, CompanyWatch, JobMatch, MailSync, SubmissionAttempt, TrackingEvent, WebApproval
from .workspace import company_names, employer, opening_key

PRIVATE = Path(os.environ.get("DAYBREAK_GMAIL_DIR", settings.BASE_DIR / "private"))
CLIENT = PRIVATE / "gmail-client.json"
TOKEN = PRIVATE / "gmail-token.json"
READ = "https://www.googleapis.com/auth/gmail.readonly"
SEND = "https://www.googleapis.com/auth/gmail.send"
CALLBACK = "http://localhost:8000/gmail/callback/"
API = "https://gmail.googleapis.com/gmail/v1/users/me/"
STAGES = {
    "rejected": r"unfortunately.{0,70}(?:proceed|moving forward|move forward)|will not be (?:moving forward|proceeding)|application.{0,25}(?:unsuccessful|rejected)",
    "offer": r"(?:pleased|excited) to offer you|your offer letter",
    "interview": r"invite you (?:to|for) (?:an? |the )?interview|interview (?:invitation|scheduled|confirmation)",
    "assessment": r"(?:complete|invite you to take) (?:our|the|an?) (?:coding |technical |online )?(?:assessment|test)",
    "applied": r"thank(?:s| you) for applying|(?:received|reviewing) your application|\bapplication (?:has been |was )?received\b",
}


def words(text):
    return " ".join(re.findall(r"[a-z0-9]+", text.casefold()))


def import_mail(messages, source="Gmail plugin"):
    names = company_names()
    domains = {}
    for board, url in CompanyWatch.objects.filter(state="watching").values_list("board", "career_url"):
        domains.setdefault(board, set()).add((urlsplit(url).hostname or "").removeprefix("www."))
    jobs = [(job, words(employer(job, names)), words(job.title)) for job in JobMatch.objects.all().only(
        "pk", "title", "board", "description", "url", "profile_id")]
    threads = {}
    for thread, job_id in WebApproval.objects.exclude(gmail_thread_id="").values_list("gmail_thread_id", "job_id"):
        threads.setdefault(thread, set()).add(job_id)
    count = 0
    for msg in sorted(messages, key=lambda v: v["time"]):
        text = msg["subject"] + " " + msg.get("snippet", "")
        stage = next((s for s, pattern in STAGES.items() if re.search(pattern, text, re.I)), None)
        if not stage or not re.fullmatch(r"[A-Za-z0-9_-]{4,200}", msg["id"]):
            continue
        full = " " + words(text) + " "
        sender = (parseaddr(msg["sender"])[1].split("@")[-1]).lower()
        matches = []
        thread_jobs = threads.get(msg.get("thread_id"), set())
        for job, company, role in jobs:
            if thread_jobs:
                if job.pk not in thread_jobs:
                    continue
            elif not company or f" {role} " not in full or f" {company} " not in full:
                continue
            trusted = any(sender == domain or sender.endswith("." + domain) for domain in
                          ("lever.co", "ashbyhq.com", "greenhouse.io", "greenhouse-mail.io", "smartrecruiters.com", "keka.com"))
            hosts = domains.get(job.board, set()) | {(urlsplit(job.url).hostname or "").removeprefix("www.")}
            if trusted or any(host and (sender == host or sender.endswith("." + host)) for host in hosts):
                matches.append(job)
        if len({(j.profile_id, opening_key(j.url)) for j in matches}) != 1:
            continue
        job = matches[0]
        when = datetime.fromisoformat(msg["time"].replace("Z", "+00:00"))
        if when.tzinfo is None or when > timezone.now() + timedelta(minutes=5):
            continue
        with transaction.atomic():
            app = Application.objects.select_for_update().filter(job__in=matches).first()
            if not app and stage != "applied" and not thread_jobs:
                continue
            if not app:
                app, _ = Application.objects.get_or_create(job=job, defaults={"applied_on": timezone.localdate(when)})
            previous = app.events.order_by("-occurred_at").first()
            _, created = TrackingEvent.objects.get_or_create(reference="gmail:" + msg["id"], defaults={
                "application": app, "occurred_at": when, "source": "Gmail", "summary": msg["subject"][:300]})
            if created and (stage == "applied" or thread_jobs):
                receipt = "Employer receipt recorded from Gmail."
                WebApproval.objects.filter(job__in=matches).exclude(state="confirmed").update(
                    state="confirmed", message=receipt, changed_at=timezone.now())
                SubmissionAttempt.objects.filter(job__in=matches, state__in=["uncertain", "submitting"]).update(
                    state="confirmed", message=receipt, updated_at=timezone.now())
            if created and (not previous or previous.occurred_at <= when) and app.stage not in ("withdrawn", "rejected", "offer"):
                ranks = ["applied", "assessment", "interview", "offer", "rejected"]
                if ranks.index(stage) >= ranks.index(app.stage):
                    app.stage = stage
                    app.save(update_fields=["stage"])
            count += int(created)
    MailSync.objects.update_or_create(source=source, defaults={"checked_at": timezone.now(), "matched": count})
    return count


def request_json(url, *, form=None, payload=None, bearer=None):
    headers = {"Accept": "application/json"}
    data = None
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    if form is not None:
        data = urlencode(form).encode()
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    with urlopen(Request(url, data=data, headers=headers), timeout=20) as response:
        return json.load(response)


def client():
    data = json.loads(CLIENT.read_text(encoding="utf-8-sig"))
    return data.get("installed") or data["web"]


def save_client(upload, client_id="", client_secret=""):
    if upload:
        if upload.size > 16384:
            raise ValueError("Choose the Desktop OAuth client JSON downloaded from Google.")
        data = json.loads(upload.read().decode("utf-8-sig"))
        item = data.get("installed") if isinstance(data, dict) else None
    else:
        item = {"client_id": client_id.strip(), "client_secret": client_secret.strip()}
    if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k]
            for k in ("client_id", "client_secret")) or not item["client_id"].endswith(".apps.googleusercontent.com"):
        raise ValueError("Choose a Google Desktop OAuth client JSON.")
    if CLIENT.exists():
        raise ValueError("A local Google client is already configured.")
    save_private(CLIENT, {"installed": {"client_id": item["client_id"], "client_secret": item["client_secret"]}})


def save_private(path, data):
    temp = path.with_suffix(".tmp-" + secrets.token_hex(8))
    try:
        with open(temp, "x", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600)) as out:
            json.dump(data, out)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def connection_info():
    try:
        return json.loads(TOKEN.read_text())
    except (OSError, ValueError):
        return {}


def auth_url(session, allow_send):
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    session["gmail_auth"] = [state, verifier]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": client()["client_id"], "redirect_uri": CALLBACK, "response_type": "code",
        "scope": READ + (" " + SEND if allow_send else ""), "access_type": "offline", "prompt": "consent",
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})


def exchange(params):
    conf = client()
    return request_json("https://oauth2.googleapis.com/token", form={
        "client_id": conf["client_id"], "client_secret": conf["client_secret"], **params})


def finish_auth(code, verifier, expected_email):
    data = exchange({"grant_type": "authorization_code", "code": code, "code_verifier": verifier, "redirect_uri": CALLBACK})
    if not data.get("refresh_token") or READ not in data.get("scope", "").split():
        raise ValueError("Read access was not granted.")
    address = request_json(API + "profile", bearer=data["access_token"])["emailAddress"]
    if address.casefold() != expected_email.casefold():
        raise ValueError("Connect the Gmail account listed in your application profile.")
    save_private(TOKEN, {"refresh_token": data["refresh_token"], "scope": data["scope"], "email": address})


def access(scope=READ):
    saved = json.loads(TOKEN.read_text())
    if scope not in saved["scope"].split():
        raise ValueError("The Gmail connection needs the requested permission.")
    return exchange({"grant_type": "refresh_token", "refresh_token": saved["refresh_token"]})["access_token"]


def sync_connected_mail():
    if not TOKEN.exists():
        return
    prior = MailSync.objects.filter(source="Gmail API").first()
    start = (prior.checked_at - timedelta(days=2)) if prior else timezone.now() - timedelta(days=90)
    query = f"after:{int(start.timestamp())} -in:spam -in:trash -from:me " + (
        '{subject:application subject:applying subject:interview subject:assessment subject:"offer letter"}')
    token = access()
    page, messages = "", {}
    def collect(m):
        if {"SENT", "DRAFT", "SPAM", "TRASH"}.intersection(m.get("labelIds", [])):
            return
        h = {v["name"].lower(): v["value"] for v in m["payload"]["headers"]}
        messages[m["id"]] = {"id": m["id"], "thread_id": m.get("threadId", ""), "subject": h.get("subject", ""),
                             "sender": h.get("from", ""), "snippet": m.get("snippet", ""),
                             "time": datetime.fromtimestamp(int(m["internalDate"]) / 1000, tz.utc).isoformat()}
    while True:
        params = {"q": query, "maxResults": 100}
        if page:
            params["pageToken"] = page
        batch = request_json(API + "messages?" + urlencode(params), bearer=token)
        for row in batch.get("messages", []):
            m = request_json(API + "messages/" + row["id"] + "?format=metadata&metadataHeaders=From&metadataHeaders=Subject", bearer=token)
            collect(m)
        page = batch.get("nextPageToken")
        if not page:
            break
    threads = WebApproval.objects.exclude(gmail_thread_id="").exclude(
        job__application__stage__in=["withdrawn", "rejected", "offer"]).values_list("gmail_thread_id", flat=True).distinct()
    for thread_id in threads:
        try:
            thread = request_json(API + "threads/" + thread_id + "?format=metadata&metadataHeaders=From&metadataHeaders=Subject", bearer=token)
        except HTTPError as exc:
            if exc.code == 404:
                continue
            raise
        for m in thread.get("messages", []):
            collect(m)
    return import_mail(messages.values(), "Gmail API")
