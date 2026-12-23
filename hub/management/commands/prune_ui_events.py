"""``manage.py prune_ui_events``: delete page events received more than 90 days ago and errors
more than 180 days ago, now (the endpoint does it by itself once a day; see ``hub/ui_events.py``)."""

from django.core.management.base import BaseCommand

from hub.ui_events import ERROR_RETENTION, PAGE_RETENTION, prune


class Command(BaseCommand):
    help = "Delete ui_event page events older than 90 days and errors older than 180 days."

    def handle(self, *args, **options):
        deleted = prune()
        if deleted < 0:
            self.stdout.write("Skipped: another worker is pruning right now.")
        else:
            self.stdout.write(
                f"Deleted {deleted} rows (page events over {PAGE_RETENTION.days} days, "
                f"errors over {ERROR_RETENTION.days} days)."
            )
