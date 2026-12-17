import secrets
from datetime import date

from django.conf import settings
from django.contrib import messages
from django.core import signing
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models.functions import Substr
from django.http import FileResponse, Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django.views.decorators.debug import sensitive_post_parameters

from .application_browser import inspect_application
from .deleted_openings import delete_opening
from .company_background import attach_backgrounds
from .mail_tracking import CLIENT, TOKEN, SEND, auth_url, connection_info, finish_auth, save_client, sync_connected_mail
from .models import Application, DiscoveryRun, EvidenceItem, InboxDismissal, JobMatch, MailSync, Profile, TrackingEvent, WebApproval, SubmissionAttempt
from .review_evidence import ReviewError, cached_review, eligible_jobs, requested_checks, review_opening
from .tasks import enqueue_scan
from .web_apply import LANMEA_MAIL, fulfill_approval, method_for, signed_packet
from .workspace import RESUME, company_names, decorate, dismissal_identity, freshness, inventory, opening_key


def local(request):
    if request.get_host().split(":")[0] not in {"localhost", "127.0.0.1", "testserver"}:
        raise Http404


def context(section):
    profile = Profile.objects.exclude(search_preferences={}).first()
    latest = DiscoveryRun.objects.order_by("-pk").first()
    return {"section": section, "profile": profile, "run": latest, "today": timezone.localdate(),
            "busy": bool(latest and latest.state in ("running", "queued")),
            "initials": "".join(n[0] for n in profile.full_name.split()[:2]).upper() if profile else "C"}


@require_GET
def openings(request):
    local(request)
    ctx = context("Openings")
    names = company_names()
    items = {}
    for job in inventory().annotate(index_description=Substr("description", 1, 180)).defer("description", "review_evidence"):
        # Third-party index descriptions carry the employer name.
        key = (job.profile_id, opening_key(job.url))
        if key not in items:
            items[key] = decorate(job, names)
    jobs = list(items.values())
    eligible = [j for j in jobs if j.status != "skip"]
    groups = {"focus": eligible, "match": [j for j in jobs if j.status == "match"],
              "review": [j for j in jobs if j.status == "review"], "all": jobs}
    group = request.GET.get("group", "focus")
    kind, query = request.GET.get("kind", ""), request.GET.get("q", "").strip()[:150]
    shown = [j for j in groups.get(group, eligible) if (not kind or
             ("intern" if j.internship else "full") == kind) and
             query.casefold() in f"{j.company} {j.title} {j.location}".casefold()]
    page = Paginator(shown, 12).get_page(request.GET.get("page"))
    attach_backgrounds(page.object_list)
    ctx.update(page=page, group=group, kind=kind, query=query, focused=len(eligible), matched=len(groups["match"]),
               review=len(groups["review"]), total=len(jobs), applied=Application.objects.count(),
               filters=[("focus","For you"),("match","Qualified"),("review","Needs review"),("all","All open")])
    return render(request, "core/openings.html", ctx)


@require_http_methods(["GET", "POST"])
def decline_opening(request, pk):
    local(request)
    job = get_object_or_404(JobMatch, pk=pk)
    if request.method == "POST":
        if request.POST.get("confirm") != "delete" or request.POST.get("url") != job.url:
            return HttpResponseBadRequest("Review the current opening and confirm deletion.")
        try:
            delete_opening(job)
        except ValueError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, "Role deleted. Future scans will skip this opening.")
        return redirect("openings")
    ctx = context("Delete role")
    ctx["job"] = decorate(job, company_names())
    return render(request, "core/decline.html", ctx)


@require_POST
def change_dismissal(request, pk):
    local(request)
    rule = get_object_or_404(InboxDismissal, pk=pk)
    if request.POST.get("action") == "restore":
        rule.delete()
        messages.success(request, "Restored. Eligible openings will appear in the inbox.")
    elif request.POST.get("action") == "save" and request.POST.get("reason") in InboxDismissal.Reason.values:
        InboxDismissal.objects.filter(pk=pk).update(reason=request.POST["reason"])
        messages.success(request, "Reason updated.")
    else:
        return HttpResponseBadRequest("Choose a valid action and reason.")
    return redirect("hidden_items")


@require_GET
def hidden_items(request):
    local(request)
    ctx = context("Hidden items")
    ctx.update(rules=InboxDismissal.objects.select_related("job").order_by("company", "-pk"),
               reasons=InboxDismissal.Reason.choices)
    return render(request, "core/hidden.html", ctx)


