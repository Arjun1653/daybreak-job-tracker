from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from core.review_evidence import ReviewError, review_batch, review_opening


class Command(BaseCommand):
    help = "Extract Qwen evidence for a bounded batch of current Needs review openings."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=8, help="Maximum openings to review (1–30).")

    def handle(self, **options):
        limit = options["limit"]
        if not 1 <= limit <= 30:
            raise CommandError("Choose a limit between 1 and 30.")

        counts = Counter()
        for job in review_batch(limit):
            try:
                result, cached = review_opening(job)
            except ReviewError as exc:
                raise CommandError(f"Opening {job.pk}: {exc} Reviewed so far: {counts['reviewed']}.") from exc
            counts["reviewed"] += 1
            counts["cache"] += cached
            counts["with_passages"] += any(check["passages"] for check in result["checks"])
            counts["found"] += sum(bool(check["passages"]) for check in result["checks"])
            counts["total"] += len(result["checks"])
            counts["discarded"] += result["discarded"]
            counts["truncated"] += result["truncated"]
            self.stdout.write(f"{job.pk} | {job.title} | {job.url}")
            self.stdout.write(f"  Existing reasons: {' / '.join(job.reasons)}")
            elapsed = "cached" if cached else f"{result['elapsed_ms'] / 1000:.1f}s"
            self.stdout.write(f"  Source: {len(job.description.split())} words | Qwen: {elapsed}")
            for check in result["checks"]:
                self.stdout.write(f"  {check['label']}: {' / '.join(check['passages']) or 'No passage found'}")

        self.stdout.write(
            f"Reviewed {counts['reviewed']} openings ({counts['cache']} cached). "
            f"Found passages for {counts['found']}/{counts['total']} checks across {counts['with_passages']} openings. "
            f"Discarded {counts['discarded']} unusable excerpts. Partial descriptions: {counts['truncated']}."
        )
