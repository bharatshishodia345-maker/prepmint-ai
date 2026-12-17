from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from quiz.models import Document


class Command(BaseCommand):
    help = (
        "Delete un-enrolled public user Document records older than 30 days "
        "while preserving licensed college/organization course data."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=30,
            help="Age threshold in days for stale public documents (default: 30).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show how many documents would be deleted without deleting them.",
        )

    def handle(self, *args, **options):
        days = max(1, int(options["days"]))
        cutoff = timezone.now() - timedelta(days=days)

        stale_qs = (
            Document.objects.filter(created_at__lt=cutoff)
            .exclude(user__profile__organization__isnull=False)
            .exclude(user__enrolled_subjects__isnull=False)
            .exclude(user__teaching_subjects__isnull=False)
            .exclude(user__is_superuser=True)
        )

        count = stale_qs.count()
        if options["dry_run"]:
            self.stdout.write(
                self.style.WARNING(
                    f"[Dry Run] {count} stale public document(s) older than {days} days would be deleted."
                )
            )
            return

        deleted_total, _ = stale_qs.delete()
        self.stdout.write(
            self.style.SUCCESS(
                f"Deleted {count} stale public document(s) ({deleted_total} total DB rows removed)."
            )
        )
