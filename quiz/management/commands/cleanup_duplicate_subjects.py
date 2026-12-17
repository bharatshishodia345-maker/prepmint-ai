from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count

from quiz.models import BankQuestion, Subject, TestAttempt


class Command(BaseCommand):
    help = (
        "Merge duplicate Subject records (same case-insensitive name + organization) "
        "and remove orphaned public subjects (organization=None) with 0 questions."
    )

    def handle(self, *args, **options):
        merged_count = 0
        deleted_empty_public = 0

        with transaction.atomic():
            groups = defaultdict(list)
            for subj in (
                Subject.objects.annotate(q_count=Count("bank_questions"))
                .order_by("-q_count", "id")
            ):
                key = (subj.name.strip().lower(), subj.organization_id)
                groups[key].append(subj)

            for _key, subj_list in groups.items():
                if len(subj_list) <= 1:
                    continue
                primary = subj_list[0]
                for dup in subj_list[1:]:
                    BankQuestion.objects.filter(subject=dup).update(subject=primary)
                    TestAttempt.objects.filter(subject=dup).update(subject=primary)
                    faculty_to_add = list(dup.assigned_faculty.all())
                    if faculty_to_add:
                        primary.assigned_faculty.add(*faculty_to_add)
                    students_to_add = list(dup.enrolled_students.all())
                    if students_to_add:
                        primary.enrolled_students.add(*students_to_add)
                    dup.delete()
                    merged_count += 1

            empty_public = (
                Subject.objects.filter(organization__isnull=True)
                .annotate(q_count=Count("bank_questions"))
                .filter(q_count=0)
            )
            deleted_empty_public = empty_public.count()
            if deleted_empty_public:
                empty_public.delete()

        self.stdout.write(
            self.style.SUCCESS(
                f"Cleanup complete: merged {merged_count} duplicate subject(s) and "
                f"deleted {deleted_empty_public} empty public subject(s)."
            )
        )