@require_http_methods(["GET", "POST"])
def hide_opening(request, pk):
    local(request)
    job = decorate(get_object_or_404(JobMatch, pk=pk), company_names())
    scopes = InboxDismissal.Scope.choices
    if job.board == "careers:go-careers" and not job.description.removeprefix("Index lists employer: ").strip():
        scopes = [scopes[0]]
    query = request.GET.copy()
    for key in list(query):
        if key not in {"group", "q", "kind", "page"}:
            del query[key]
    inbox = reverse("openings", query=query)
    if request.method == "GET":
        ctx = context("Hide from inbox")
        ctx.update(job=job, scopes=scopes, reasons=InboxDismissal.Reason.choices, inbox=inbox)
        return render(request, "core/hide.html", ctx)
    scope, reason = request.POST.get("scope"), request.POST.get("reason")
    if scope not in dict(scopes) or reason not in InboxDismissal.Reason.values:
        return HttpResponseBadRequest("Choose what to hide and a reason.")
    InboxDismissal.objects.update_or_create(
        profile_id=job.profile_id, scope=scope, identity=dismissal_identity(job, scope, job.company),
        defaults={"reason": reason}, create_defaults={"job": job, "company": job.company, "reason": reason})
    label = job.company if scope == InboxDismissal.Scope.COMPANY else job.title
    messages.success(request, f"Hidden from the inbox: {label}.")
    return redirect(inbox)


@require_POST
def start_run(request):
    local(request)
    try:
        enqueue_scan()
    except Exception:
        messages.error(request, "Could not start a scan. Check the worker and Redis.")
    return redirect("openings")


@require_GET
def status(request):
    local(request)
    row = DiscoveryRun.objects.order_by("-pk").values("pk", "state").first()
    return JsonResponse(row or {"pk": None, "state": "idle"})


def track(request):
    local(request)
    ctx = context("Tracking")
    names = company_names()
    apps = list(Application.objects.select_related("job").prefetch_related("events").order_by("-applied_on", "-pk"))
    for app in apps:
        decorate(app.job, names)
    requests = list(WebApproval.objects.filter(job__application__isnull=True).select_related("job").order_by("-changed_at"))
    for req in requests:
        decorate(req.job, names)
    info = connection_info()
    ctx.update(apps=apps, approvals=requests, stages=Application._meta.get_field("stage").choices,
               pending=sum(r.state not in ("cancelled", "blocked") for r in requests),
               interviews=sum(a.stage == "interview" for a in apps), offers=sum(a.stage == "offer" for a in apps),
               mail=MailSync.objects.order_by("-checked_at").first(), connected=bool(info), client_ready=CLIENT.exists(),
               gmail_address=info.get("email", ""), send_ready=SEND in info.get("scope", "").split(),
               cutoff=freshness(), extra_attempts=SubmissionAttempt.objects.exclude(job__webapproval__isnull=False).exclude(
                   job__application__isnull=False).select_related("job").order_by("-updated_at")[:30])
    return render(request, "core/tracking.html", ctx)


@require_POST
def update_app(request, pk):
    local(request)
    app = get_object_or_404(Application, pk=pk)
    stage = request.POST.get("stage")
    if stage not in dict(Application._meta.get_field("stage").choices):
        return HttpResponseBadRequest("Unknown stage")
    try:
        follow = date.fromisoformat(request.POST["follow"]) if request.POST.get("follow") else None
    except ValueError:
        return HttpResponseBadRequest("Invalid follow-up date")
    with transaction.atomic():
        app.stage, app.follow_up_on = stage, follow
        app.save(update_fields=["stage", "follow_up_on"])
        TrackingEvent.objects.create(application=app, source="Manual", reference=secrets.token_hex(16),
            occurred_at=timezone.now(), summary="Stage updated to " + stage)
    return redirect("tracking")


@require_POST
def record_applied(request, pk):
    local(request)
    job = get_object_or_404(JobMatch, pk=pk)
    if request.POST.get("confirmed") != "yes":
        return HttpResponseBadRequest("Confirm that you already submitted this application.")
    Application.objects.get_or_create(job=job, defaults={"applied_on": timezone.localdate(), "notes": "Recorded by candidate"})
    return redirect("tracking")


