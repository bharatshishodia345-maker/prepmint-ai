import secrets
import string
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.functions import Lower
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

OPTION_KEYS = ("A", "B", "C", "D")


def validate_mcq_options(value):
    """Ensure options is a dict with keys A, B, C, D and non-empty string values."""
    if not isinstance(value, dict):
        raise ValidationError("Options must be a JSON object mapping A, B, C, D to choice text.")
    if set(value.keys()) != set(OPTION_KEYS):
        raise ValidationError("Options must contain exactly the keys 'A', 'B', 'C', and 'D'.")
    for key in OPTION_KEYS:
        if not isinstance(value[key], str) or not value[key].strip():
            raise ValidationError(f"Option '{key}' must be a non-empty string.")


class Document(models.Model):
    """Represents a user-owned source document from which MCQs are generated."""

    class Status(models.TextChoices):
        READY = "READY", "Ready"
        FAILED = "FAILED", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="documents",
    )
    title = models.CharField(max_length=255)
    file_hash = models.CharField(max_length=64, db_index=True, blank=True)
    is_cached_clone = models.BooleanField(default=False)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.READY,
    )
    error_message = models.TextField(blank=True)
    total_questions = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"], name="idx_doc_user_created_desc"),
            models.Index(fields=["user", "file_hash"], name="idx_doc_user_file_hash"),
        ]

    def __str__(self) -> str:
        return f"{self.title} ({self.status})"


class Question(models.Model):
    """Multiple-choice question belonging to a Document."""

    class OptionChoice(models.TextChoices):
        A = "A", "A"
        B = "B", "B"
        C = "C", "C"
        D = "D", "D"

    document = models.ForeignKey(
        Document,
        on_delete=models.CASCADE,
        related_name="questions",
        db_index=True,
    )
    question_text = models.TextField()
    options = models.JSONField(validators=[validate_mcq_options])
    correct_option = models.CharField(max_length=1, choices=OptionChoice.choices)
    explanation = models.TextField(blank=True)

    class Meta:
        ordering = ["id"]

    def __str__(self) -> str:
        return f"Q({self.document_id}): {self.question_text[:50]}"


class Organization(models.Model):
    """B2B College/Institute license for multi-tenant isolation."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=200)
    code = models.SlugField(max_length=80, unique=True)
    max_students = models.IntegerField(default=500)
    max_faculty = models.IntegerField(default=20)
    is_active = models.BooleanField(default=True)
    valid_until = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return f"{self.name} ({self.code})"


class Subject(models.Model):
    """Predefined, AI-classified, or college-private Subject for the Question Bank."""

    class Category(models.TextChoices):
        SSC_GOVT = "SSC_GOVT", "SSC CGL & Govt Exams"
        BANKING = "BANKING", "Banking & Insurance"
        RAILWAY_DEFENCE = "RAILWAY_DEFENCE", "Railways & Defence"
        TECHNICAL = "TECHNICAL", "Computer Science & Tech"
        GENERAL = "GENERAL", "General Knowledge & Current Affairs"

    name = models.CharField(max_length=120, db_index=True)
    slug = models.SlugField(max_length=140, unique=True)
    category = models.CharField(
        max_length=32,
        choices=Category.choices,
        default=Category.GENERAL,
        db_index=True,
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="subjects",
    )
    assigned_faculty = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="teaching_subjects",
    )
    enrolled_students = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="enrolled_subjects",
    )
    icon = models.CharField(max_length=16, default="📚")
    description = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                Lower("name"),
                "organization",
                name="uniq_subject_lower_name_org",
            ),
            models.UniqueConstraint(
                Lower("name"),
                condition=models.Q(organization__isnull=True),
                name="uniq_public_subject_lower_name",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class BankQuestion(models.Model):
    """Platform-wide deduplicated MCQ pool grouped by Subject."""

    subject = models.ForeignKey(
        Subject,
        on_delete=models.CASCADE,
        related_name="bank_questions",
        db_index=True,
    )
    question_hash = models.CharField(max_length=64, unique=True, db_index=True)
    question_text = models.TextField()
    options = models.JSONField(validators=[validate_mcq_options])
    correct_option = models.CharField(max_length=1, choices=Question.OptionChoice.choices)
    explanation = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]

    def __str__(self) -> str:
        return f"[{self.subject.name}] {self.question_text[:50]}"


class ScheduledExam(models.Model):
    """Faculty-scheduled, PIN-gated proctored college exam."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    subject = models.ForeignKey(
        Subject,
        on_delete=models.CASCADE,
        related_name="scheduled_exams",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="scheduled_exams",
        null=True,
        blank=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_exams",
    )
    title = models.CharField(max_length=200)
    exam_pin = models.CharField(max_length=6, unique=True, db_index=True, blank=True)
    question_count = models.IntegerField(default=20)
    duration_minutes = models.IntegerField(default=30)
    negative_marking = models.FloatField(default=0.0)
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    strict_proctoring = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-start_time"]

    @staticmethod
    def _generate_unique_pin() -> str:
        alphabet = string.ascii_uppercase + string.digits
        for _ in range(25):
            pin = "".join(secrets.choice(alphabet) for _ in range(6))
            if not ScheduledExam.objects.filter(exam_pin=pin).exists():
                return pin
        return "".join(secrets.choice(alphabet) for _ in range(6))

    def save(self, *args, **kwargs):
        if not self.exam_pin:
            self.exam_pin = self._generate_unique_pin()
        else:
            self.exam_pin = self.exam_pin.strip().upper()[:6]
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.title} ({self.exam_pin})"


