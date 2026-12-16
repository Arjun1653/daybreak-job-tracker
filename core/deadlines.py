"""Employer application windows in the dashboard's local time zone."""
import re
from datetime import datetime, time

from django.utils import timezone


LABEL = re.compile(
    r"\b(?:apply by|last date to apply|application deadline|applications? close(?:s)?(?: on)?)"
    r"\s*(?:is\s+|[:–-]\s*)?(\d{4}-\d{2}-\d{2}|\d{1,2}\s+[a-z]{3,9}\s+\d{4}"
    r"|[a-z]{3,9}\s+\d{1,2},?\s+\d{4})\b", re.I)


def closing_time(value):
    """Keep explicit offsets. A date alone includes the entire local day."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value[:10]):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if len(value) == 10:
        stamp = datetime.combine(stamp.date(), time.max)
    return timezone.make_aware(stamp) if timezone.is_naive(stamp) else stamp


def described_deadline(description):
    dates = set()
    for value in LABEL.findall(description):
        for fmt in ("%Y-%m-%d", "%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y"):
            try:
                date = datetime.strptime(value.replace(",", ""), fmt).date()
            except ValueError:
                continue
            dates.add(date)
            break
    if len(dates) == 1:
        return closing_time(dates.pop().isoformat())
