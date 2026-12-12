import hashlib
import json

from django.db import transaction
from django.db.models.deletion import ProtectedError

from .models import DeletedOpeningKey, InboxDismissal, JobMatch, Profile
from .workspace import opening_key


def identifiers(board, posting_id, url):
    keys = (("posting", board, str(posting_id)), ("url", opening_key(url)))
    return {hashlib.sha256(json.dumps(key).encode()).hexdigest() for key in keys}


@transaction.atomic
def delete_opening(job):
    Profile.objects.select_for_update().get(pk=job.profile_id)
    current = JobMatch.objects.select_for_update().filter(pk=job.pk).first()
    if not current:
        return
    if (job.board, job.posting_id, job.url) != (current.board, current.posting_id, current.url):
        raise ValueError("The opening changed. Review it again.")
    key = opening_key(current.url)
    copies = [
        row for row in JobMatch.objects.filter(profile_id=job.profile_id).only("board", "posting_id", "url")
        if opening_key(row.url) == key
    ]
    matches = JobMatch.objects.filter(pk__in=[row.pk for row in copies])
    if InboxDismissal.objects.filter(scope="company", job__in=matches).exists():
        raise ValueError("Restore the company in Hidden items before deleting this opening.")
    try:
        matches.delete()
    except ProtectedError as exc:
        raise ValueError("This opening has application activity. Its history is available in Tracking.") from exc
    keys = set().union(*(identifiers(row.board, row.posting_id, row.url) for row in copies))
    DeletedOpeningKey.objects.bulk_create(
        [DeletedOpeningKey(profile_id=job.profile_id, digest=value) for value in keys], ignore_conflicts=True)
