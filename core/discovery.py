from collections import Counter

from django.db import transaction
from django.utils import timezone

from .boards import fetch
from .matching import evaluate
from .deleted_openings import identifiers
from .models import DeletedOpeningKey, JobMatch, Profile


def refresh(profile, board):
    started = timezone.now()
    posts = fetch(board)
    counts = Counter()
    rows = []
    skills = list(profile.evidence.filter(category="skill").values_list("subject", flat=True))
    for post in posts:
        result = evaluate(post, profile.search_preferences, skills)
        rows.append(JobMatch(profile=profile, board=board, posting_id=post.key, title=post.title,
                             location=post.location, url=post.url, description=post.description,
                             last_seen=started, **result))
    with transaction.atomic():
        Profile.objects.select_for_update().get(pk=profile.pk)
        deleted = set(DeletedOpeningKey.objects.filter(profile=profile).values_list("digest", flat=True))
        if deleted:
            rows = [row for row in rows if deleted.isdisjoint(identifiers(board, row.posting_id, row.url))]
        counts.update(row.status for row in rows)
        previous = JobMatch.objects.filter(profile=profile, board=board)
        if previous.filter(last_seen__gt=started).exists():
            return counts
        JobMatch.objects.bulk_create(rows, batch_size=100, update_conflicts=True,
                                     unique_fields=["profile", "board", "posting_id"],
                                     update_fields=["title", "location", "url", "description", "last_seen",
                                                    "status", "internship", "score", "reasons", "active"])
        previous.filter(last_seen__lt=started, active=True).update(active=False)
    return counts