class TestAttempt(models.Model):
    """Records a user's quiz attempt, mode, timing, and score for a Document or Subject."""

    class Mode(models.TextChoices):
        EXAM = "exam", "Exam Mode"
        PRACTICE = "practice", "Practice Mode"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="test_attempts",
    )
    document = models.ForeignKey(
        Document,
        on_delete=models.CASCADE,
        related_name="test_attempts",
        null=True,
        blank=True,
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.CASCADE,
        related_name="test_attempts",
        null=True,
        blank=True,
    )
    scheduled_exam = models.ForeignKey(
        ScheduledExam,
        on_delete=models.SET_NULL,
        related_name="attempts",
        null=True,
        blank=True,
    )
    mode = models.CharField(
        max_length=20,
        choices=Mode.choices,
        default=Mode.EXAM,
    )
    score = models.IntegerField(default=0)
    total_questions = models.IntegerField(default=0)
    negative_marking = models.FloatField(default=0.0)
    tab_switch_count = models.IntegerField(default=0)
    time_taken_seconds = models.IntegerField(default=0)
    user_answers = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"], name="idx_attempt_user_created_desc"),
        ]

    @property
    def net_score(self) -> float:
        """Return score adjusted for negative marking on answered wrong questions."""
        if not self.negative_marking:
            return float(self.score)
        answered_count = sum(1 for val in (self.user_answers or {}).values() if val)
        wrong_count = max(0, answered_count - self.score)
        return round(self.score - (wrong_count * self.negative_marking), 2)

    def __str__(self) -> str:
        return f"Attempt {self.id} - {self.score}/{self.total_questions}"


class UserProfile(models.Model):
    """ML-ready user engagement, RBAC role, and organization telemetry profile."""

    class PlanTier(models.TextChoices):
        FREE = "FREE", "Free"
        PRO = "PRO", "Pro"
        ADMIN = "ADMIN", "Admin"

    class Role(models.TextChoices):
        SUPER_ADMIN = "SUPER_ADMIN", "Super Admin"
        FACULTY = "FACULTY", "Faculty"
        STUDENT = "STUDENT", "Student"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="profile",
    )
    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        default=Role.STUDENT,
        db_index=True,
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="members",
    )
    must_change_password = models.BooleanField(default=False)
    last_active_at = models.DateTimeField(default=timezone.now, db_index=True)
    total_logins = models.IntegerField(default=1)
    total_tests_taken = models.IntegerField(default=0)
    total_questions_solved = models.IntegerField(default=0)
    average_accuracy = models.FloatField(default=0.0)
    plan_tier = models.CharField(
        max_length=16,
        choices=PlanTier.choices,
        default=PlanTier.FREE,
    )

    def __str__(self) -> str:
        return f"Profile({self.user.email}, {self.role}, {self.plan_tier})"


class AuditLog(models.Model):
    """Immutable security and tenant provisioning audit log."""

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    action = models.CharField(max_length=120, db_index=True)
    target_info = models.CharField(max_length=255, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"[{self.created_at:%Y-%m-%d %H:%M}] {self.action} ({self.target_info})"


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def create_user_profile(sender, instance, created, **kwargs):
    """Automatically create a UserProfile whenever a new User is created."""
    if created:
        default_role = (
            UserProfile.Role.SUPER_ADMIN if instance.is_superuser else UserProfile.Role.STUDENT
        )
        UserProfile.objects.get_or_create(user=instance, defaults={"role": default_role})
