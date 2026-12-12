import json
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.models import EvidenceItem, Profile


class Command(BaseCommand):
    help = "Seed a profile and draft evidence from a local JSON packet."

    def add_arguments(self, parser):
        parser.add_argument("packet", type=Path)
        parser.add_argument("--update-profile", action="store_true",
                            help="Replace profile fields explicitly included in this packet.")

    @transaction.atomic
    def handle(self, packet, **options):
        try:
            data = json.loads(packet.read_text(encoding="utf-8"))
            fields = data["profile"]
            try:
                profile = Profile.objects.get(full_name=fields["full_name"])
            except Profile.DoesNotExist:
                profile = Profile()
            for key, value in fields.items():
                if key not in {f.name for f in Profile._meta.fields if f.editable and not f.primary_key}:
                    raise ValueError(f"Unknown profile field {key}")
                if options["update_profile"] or not getattr(profile, key):
                    setattr(profile, key, value)
            profile.full_clean()
            profile.save()
            added = 0
            for record in data["evidence"]:
                if set(record) - {"category", "subject", "claim", "source_reference", "fact_period"}:
                    raise ValueError("Unexpected evidence fields")
                item = EvidenceItem(profile=profile, **record)
                item.full_clean()
                _, created = EvidenceItem.objects.get_or_create(
                    profile=profile, category=item.category, subject=item.subject, claim=item.claim,
                    source_reference=item.source_reference, fact_period=item.fact_period,
                )
                added += created
        except (OSError, TypeError, KeyError, ValueError, ValidationError, Profile.MultipleObjectsReturned) as exc:
            raise CommandError(f"Invalid intake packet: {exc}") from exc
        self.stdout.write(f"Added {added} draft claims to profile {profile.pk}.")
