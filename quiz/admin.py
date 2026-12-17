from django.contrib import admin

from .models import (
    AuditLog,
    BankQuestion,
    Document,
    Organization,
    Question,
    ScheduledExam,
    Subject,
    TestAttempt,
    UserProfile,
)


@admin.register(ScheduledExam)
class ScheduledExamAdmin(admin.ModelAdmin):
    list_display = ("title", "exam_pin", "subject", "organization", "duration_minutes", "strict_proctoring", "start_time", "end_time")
    list_filter = ("strict_proctoring", "organization")
    search_fields = ("title", "exam_pin", "subject__name")
    readonly_fields = ("id", "created_at")


@admin.register(Organization)
class OrganizationAdmin(admin.ModelAdmin):
    list_display = ("name", "code", "max_students", "max_faculty", "is_active", "valid_until")
    list_filter = ("is_active",)
    search_fields = ("name", "code")
    readonly_fields = ("id", "created_at")


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "action", "actor", "organization", "target_info", "ip_address")
    list_filter = ("action", "organization", "created_at")
    search_fields = ("action", "target_info", "actor__email")
    readonly_fields = ("created_at",)


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "role",
        "organization",
        "plan_tier",
        "must_change_password",
        "total_logins",
        "total_tests_taken",
        "total_questions_solved",
        "average_accuracy",
        "last_active_at",
    )
    list_filter = ("role", "plan_tier", "organization", "last_active_at")
    search_fields = ("user__email", "organization__name")
    readonly_fields = ("last_active_at",)


@admin.register(Subject)
class SubjectAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "category", "organization", "icon")
    list_filter = ("category", "organization")
    prepopulated_fields = {"slug": ("name",)}
    search_fields = ("name",)


@admin.register(BankQuestion)
class BankQuestionAdmin(admin.ModelAdmin):
    list_display = ("id", "subject", "correct_option", "created_at")
    list_filter = ("subject", "correct_option")
    search_fields = ("question_text", "subject__name")
    readonly_fields = ("question_hash", "created_at")


@admin.register(Document)
class DocumentAdmin(admin.ModelAdmin):
    list_display = ("title", "user", "status", "total_questions", "created_at")
    list_filter = ("status", "created_at")
    search_fields = ("title", "user__email")
    readonly_fields = ("id", "file_hash", "created_at")


@admin.register(Question)
class QuestionAdmin(admin.ModelAdmin):
    list_display = ("id", "document", "correct_option")
    list_filter = ("correct_option",)
    search_fields = ("question_text", "document__title")


@admin.register(TestAttempt)
class TestAttemptAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "user",
        "document",
        "subject",
        "mode",
        "score",
        "total_questions",
        "negative_marking",
        "time_taken_seconds",
        "created_at",
    )
    list_filter = ("mode", "created_at")
    search_fields = ("user__email", "document__title", "subject__name")
    readonly_fields = ("id", "created_at")
