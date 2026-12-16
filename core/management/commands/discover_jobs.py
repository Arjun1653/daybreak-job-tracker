from datetime import timedelta
from http.client import HTTPException

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.discovery import refresh
from core.custom_careers import refresh_page
from core.models import CompanyWatch, JobMatch, Profile
from core.scan_session import current_scan
from core.company_background import attach_backgrounds, refresh_backgrounds
from core.workspace import company_names, decorate, visible_openings


class Command(BaseCommand):
    help = "Refresh public boards and print active technical matches, internships first."

    def add_arguments(self, parser):
        parser.add_argument("--board", action="append", help="Provider and public board slug, e.g. lever:fampay")
        parser.add_argument("--profile", type=int)
        parser.add_argument("--limit", type=int, default=8)

    def handle(self, **options):
        profiles = Profile.objects.exclude(search_preferences={})
        if options["profile"]:
            profiles = profiles.filter(pk=options["profile"])
        if not profiles.exists():
            raise CommandError("No configured search profile")
        failed = []
        watched = set(CompanyWatch.objects.filter(state="watching").values_list("board", flat=True))
        disabled = set(CompanyWatch.objects.filter(state="disabled").values_list("board", flat=True)) - watched
        existing = set(JobMatch.objects.filter(active=True).values_list("board", flat=True))
        boards = options["board"] or sorted((set(settings.JOB_BOARDS) | watched | existing) - disabled - {""})
        if not options["board"]:
            recent = set(CompanyWatch.objects.filter(
                state="watching", board__startswith="page:",
                verified_at__gte=timezone.now() - timedelta(hours=12),
            ).values_list("board", flat=True))
            boards = [board for board in boards if board not in recent]
            scan = current_scan.get()
            if scan:
                scan["stats"]["recent_pages"] = len(recent)
        upgrades = set()
        for board in boards:
            if board.startswith("page:"):
                try:
                    changed = refresh_page(int(board.split(":")[1]))
                    if changed:
                        updated = CompanyWatch.objects.get(pk=int(board.split(":")[1]))
                        if updated.state == "watching" and updated.board and updated.board != board:
                            upgrades.add(updated.board)
                    self.stdout.write(f"{board}: careers page {'changed' if changed else 'unchanged'}")
                except (OSError, HTTPException, ValueError, CompanyWatch.DoesNotExist) as exc:
                    failed.append(board)
                    self.stderr.write(f"{board} refresh failed: {exc}")
        boards = sorted(board for board in set(boards) | upgrades if not board.startswith("page:"))
        for profile in profiles:
            for board in boards:
                try:
                    counts = refresh(profile, board)
                except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
                    failed.append(board)
                    self.stderr.write(f"{board} refresh failed: {exc}")
                    continue
                self.stdout.write(f"{board}: {sum(counts.values())} open, {counts['match']} matched, {counts['review']} need review")
            active = JobMatch.objects.filter(profile=profile, active=True, board__in=boards)
            problems = refresh_backgrounds(active)
            for problem in problems:
                self.stderr.write(problem)
            failed.extend(problems)
            shortlist = active.filter(application__isnull=True).exclude(status="skip")
            if options["limit"] <= 0:
                continue
            names = company_names()
            selected = [decorate(job, names) for job in visible_openings(shortlist)[:options["limit"]]]
            for job in attach_backgrounds(selected):
                self.stdout.write(f"{job.status.upper()} | {job.title} | {job.location} | {job.url}\n  " + " / ".join(job.reasons))
                if job.closes_at:
                    self.stdout.write(f"  Apply by {job.deadline_label}")
                if job.background:
                    facts = job.background.facts
                    self.stdout.write("  Company background: " + " · ".join(filter(None, [
                        facts["method"], facts.get("summary"), facts.get("source"), str(job.background.checked_at.date())])))
        if failed:
            raise CommandError("Incomplete refresh: " + ", ".join(failed))