def job_detail(request, pk):
    local(request)
    job = get_object_or_404(JobMatch.objects.select_related("profile"), pk=pk)
    ctx = context("Opening details")
    method = method_for(job)
    answers = {}
    if request.method == "POST":
        labels = request.POST.getlist("label")
        values = request.POST.getlist("value")
        if len(labels) != len(values) or len(labels) > 100:
            return HttpResponseBadRequest("Invalid answers")
        answers = {k.strip(): v.strip() for k,v in zip(labels, values) if k.strip() and v.strip()}
    available = inventory().filter(pk=pk).exists()
    ctx.update(job=decorate(job, company_names()), available=available, method=method, resume=RESUME, recipient=LANMEA_MAIL,
               answers=answers, questions=[])
    if available:
        ctx["qwen_evidence"] = cached_review(job)
        ctx["qwen_available"] = bool(settings.DAYBREAK_OLLAMA_URL and settings.DAYBREAK_OLLAMA_MODEL and requested_checks(job))
    attach_backgrounds([job])
    if method == "email":
        p = job.profile
        info = connection_info()
        ctx["mail_ready"] = SEND in info.get("scope", "").split() and info.get("email", "").casefold() == p.application_email.casefold()
        links = "\n".join(filter(None, [p.github_url, p.linkedin_url]))
        project = next((item for item in EvidenceItem.confirmed_for(p)
                        if item.category == "project" and item.source_reference.startswith("https://github.com/")), None)
        project_note = f"\n\n{project.subject} — {project.claim}" if project else ""
        ctx["draft"] = answers.get("Email body") or (
            f"Hello {job.company} team,\n\nI’m applying for the {job.title} opening. "
            f"I’ve attached my résumé.{project_note}\n\n{links}\n\nBest,\n{p.full_name}")
    if request.method == "GET" and request.GET.get("inspect") and available and method == "browser":
        try:
            questions = inspect_application(job, signed_packet(job, method, {})[0])
            ctx["questions"] = list(dict.fromkeys(q.partition(": ")[2] for q in questions if q.startswith("Required: ")))
        except Exception:
            ctx["error"] = "The employer form could not be inspected. You can still open the listing."
    if request.method == "POST" and available and job.status != "skip" and job.board != "careers:go-careers":
        try:
            if method == "email" and not answers.get("Email body"):
                raise ValueError("Enter the email you want to send.")
            _, _, _, token = signed_packet(job, method, answers)
            ctx["sealed"] = signing.dumps({"pk": pk, "token": token, "answers": answers, "method": method}, salt="web-approval", compress=True)
        except ValueError as exc:
            ctx["error"] = str(exc)
    return render(request, "core/detail.html", ctx)


@require_POST
def qwen_review(request, pk):
    local(request)
    job = get_object_or_404(eligible_jobs(), pk=pk)
    try:
        review_opening(job)
    except ReviewError as exc:
        messages.error(request, str(exc))
    return redirect(reverse("detail", args=[pk]) + "#qwen-review")


@require_POST
def approve(request, pk):
    local(request)
    try:
        payload = signing.loads(request.POST.get("packet",""), salt="web-approval", max_age=3600)
        if payload["pk"] != pk:
            raise ValueError("The selected opening changed.")
        with transaction.atomic():
            job = get_object_or_404(JobMatch.objects.select_for_update(), pk=pk)
            if not inventory().filter(pk=pk).exists() or job.status == "skip" or job.board == "careers:go-careers":
                raise ValueError("This role is no longer available for approval.")
            method, answers = method_for(job), payload["answers"]
            token = signed_packet(job, method, answers)[3]
            if token != payload["token"] or method != payload["method"]:
                raise ValueError("The packet changed. Review it again.")
            req, _ = WebApproval.objects.update_or_create(job=job, defaults={
                "token": token, "method": method, "answers": answers, "state":"queued", "message":""})
        try:
            fulfill_approval.delay(req.pk, token)
        except Exception:
            WebApproval.objects.filter(pk=req.pk,state="queued").update(state="blocked",message="Worker queue unavailable.")
        return redirect("tracking")
    except (signing.BadSignature, ValueError) as exc:
        messages.error(request, "Preview expired or changed. Review the opening again." if isinstance(exc, signing.BadSignature) else str(exc))
        return redirect("detail", pk=pk)


@require_POST
@sensitive_post_parameters("client_secret")
def gmail_connect(request):
    local(request)
    if not CLIENT.exists():
        upload = request.FILES.get("client")
        try:
            save_client(upload, request.POST.get("client_id", ""), request.POST.get("client_secret", ""))
        except (ValueError, OSError):
            messages.error(request, "Select your Google Desktop client JSON or enter its client ID and secret.")
            return redirect("tracking")
    return redirect(auth_url(request.session, request.POST.get("send") == "yes"))


@require_GET
def gmail_callback(request):
    local(request)
    state, verifier = request.session.pop("gmail_auth", ["", ""])
    if not state or not secrets.compare_digest(state, request.GET.get("state","")) or not request.GET.get("code"):
        return HttpResponseBadRequest("Gmail authorization was not completed.")
    try:
        profile = Profile.objects.exclude(search_preferences={}).get()
        finish_auth(request.GET["code"], verifier, profile.application_email)
        messages.success(request, "Gmail connected. Check your sending permission below.")
    except ValueError as exc:
        messages.error(request, str(exc) if type(exc) is ValueError else "Google could not complete the connection.")
    except Exception:
        messages.error(request, "Google did not complete the Gmail connection.")
    return redirect("tracking")


@require_POST
def gmail_sync(request):
    local(request)
    if TOKEN.exists():
        try:
            n = sync_connected_mail()
            messages.success(request, f"Mailbox checked. {n} new tracking updates.")
        except Exception:
            messages.error(request, "Gmail sync failed. Check your connection and try again.")
    return redirect("tracking")


@require_GET
def asset(request, filename):
    if filename not in {"workspace.css","icons.svg","workspace.js"}:
        raise Http404
    path = settings.BASE_DIR / "core" / "static" / "core" / filename
    return FileResponse(path.open("rb"),content_type={"css":"text/css","svg":"image/svg+xml","js":"text/javascript"}[path.suffix[1:]])
