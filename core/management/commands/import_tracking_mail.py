import json
import sys
from django.core.management.base import BaseCommand, CommandError
from core.mail_tracking import import_mail


class Command(BaseCommand):
    help = "Import role-specific Gmail connector message metadata as JSON on stdin."

    def handle(self, **options):
        rows = json.load(sys.stdin)
        if not isinstance(rows, list) or not all(isinstance(row, dict) and all(
                isinstance(row.get(key), str) for key in ("id", "time", "sender", "subject")) for row in rows):
            raise CommandError("Expected messages with id, time, sender and subject.")
        self.stdout.write(f"Recorded {import_mail(rows)} new tracking updates.")
