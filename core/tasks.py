from celery import shared_task
from django.core.management import call_command
from django.db import connection, transaction
from django.utils import timezone
from datetime import timedelta
from io import StringIO
import logging
from .company_discovery import discover_companies
from .web_discovery import run_web_discovery
from .verify_leads import verify_pending
from .directory_discovery import discover_directory
from .internship_feeds import discover_internships
from .models import DiscoveryRun
from .scan_session import scan_session
from .web_apply import fulfill_approval  # Register the dashboard submission task with the worker.


def reserve_run():
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(724815)")
        pending = DiscoveryRun.objects.filter(state__in=["queued", "running"])
        pending.filter(started_at__lt=timezone.now() - timedelta(hours=2)).update(
            state="interrupted", finished_at=timezone.now(), detail="Worker did not finish this scan.")
        current = pending.first()
        return (current, False) if current else (DiscoveryRun.objects.create(), True)


@shared_task
def discover_jobs(run_id=None):
    if run_id is None:
        run, new = reserve_run()
        if not new:
            return run.pk
        run_id = run.pk
    if not DiscoveryRun.objects.filter(pk=run_id, state="queued").update(state="running"):
        return run_id
    with scan_session() as stats:
        problems = scan_sources()
    try:
        from .mail_tracking import sync_connected_mail
        sync_connected_mail()
    except Exception:
        problems.append("Gmail refresh failed. Check the connection in Tracking.")
        logging.exception("Mailbox refresh failed")
    DiscoveryRun.objects.filter(pk=run_id, state="running").update(
        state="partial" if problems else "complete", finished_at=timezone.now(),
        detail="\n".join(dict.fromkeys(problems))[:4000], search_stats=stats)
    return run_id


def scan_sources():
    problems = []
    for label, action in [("Company directory", discover_directory), ("Web search", run_web_discovery),
                          ("Internship feeds", discover_internships), ("Internship index", discover_companies),
                          ("Lead verification", verify_pending)]:
        try:
            outcome = action()
            if isinstance(outcome, list):
                problems.extend(outcome)
        except Exception as exc:
            problems.append(f"{label}: {exc}")
            logging.exception("%s failed", label)
    errors = StringIO()
    try:
        call_command("discover_jobs", limit=0, stderr=errors)
    except Exception as exc:
        problems.append(errors.getvalue().strip() or str(exc))
    return problems


def enqueue_scan():
    run, new = reserve_run()
    if new:
        try:
            discover_jobs.delay(run.pk)
        except Exception:
            DiscoveryRun.objects.filter(pk=run.pk, state="queued").update(
                state="failed", finished_at=timezone.now(), detail="The worker queue is unavailable.")
            raise
    return run
