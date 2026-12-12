from django.core.management.base import BaseCommand
from core.tasks import enqueue_scan


class Command(BaseCommand):
    help = "Start one morning scan or join the scan already in progress."

    def handle(self, **options):
        run = enqueue_scan()
        self.stdout.write(f"Morning scan {run.pk}: {run.state}")
