from functools import wraps

from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from .models import AuditLog, Organization, Subject, UserProfile


def _get_client_ip(request) -> str | None:
    if request is None:
        return None
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip() or None
    return request.META.get("REMOTE_ADDR") or None


def _get_fresh_profile(user) -> UserProfile | None:
    if not user or not user.is_authenticated:
        return None
    return UserProfile.objects.select_related("organization").filter(user=user).first()


def _is_super_admin(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    profile = _get_fresh_profile(user)
    return bool(profile and profile.role == UserProfile.Role.SUPER_ADMIN)


def _is_active_faculty(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    profile = _get_fresh_profile(user)
    if profile is None or profile.role != UserProfile.Role.FACULTY:
        return False
    org = profile.organization
    if org is None or not org.is_active:
        return False
    return org.valid_until >= timezone.localdate()


def super_admin_required(view_func):
    """Allow access only to authenticated Super-Admin accounts; 403 otherwise."""

    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not _is_super_admin(request.user):
            raise PermissionDenied("Super-Admin privileges required.")
        return view_func(request, *args, **kwargs)

    return _wrapped


def faculty_required(view_func):
    """Allow access only to authenticated Faculty with an active Organization license."""

    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not (_is_active_faculty(request.user) or _is_super_admin(request.user)):
            raise PermissionDenied("Active Faculty license required.")
        return view_func(request, *args, **kwargs)

    return _wrapped


class SuperAdminRequiredMixin(LoginRequiredMixin):
    """Class-based view mixin restricting access to Super-Admin users."""

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not _is_super_admin(request.user):
            raise PermissionDenied("Super-Admin privileges required.")
        return super().dispatch(request, *args, **kwargs)


class FacultyRequiredMixin(LoginRequiredMixin):
    """Class-based view mixin restricting access to active Faculty or Super-Admin users."""

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not (_is_active_faculty(request.user) or _is_super_admin(request.user)):
            raise PermissionDenied("Active Faculty license required.")
        return super().dispatch(request, *args, **kwargs)


def get_faculty_subject_or_404(user, **lookup) -> Subject:
    """
    Enforce strict multi-tenant isolation for Faculty subject management.

    A Faculty member can ONLY access subjects where:
      - `user in subject.assigned_faculty.all()`
      - `subject.organization == user.profile.organization`
    Raises Http404 on any cross-tenant or unassigned access attempt.
    """
    if not user or not user.is_authenticated:
        raise Http404("Subject not found.")

    profile = _get_fresh_profile(user)
    org = getattr(profile, "organization", None)
    if profile is None or org is None or not org.is_active:
        raise Http404("Subject not found.")

    return get_object_or_404(
        Subject,
        organization=org,
        assigned_faculty=user,
        **lookup,
    )


def log_audit_event(
    actor,
    action: str,
    target_info: str = "",
    *,
    organization: Organization | None = None,
    request=None,
) -> AuditLog:
    """Persist an immutable AuditLog entry for security and tenant provisioning events."""
    return AuditLog.objects.create(
        actor=actor if getattr(actor, "is_authenticated", False) or getattr(actor, "pk", None) else None,
        organization=organization,
        action=action[:120],
        target_info=target_info[:255],
        ip_address=_get_client_ip(request),
    )


def grant_organization_license(
    actor,
    *,
    name: str,
    code: str,
    valid_until,
    max_students: int = 500,
    max_faculty: int = 20,
    is_active: bool = True,
    request=None,
) -> Organization:
    """Create or update a college Organization license and record it in AuditLog."""
    with transaction.atomic():
        org, created = Organization.objects.update_or_create(
            code=code,
            defaults={
                "name": name,
                "valid_until": valid_until,
                "max_students": max_students,
                "max_faculty": max_faculty,
                "is_active": is_active,
            },
        )
        action = "LICENSE_GRANTED" if created else "LICENSE_UPDATED"
        log_audit_event(
            actor,
            action,
            f"org={org.code} valid_until={org.valid_until} max_students={org.max_students}",
            organization=org,
            request=request,
        )
    return org


def provision_faculty_user(
    actor,
    organization: Organization,
    faculty_user,
    *,
    must_change_password: bool = True,
    request=None,
) -> UserProfile:
    """Assign a user as FACULTY within `organization` (respecting max_faculty) and log to AuditLog."""
    with transaction.atomic():
        current_faculty = UserProfile.objects.filter(
            organization=organization,
            role=UserProfile.Role.FACULTY,
        ).exclude(user=faculty_user).count()
        if current_faculty >= organization.max_faculty:
            raise ValidationError(
                f"Faculty license limit reached ({organization.max_faculty}) for {organization.name}."
            )

        profile, _ = UserProfile.objects.get_or_create(user=faculty_user)
        profile.role = UserProfile.Role.FACULTY
        profile.organization = organization
        profile.must_change_password = must_change_password
        profile.save(update_fields=["role", "organization", "must_change_password"])
        faculty_user._state.fields_cache["profile"] = profile

        log_audit_event(
            actor,
            "FACULTY_PROVISIONED",
            f"faculty={faculty_user.email} org={organization.code}",
            organization=organization,
            request=request,
        )
    return profile


def enroll_students_in_subject(
    actor,
    subject: Subject,
    students: list,
    *,
    request=None,
) -> int:
    """Batch-enroll students into a college Subject (respecting max_students) and log to AuditLog."""
    org = subject.organization
    if org is None:
        raise ValidationError("Batch student enrollment requires an organization-scoped Subject.")

    with transaction.atomic():
        student_ids = [s.pk for s in students]
        existing_org_students = UserProfile.objects.filter(
            organization=org,
            role=UserProfile.Role.STUDENT,
        ).exclude(user_id__in=student_ids).count()

        if existing_org_students + len(student_ids) > org.max_students:
            raise ValidationError(
                f"Student license limit exceeded ({org.max_students}) for {org.name}."
            )

        for student in students:
            profile, _ = UserProfile.objects.get_or_create(user=student)
            profile.role = UserProfile.Role.STUDENT
            profile.organization = org
            profile.save(update_fields=["role", "organization"])
            student._state.fields_cache["profile"] = profile

        subject.enrolled_students.add(*students)

        log_audit_event(
            actor,
            "STUDENT_BATCH_ENROLLED",
            f"subject={subject.slug} count={len(students)} org={org.code}",
            organization=org,
            request=request,
        )
    return len(students)
