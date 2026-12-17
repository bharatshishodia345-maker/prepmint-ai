import csv
import json
import re
import secrets
from datetime import date, datetime, timedelta
from pathlib import Path

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Count, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django.views.generic import DetailView
from django_ratelimit.decorators import ratelimit

from .forms import TestConfigureForm
from .mixins import OwnerRequiredMixin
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
    validate_mcq_options,
)
from .permissions import (
    enroll_students_in_subject,
    faculty_required,
    get_faculty_subject_or_404,
    grant_organization_license,
    log_audit_event,
    provision_faculty_user,
    super_admin_required,
)
from .services.grader import (
    get_all_review_items,
    grade_attempt,
    grade_subject_attempt,
    select_question_ids,
)
from .services.pdf_extractor import (
    ADMIN_MAX_PDF_PAGES,
    ADMIN_MAX_PDF_SIZE_BYTES,
    DAILY_AI_UPLOAD_LIMIT,
    FACULTY_MAX_PDF_PAGES,
    FACULTY_MAX_PDF_SIZE_BYTES,
    MAX_PDF_PAGES,
    MAX_PDF_SIZE_BYTES,
    PDFExtractionError,
    clone_document_from_cache,
    enforce_subject_question_cap,
    extract_mcqs_from_pdf,
    extract_mcqs_to_subject_bank,
    find_global_cached_document,
    normalize_question_hash,
    user_daily_ai_extractions_count,
)
from .services.tutor import VALID_TUTOR_MODES, TutorServiceError, get_or_generate_explanation
from .validators import PDFValidationError, validate_uploaded_pdf


def landing_view(request):
    """Public landing page at '/'. Never redirects to login."""
    govt_subjects = list(
        Subject.objects.filter(category__in=[Subject.Category.SSC_GOVT, Subject.Category.BANKING])
        .annotate(question_count=Count("bank_questions"))
        .order_by("-question_count", "name")[:3]
    )
    tech_subjects = list(
        Subject.objects.filter(category=Subject.Category.TECHNICAL)
        .annotate(question_count=Count("bank_questions"))
        .order_by("-question_count", "name")[:3]
    )
    popular_subjects = govt_subjects + tech_subjects
    if not popular_subjects:
        popular_subjects = list(
            Subject.objects.annotate(question_count=Count("bank_questions"))
            .order_by("-question_count", "name")[:6]
        )
    return render(request, "quiz/landing.html", {"popular_subjects": popular_subjects})


def _serialize_document(doc: Document) -> dict:
    return {
        "id": str(doc.pk),
        "title": doc.title,
        "status": doc.status,
        "error_message": doc.error_message,
        "total_questions": doc.total_questions,
        "created_at": doc.created_at.strftime("%b %d, %Y"),
        "detail_url": reverse("document_detail", kwargs={"pk": doc.pk}),
        "status_url": reverse("document_status", kwargs={"pk": doc.pk}),
        "configure_url": reverse("configure_test", kwargs={"doc_id": doc.pk}),
        "quick_start_url": reverse("quick_start_test", kwargs={"doc_id": doc.pk}),
        "delete_url": reverse("delete_document", kwargs={"doc_id": doc.pk}),
    }


def _handle_synchronous_upload(request):
    """
    Validate PDF, check own/global SHA-256 cache (0ms clone, 0 API calls),
    enforce per-user daily AI extraction limit (3/day), and extract synchronously.
    Returns `(document, existing_redirect_url, error_msg, status_code)`.
    """
    uploaded = request.FILES.get("pdf_file")
    is_admin = bool(getattr(request.user, "is_superuser", False))
    try:
        validated = validate_uploaded_pdf(uploaded, is_superuser=is_admin)
    except PDFValidationError as exc:
        return None, None, str(exc), 400

    title = (request.POST.get("title") or Path(uploaded.name).stem or "Untitled PDF")[:255]

    own_existing = (
        Document.objects.filter(
            user=request.user,
            file_hash=validated.file_hash,
            status=Document.Status.READY,
        )
        .order_by("-created_at")
        .first()
    )
    if own_existing is not None:
        validated.temp_path.unlink(missing_ok=True)
        return own_existing, reverse("configure_test", kwargs={"doc_id": own_existing.pk}), None, 200

    global_cached = find_global_cached_document(validated.file_hash)
    if global_cached is not None:
        validated.temp_path.unlink(missing_ok=True)
        cloned_doc = clone_document_from_cache(global_cached, request.user, title)
        return cloned_doc, reverse("configure_test", kwargs={"doc_id": cloned_doc.pk}), None, 200

    if not is_admin and user_daily_ai_extractions_count(request.user) >= DAILY_AI_UPLOAD_LIMIT:
        validated.temp_path.unlink(missing_ok=True)
        return (
            None,
            None,
            f"Daily limit reached: you can run up to {DAILY_AI_UPLOAD_LIMIT} new AI PDF extractions per day. "
            "Cached PDFs and Subject Bank tests remain unlimited.",
            429,
        )

    document = Document.objects.create(
        user=request.user,
        title=title,
        file_hash=validated.file_hash,
        is_cached_clone=False,
        status=Document.Status.READY,
    )

    try:
        extract_mcqs_from_pdf(
            document,
            validated.temp_path,
            max_size_bytes=ADMIN_MAX_PDF_SIZE_BYTES if is_admin else MAX_PDF_SIZE_BYTES,
            max_pages=ADMIN_MAX_PDF_PAGES if is_admin else MAX_PDF_PAGES,
        )
    except PDFExtractionError as exc:
        document.refresh_from_db()
        return document, None, str(exc), 201

    document.refresh_from_db()
    return document, None, None, 201


@login_required
@csrf_protect
@require_http_methods(["GET", "POST"])
def dashboard_view(request):
    """Authenticated workspace + synchronous PDF upload handler."""
    if request.method == "POST":
        doc, existing_url, err, _status = _handle_synchronous_upload(request)
        if existing_url:
            messages.info(request, "Loaded instantly from PDF cache. Ready to configure test!")
            return redirect(existing_url)
        if doc is not None and doc.status == Document.Status.READY:
            messages.success(request, f"Extracted {doc.total_questions} questions from '{doc.title}'.")
            return redirect("configure_test", doc_id=doc.pk)
        messages.error(request, err or "PDF extraction failed.")
        return redirect("dashboard")

    user_docs = list(Document.objects.filter(user=request.user))
    all_attempts = TestAttempt.objects.filter(user=request.user).select_related("document", "subject")
    total_attempts = all_attempts.count()

    total_score = sum(a.score for a in all_attempts)
    total_possible = sum(a.total_questions for a in all_attempts)
    avg_accuracy = round((total_score / total_possible) * 100, 1) if total_possible else 0.0

    daily_used = user_daily_ai_extractions_count(request.user)

    profile = UserProfile.objects.select_related("organization").filter(user=request.user).first()
    org = getattr(profile, "organization", None)
    college_org = (
        org
        if (org is not None and org.is_active and org.valid_until >= timezone.localdate())
        else None
    )
    college_courses = []
    if college_org is not None:
        enrolled_subjects = (
            Subject.objects.filter(organization=college_org, enrolled_students=request.user)
            .prefetch_related("assigned_faculty", "bank_questions")
            .order_by("name")
        )
        for subj in enrolled_subjects:
            faculty_list = [f.full_name or f.email for f in subj.assigned_faculty.all()]
            subj_attempts = [a for a in all_attempts if a.subject_id == subj.id and a.total_questions > 0]
            best_acc = max(
                (round((a.score / a.total_questions) * 100, 1) for a in subj_attempts),
                default=0.0,
            )
            college_courses.append(
                {
                    "subject": subj,
                    "faculty_names": ", ".join(faculty_list) if faculty_list else "College Faculty",
                    "question_count": subj.bank_questions.count(),
                    "best_accuracy": best_acc,
                }
            )

    return render(
        request,
        "quiz/dashboard.html",
        {
            "documents": user_docs,
            "documents_json": [_serialize_document(doc) for doc in user_docs],
            "attempts": all_attempts[:3],
            "total_pdfs": len(user_docs),
            "total_attempts": total_attempts,
            "avg_accuracy": avg_accuracy,
            "daily_used": daily_used,
            "daily_limit": DAILY_AI_UPLOAD_LIMIT,
            "daily_remaining": max(0, DAILY_AI_UPLOAD_LIMIT - daily_used),
            "college_org": college_org,
            "college_courses": college_courses,
        },
    )


@login_required
@csrf_protect
@require_POST
@ratelimit(key="user", rate="5/h", method="POST", block=True)
@ratelimit(key="ip", rate="10/h", method="POST", block=True)
def upload_pdf_view(request):
    """AJAX/XHR synchronous PDF upload endpoint with global cache & daily quota."""
    doc, existing_url, err, status_code = _handle_synchronous_upload(request)
    if doc is None:
        return JsonResponse({"error": err or "Invalid PDF upload."}, status=status_code)

    if existing_url:
        return JsonResponse(
            {
                "duplicate": True,
                "id": str(doc.pk),
                "redirect_url": existing_url,
            },
            status=200,
        )

    payload = _serialize_document(doc)
    payload["redirect_url"] = (
        reverse("configure_test", kwargs={"doc_id": doc.pk})
        if doc.status == Document.Status.READY
        else ""
    )
    return JsonResponse(payload, status=201)


@login_required
@require_GET
def document_status_view(request, pk):
    """Return JSON status for a user-owned Document; 404 otherwise."""
    document = get_object_or_404(Document, id=pk, user=request.user)
    return JsonResponse(
        {
            "id": str(document.pk),
            "status": document.status,
            "error_message": document.error_message,
            "total_questions": document.total_questions,
        }
    )


class DocumentDetailView(OwnerRequiredMixin, DetailView):
    """Displays a Document only if it belongs to the authenticated user (404 otherwise)."""

    model = Document
    template_name = "quiz/document_detail.html"
    context_object_name = "document"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["questions"] = self.object.questions.all()
        context["attempts"] = self.object.test_attempts.filter(user=self.request.user)
        return context


@login_required
@csrf_protect
@require_POST
def delete_document_view(request, doc_id):
    """POST-only delete with strict ownership check (404 if unauthorized)."""
    document = get_object_or_404(Document, id=doc_id, user=request.user)
    title = document.title
    document.delete()
    messages.info(request, f"Deleted '{title}'.")
    return redirect("dashboard")


@login_required
@csrf_protect
@require_POST
def quick_start_test_view(request, doc_id):
    """One-click launch of a 10-question shuffled Exam Mode test."""
    document = get_object_or_404(Document, id=doc_id, user=request.user)
    if document.status != Document.Status.READY or not document.questions.exists():
        messages.warning(request, "This document is not ready for testing yet.")
        return redirect("dashboard")

    all_ids = list(document.questions.values_list("id", flat=True))
    selected_ids = select_question_ids(all_ids, count=10, shuffle=True)
    request.session[f"quiz_selected_{document.pk}"] = {
        "question_ids": selected_ids,
        "mode": "exam",
    }
    return redirect("start_test", doc_id=document.pk)


@login_required
@csrf_protect
@require_http_methods(["GET", "POST"])
def configure_test_view(request, doc_id):
    """Configure question count, test mode, and shuffle using O(K) Fisher-Yates."""
    document = get_object_or_404(Document, id=doc_id, user=request.user)
    available_count = document.questions.count()

    if document.status != Document.Status.READY or available_count == 0:
        messages.warning(request, "This document is not ready for testing yet.")
        return redirect("dashboard")

    form = TestConfigureForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        raw_count = form.cleaned_data["question_count"]
        count = None if raw_count == "all" else int(raw_count)
        shuffle = form.cleaned_data["shuffle"]
        test_mode = form.cleaned_data["test_mode"]
        negative_marking = form.cleaned_data.get("negative_marking", 0.0)

        all_ids = list(document.questions.values_list("id", flat=True))
        selected_ids = select_question_ids(all_ids, count=count, shuffle=shuffle)
        request.session[f"quiz_selected_{document.pk}"] = {
            "question_ids": selected_ids,
            "mode": test_mode,
            "negative_marking": negative_marking,
        }
        return redirect("start_test", doc_id=document.pk)

    return render(
        request,
        "quiz/configure_test.html",
        {
            "document": document,
            "entity_title": document.title,
            "cancel_url": reverse("dashboard"),
            "is_subject_test": False,
            "form": form,
            "available_count": available_count,
        },
    )


@login_required
@require_GET
def start_test_view(request, doc_id):
    """
    Test arena page (`/document/<uuid:doc_id>/start/`).
    Selects K questions in O(K) via Fisher-Yates (never ORDER BY RANDOM())
    and passes clean JSON to `test_player.html` for O(1) client-side navigation.
    """
    document = get_object_or_404(Document, id=doc_id, user=request.user)
    session_key = f"quiz_selected_{document.pk}"
    session_cfg = request.session.get(session_key)

    if isinstance(session_cfg, dict):
        selected_ids = session_cfg.get("question_ids") or []
        test_mode = session_cfg.get("mode", "exam")
        negative_marking = float(session_cfg.get("negative_marking", 0.0) or 0.0)
    elif isinstance(session_cfg, list):
        selected_ids = session_cfg
        test_mode = "exam"
        negative_marking = 0.0
    else:
        all_ids = list(document.questions.values_list("id", flat=True))
        selected_ids = select_question_ids(all_ids, count=None, shuffle=False)
        test_mode = "exam"
        negative_marking = 0.0
        request.session[session_key] = {
            "question_ids": selected_ids,
            "mode": test_mode,
            "negative_marking": negative_marking,
        }

    questions_map = Question.objects.in_bulk(selected_ids)
    questions = [questions_map[qid] for qid in selected_ids if qid in questions_map]

    if document.status != Document.Status.READY or not questions:
        messages.warning(request, "This document is not ready for testing yet.")
        return redirect("dashboard")

    questions_payload = [
        {
            "id": q.id,
            "question_text": q.question_text,
            "options": q.options,
            **({"correct_option": q.correct_option} if test_mode == "practice" else {}),
        }
        for q in questions
    ]
    return render(
        request,
        "quiz/test_player.html",
        {
            "document": document,
            "arena_title": document.title,
            "submit_url": reverse("submit_test", kwargs={"doc_id": document.pk}),
            "question_source": "document",
            "questions": questions,
            "questions_json": questions_payload,
            "test_mode": test_mode,
            "negative_marking": negative_marking,
            "duration_seconds": len(questions) * 60,
        },
    )


@login_required
@csrf_protect
@require_POST
def submit_test_view(request, doc_id):
    """
    POST grading endpoint (`/document/<uuid:doc_id>/submit/`).
    Evaluates answers in O(N) using a Hash Map `{q_id: correct_option}`,
    persists `TestAttempt`, and redirects to `/attempt/<uuid:attempt_id>/result/`.
    """
    document = get_object_or_404(Document, id=doc_id, user=request.user)
    session_key = f"quiz_selected_{document.pk}"
    session_cfg = request.session.pop(session_key, None)

    if isinstance(session_cfg, dict):
        question_ids = session_cfg.get("question_ids") or None
        test_mode = session_cfg.get("mode", "exam")
        negative_marking = float(session_cfg.get("negative_marking", 0.0) or 0.0)
    elif isinstance(session_cfg, list):
        question_ids = session_cfg or None
        test_mode = "exam"
        negative_marking = 0.0
    else:
        question_ids = None
        test_mode = "exam"
        negative_marking = 0.0

    submitted_answers: dict[str, str] = {}
    raw_json = request.POST.get("answers_json")
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                submitted_answers = {str(k): str(v) for k, v in parsed.items()}
        except json.JSONDecodeError:
            submitted_answers = {}
    else:
        for key, val in request.POST.items():
            if key.startswith("question_"):
                qid = key.removeprefix("question_")
                if qid.isdigit() and val:
                    submitted_answers[qid] = val

    raw_time = request.POST.get("time_taken_seconds", "0")
    time_taken = int(raw_time) if str(raw_time).isdigit() else 0

    result = grade_attempt(
        document=document,
        user=request.user,
        submitted_answers=submitted_answers,
        question_ids=question_ids,
        mode=test_mode,
        time_taken_seconds=time_taken,
        negative_marking=negative_marking,
    )
    return redirect("attempt_result", attempt_id=result.attempt.pk)


@login_required
@require_GET
def attempt_result_view(request, attempt_id):
    """Detailed result & mistake review page (`/attempt/<uuid:attempt_id>/result/`)."""
    attempt = get_object_or_404(
        TestAttempt.objects.select_related("document", "subject"),
        id=attempt_id,
        user=request.user,
    )
    total = attempt.total_questions
    accuracy_percent = round((attempt.score / total) * 100, 1) if total else 0.0
    if attempt.time_taken_seconds > 0:
        mins, secs = divmod(attempt.time_taken_seconds, 60)
        time_taken_display = f"{mins}m {secs}s"
    else:
        time_taken_display = "—"

    all_items = get_all_review_items(attempt)
    incorrect_items = [item for item in all_items if not item["is_correct"]]
    correct_count = attempt.score
    answered_count = sum(1 for val in (attempt.user_answers or {}).values() if val)
    wrong_count = max(0, answered_count - correct_count)
    skipped_count = max(0, total - answered_count)
    negative_deducted = round(wrong_count * (attempt.negative_marking or 0.0), 2)
    net_score = int(attempt.net_score) if float(attempt.net_score).is_integer() else attempt.net_score
    question_source = "bank" if attempt.subject_id and not attempt.document_id else "document"
    retake_url = (
        reverse("configure_subject_test", kwargs={"slug": attempt.subject.slug})
        if attempt.subject_id and not attempt.document_id
        else reverse("configure_test", kwargs={"doc_id": attempt.document_id})
    )
    attempt_title = attempt.subject.name if attempt.subject_id and not attempt.document_id else attempt.document.title

    return render(
        request,
        "quiz/result_review.html",
        {
            "attempt": attempt,
            "attempt_title": attempt_title,
            "retake_url": retake_url,
            "question_source": question_source,
            "accuracy_percent": accuracy_percent,
            "time_taken_display": time_taken_display,
            "correct_count": correct_count,
            "wrong_count": wrong_count,
            "skipped_count": skipped_count,
            "negative_deducted": negative_deducted,
            "net_score": net_score,
            "all_items": all_items,
            "incorrect_items": incorrect_items,
        },
    )


# ---------------------------------------------------------------------------
# Subject-Wise Question Bank Views
# ---------------------------------------------------------------------------


@login_required
@require_GET
def subjects_list_view(request):
    """List ONLY public Subject cards (organization=None) with >= 1 question."""
    subjects = (
        Subject.objects.filter(organization__isnull=True)
        .annotate(question_count=Count("bank_questions"))
        .filter(question_count__gt=0)
        .order_by("-question_count", "name")
    )
    return render(request, "quiz/subjects.html", {"subjects": subjects})


@login_required
@csrf_protect
@require_http_methods(["GET", "POST"])
def configure_subject_test_view(request, slug):
    """Configure a Subject Bank test (5, 10, 15, 25, All; Exam/Practice; Shuffle)."""
    subject = get_object_or_404(Subject, slug=slug)
    available_count = subject.bank_questions.count()

    if available_count == 0:
        messages.warning(request, "This subject has no questions yet.")
        return redirect("subjects_list")

    form = TestConfigureForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        raw_count = form.cleaned_data["question_count"]
        count = None if raw_count == "all" else int(raw_count)
        shuffle = form.cleaned_data["shuffle"]
        test_mode = form.cleaned_data["test_mode"]
        negative_marking = form.cleaned_data.get("negative_marking", 0.0)

        all_ids = list(subject.bank_questions.values_list("id", flat=True))
        selected_ids = select_question_ids(all_ids, count=count, shuffle=shuffle)
        request.session[f"subject_selected_{subject.slug}"] = {
            "question_ids": selected_ids,
            "mode": test_mode,
            "negative_marking": negative_marking,
        }
        return redirect("start_subject_test", slug=subject.slug)

    return render(
        request,
        "quiz/configure_test.html",
        {
            "subject": subject,
            "entity_title": f"{subject.icon} {subject.name}",
            "cancel_url": reverse("subjects_list"),
            "is_subject_test": True,
            "form": form,
            "available_count": available_count,
        },
    )


@login_required
@require_GET
def start_subject_test_view(request, slug):
    """Launch `test_player.html` with O(K) Fisher-Yates selected BankQuestions."""
    subject = get_object_or_404(Subject, slug=slug)
    session_key = f"subject_selected_{subject.slug}"
    session_cfg = request.session.get(session_key)

    if isinstance(session_cfg, dict):
        selected_ids = session_cfg.get("question_ids") or []
        test_mode = session_cfg.get("mode", "exam")
        negative_marking = float(session_cfg.get("negative_marking", 0.0) or 0.0)
        scheduled_exam_id = session_cfg.get("scheduled_exam_id")
        duration_seconds = int(session_cfg.get("duration_seconds") or 0)
        strict_proctoring = bool(session_cfg.get("strict_proctoring", False))
        arena_title = session_cfg.get("arena_title") or f"{subject.icon} {subject.name}"
    else:
        all_ids = list(subject.bank_questions.values_list("id", flat=True))
        selected_ids = select_question_ids(all_ids, count=None, shuffle=False)
        test_mode = "exam"
        negative_marking = 0.0
        scheduled_exam_id = None
        duration_seconds = 0
        strict_proctoring = False
        arena_title = f"{subject.icon} {subject.name}"
        request.session[session_key] = {
            "question_ids": selected_ids,
            "mode": test_mode,
            "negative_marking": negative_marking,
        }

    questions_map = BankQuestion.objects.in_bulk(selected_ids)
    questions = [questions_map[qid] for qid in selected_ids if qid in questions_map]
    if not questions:
        messages.warning(request, "No questions available for this subject.")
        return redirect("subjects_list")

    questions_payload = [
        {
            "id": q.id,
            "question_text": q.question_text,
            "options": q.options,
            **({"correct_option": q.correct_option} if test_mode == "practice" else {}),
        }
        for q in questions
    ]
    return render(
        request,
        "quiz/test_player.html",
        {
            "subject": subject,
            "arena_title": arena_title,
            "submit_url": reverse("submit_subject_test", kwargs={"slug": subject.slug}),
            "question_source": "bank",
            "questions": questions,
            "questions_json": questions_payload,
            "test_mode": test_mode,
            "negative_marking": negative_marking,
            "strict_proctoring": strict_proctoring,
            "duration_seconds": duration_seconds or len(questions) * 60,
        },
    )


@login_required
@csrf_protect
@require_POST
def submit_subject_test_view(request, slug):
    """Grade a Subject Bank test in O(N) time and redirect to attempt_result."""
    subject = get_object_or_404(Subject, slug=slug)
    session_key = f"subject_selected_{subject.slug}"
    session_cfg = request.session.pop(session_key, None)

    if isinstance(session_cfg, dict):
        question_ids = session_cfg.get("question_ids") or None
        test_mode = session_cfg.get("mode", "exam")
        negative_marking = float(session_cfg.get("negative_marking", 0.0) or 0.0)
        scheduled_exam_id = session_cfg.get("scheduled_exam_id")
    else:
        question_ids = None
        test_mode = "exam"
        negative_marking = 0.0
        scheduled_exam_id = None

    scheduled_exam = None
    if scheduled_exam_id:
        scheduled_exam = ScheduledExam.objects.filter(pk=scheduled_exam_id, subject=subject).first()

    submitted_answers: dict[str, str] = {}
    raw_json = request.POST.get("answers_json")
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                submitted_answers = {str(k): str(v) for k, v in parsed.items()}
        except json.JSONDecodeError:
            submitted_answers = {}

    raw_time = request.POST.get("time_taken_seconds", "0")
    time_taken = int(raw_time) if str(raw_time).isdigit() else 0

    raw_tabs = request.POST.get("tab_switch_count", "0")
    tab_switch_count = int(raw_tabs) if str(raw_tabs).isdigit() else 0

    result = grade_subject_attempt(
        subject=subject,
        user=request.user,
        submitted_answers=submitted_answers,
        question_ids=question_ids,
        mode=test_mode,
        time_taken_seconds=time_taken,
        negative_marking=negative_marking,
        scheduled_exam=scheduled_exam,
        tab_switch_count=tab_switch_count,
    )
    return redirect("attempt_result", attempt_id=result.attempt.pk)


@login_required
@csrf_protect
@require_POST
@ratelimit(key="user", rate="30/h", method="POST", block=True)
def explain_question_api(request):
    """AI Study Tutor endpoint (`POST /api/explain-question/`)."""
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    question_id = payload.get("question_id")
    if not isinstance(question_id, int) and not (isinstance(question_id, str) and question_id.isdigit()):
        return JsonResponse({"error": "Valid integer 'question_id' is required."}, status=400)

    mode = str(payload.get("mode") or "explain").strip().lower()
    if mode not in VALID_TUTOR_MODES:
        return JsonResponse({"error": "Invalid 'mode'. Must be explain, trick, or concept."}, status=400)

    user_query = str(payload.get("user_query") or "").strip()
    source = str(payload.get("source") or "document").strip().lower()

    if source == "bank":
        question = get_object_or_404(BankQuestion, pk=int(question_id))
    else:
        question = get_object_or_404(
            Question.objects.select_related("document"),
            pk=int(question_id),
            document__user=request.user,
        )

    try:
        explanation, cached = get_or_generate_explanation(
            question=question,
            user=request.user,
            mode=mode,
            user_query=user_query,
        )
    except TutorServiceError as exc:
        return JsonResponse({"error": str(exc)}, status=502)

    return JsonResponse(
        {
            "question_id": question.id,
            "mode": mode,
            "explanation": explanation,
            "cached": cached,
        }
    )


# ---------------------------------------------------------------------------
# Super-Admin Control Center (/founder-hub/)
# ---------------------------------------------------------------------------


def _compute_engagement_segment(last_active_at, total_tests: int, now):
    """Return `(badge_text, label_key, badge_css)` for ML user segmentation."""
    if last_active_at >= now - timedelta(days=3) and total_tests >= 3:
        return "🟢 Power User", "power_user", "border-emerald-200 bg-emerald-50 text-[#047857]"
    if last_active_at >= now - timedelta(days=7):
        return "🟡 Regular", "regular", "border-amber-200 bg-amber-50 text-amber-800"
    return "🔴 Churn Risk", "churn_risk", "border-red-200 bg-red-50 text-red-700"


@user_passes_test(lambda u: u.is_superuser)
@require_GET
def founder_hub_view(request):
    """Super-Admin Control Center with ML telemetry, user segmentation, and 200MB bulk upload."""
    now = timezone.now()
    user_model = get_user_model()
    users_qs = user_model.objects.select_related("profile").order_by("-date_joined")

    user_rows = []
    active_24h = 0
    active_7d = 0
    churn_risk_count = 0

    for u in users_qs:
        profile = getattr(u, "profile", None)
        last_active = profile.last_active_at if profile else u.date_joined
        total_tests = profile.total_tests_taken if profile else 0
        avg_accuracy = profile.average_accuracy if profile else 0.0
        plan_tier = profile.plan_tier if profile else UserProfile.PlanTier.FREE

        if last_active >= now - timedelta(hours=24):
            active_24h += 1
        if last_active >= now - timedelta(days=7):
            active_7d += 1
        else:
            churn_risk_count += 1

        badge_text, _label_key, badge_css = _compute_engagement_segment(last_active, total_tests, now)
        user_rows.append(
            {
                "id": u.id,
                "email": u.email,
                "date_joined": u.date_joined,
                "last_active_at": last_active,
                "total_tests": total_tests,
                "avg_accuracy": round(avg_accuracy, 1),
                "plan_tier": plan_tier,
                "badge_text": badge_text,
                "badge_css": badge_css,
            }
        )

    govt_categories = [
        Subject.Category.SSC_GOVT,
        Subject.Category.BANKING,
        Subject.Category.RAILWAY_DEFENCE,
    ]
    total_bank_questions = BankQuestion.objects.count()
    govt_bank_questions = BankQuestion.objects.filter(subject__category__in=govt_categories).count()
    tech_bank_questions = BankQuestion.objects.filter(subject__category=Subject.Category.TECHNICAL).count()

    subjects = Subject.objects.annotate(question_count=Count("bank_questions")).order_by("category", "name")
    organizations = (
        Organization.objects.annotate(
            student_count=Count(
                "members",
                filter=Q(members__role=UserProfile.Role.STUDENT),
                distinct=True,
            ),
            faculty_count=Count(
                "members",
                filter=Q(members__role=UserProfile.Role.FACULTY),
                distinct=True,
            ),
        )
        .order_by("-created_at")
    )

    faculty_profiles = (
        UserProfile.objects.filter(role=UserProfile.Role.FACULTY)
        .select_related("user", "organization")
        .prefetch_related(
            "user__teaching_subjects",
            "user__teaching_subjects__bank_questions",
            "user__teaching_subjects__enrolled_students",
        )
        .order_by("user__email")
    )
    faculty_rows = []
    for fp in faculty_profiles:
        assigned = list(fp.user.teaching_subjects.all())
        total_mcqs = sum(s.bank_questions.count() for s in assigned)
        student_ids = set()
        for s in assigned:
            student_ids.update(s.enrolled_students.values_list("id", flat=True))
        faculty_rows.append(
            {
                "email": fp.user.email,
                "full_name": fp.user.full_name or "—",
                "organization_name": fp.organization.name if fp.organization else "Unassigned",
                "assigned_subjects": [s.name for s in assigned],
                "total_mcqs": total_mcqs,
                "enrolled_students_count": len(student_ids),
                "last_active_at": fp.last_active_at,
            }
        )

    provisioned_faculty_creds = request.session.pop("provisioned_faculty_creds", None)
    audit_logs = AuditLog.objects.select_related("actor", "organization").order_by("-created_at")[:15]

    return render(
        request,
        "quiz/founder_hub.html",
        {
            "total_users": len(user_rows),
            "active_24h": active_24h,
            "active_7d": active_7d,
            "churn_risk_count": churn_risk_count,
            "total_bank_questions": total_bank_questions,
            "govt_bank_questions": govt_bank_questions,
            "tech_bank_questions": tech_bank_questions,
            "user_rows": user_rows,
            "subjects": subjects,
            "organizations": organizations,
            "faculty_rows": faculty_rows,
            "provisioned_faculty_creds": provisioned_faculty_creds,
            "audit_logs": audit_logs,
            "categories": Subject.Category.choices,
        },
    )


@user_passes_test(lambda u: u.is_superuser)
@csrf_protect
@require_POST
def founder_bulk_upload_view(request):
    """Super-Admin 200MB / 200-page PDF-to-Subject Bank bulk uploader."""
    uploaded = request.FILES.get("pdf_file")
    try:
        validated = validate_uploaded_pdf(uploaded, is_superuser=True)
    except PDFValidationError as exc:
        messages.error(request, str(exc))
        return redirect("founder_hub")

    new_subject_name = (request.POST.get("new_subject_name") or "").strip()
    subject_id = (request.POST.get("subject_id") or "").strip()
    category = (request.POST.get("category") or Subject.Category.GENERAL).strip()
    valid_categories = {choice[0] for choice in Subject.Category.choices}
    if category not in valid_categories:
        category = Subject.Category.GENERAL

    if new_subject_name:
        subject = Subject.objects.filter(
            name__iexact=new_subject_name[:120], organization__isnull=True
        ).first()
        if subject is None:
            subj_slug = slugify(new_subject_name)[:140] or "custom-subject"
            subject, _ = Subject.objects.get_or_create(
                slug=subj_slug,
                defaults={
                    "name": new_subject_name[:120],
                    "category": category,
                    "icon": "📘",
                    "description": f"Curated {new_subject_name[:100]} question bank.",
                },
            )
    elif subject_id.isdigit():
        subject = get_object_or_404(Subject, pk=int(subject_id))
    else:
        validated.temp_path.unlink(missing_ok=True)
        messages.error(request, "Please select an existing Subject or enter a new Subject Name.")
        return redirect("founder_hub")

    try:
        added_count, extracted_count = extract_mcqs_to_subject_bank(subject, validated.temp_path)
    except PDFExtractionError as exc:
        messages.error(request, str(exc))
        return redirect("founder_hub")

    messages.success(
        request,
        f"Bulk upload complete for '{subject.name}': {added_count} new unique MCQs added "
        f"({extracted_count} total parsed, duplicates skipped).",
    )
    next_view = request.POST.get("next")
    if next_view in {"founder_hub", "founder_subjects"}:
        return redirect(next_view)
    return redirect("founder_hub")


@user_passes_test(lambda u: u.is_superuser)
@require_GET
def founder_export_ml_csv_view(request):
    """Download ML-ready user telemetry CSV for pandas/scikit-learn."""
    now = timezone.now()
    user_model = get_user_model()
    users_qs = user_model.objects.select_related("profile").order_by("id")

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="prepmint_user_telemetry.csv"'

    writer = csv.writer(response)
    writer.writerow(
        [
            "user_id",
            "days_since_signup",
            "days_since_last_active",
            "total_logins",
            "total_tests",
            "total_questions_solved",
            "avg_accuracy",
            "engagement_label",
        ]
    )

    for u in users_qs:
        profile = getattr(u, "profile", None)
        last_active = profile.last_active_at if profile else u.date_joined
        total_logins = profile.total_logins if profile else 1
        total_tests = profile.total_tests_taken if profile else 0
        total_solved = profile.total_questions_solved if profile else 0
        avg_accuracy = round(profile.average_accuracy, 2) if profile else 0.0

        days_since_signup = max(0, (now - u.date_joined).days)
        days_since_last_active = max(0, (now - last_active).days)
        _badge, engagement_label, _css = _compute_engagement_segment(last_active, total_tests, now)

        writer.writerow(
            [
                u.id,
                days_since_signup,
                days_since_last_active,
                total_logins,
                total_tests,
                total_solved,
                avg_accuracy,
                engagement_label,
            ]
        )

    return response


@super_admin_required
@csrf_protect
@require_POST
def founder_create_license_view(request):
    """Create a new College/Institute Organization license from Founder Hub."""
    name = (request.POST.get("name") or "").strip()
    raw_max = (request.POST.get("max_students") or "500").strip()
    raw_valid = (request.POST.get("valid_until") or "").strip()

    if not name:
        messages.error(request, "College / Organization name is required.")
        return redirect("founder_hub")

    max_students = int(raw_max) if raw_max.isdigit() and int(raw_max) >= 1 else 500
    try:
        valid_until = date.fromisoformat(raw_valid)
    except ValueError:
        messages.error(request, "Please provide a valid expiration date (YYYY-MM-DD).")
        return redirect("founder_hub")

    base_code = slugify(name)[:70] or "college"
    code = base_code
    suffix = 1
    while Organization.objects.filter(code=code).exists():
        code = f"{base_code[:65]}-{suffix}"
        suffix += 1

    org = grant_organization_license(
        request.user,
        name=name[:200],
        code=code,
        valid_until=valid_until,
        max_students=max_students,
        request=request,
    )
    messages.success(request, f"College license '{org.name}' created ({org.max_students} student seats).")
    next_view = request.POST.get("next")
    if next_view in {"founder_hub", "founder_colleges"}:
        return redirect(next_view)
    return redirect("founder_hub")


@super_admin_required
@csrf_protect
@require_POST
def founder_toggle_license_view(request, org_id):
    """Toggle active/suspended status for an Organization license."""
    org = get_object_or_404(Organization, id=org_id)
    org.is_active = not org.is_active
    org.save(update_fields=["is_active"])
    action = "LICENSE_ACTIVATED" if org.is_active else "LICENSE_SUSPENDED"
    log_audit_event(
        request.user,
        action,
        f"org={org.code} is_active={org.is_active}",
        organization=org,
        request=request,
    )
    state_label = "activated" if org.is_active else "suspended"
    messages.info(request, f"License for '{org.name}' {state_label}.")
    next_view = request.POST.get("next")
    if next_view in {"founder_hub", "founder_colleges"}:
        return redirect(next_view)
    return redirect("founder_hub")


@super_admin_required
@csrf_protect
@require_POST
def founder_provision_faculty_view(request):
    """One-click Faculty provisioning: create user if new, set role=FACULTY, assign subjects."""
    full_name = (request.POST.get("full_name") or "").strip()[:150]
    email = (request.POST.get("email") or "").strip().lower()
    org_id = (request.POST.get("organization_id") or "").strip()
    subject_ids = request.POST.getlist("subject_ids")
    new_subject_name = (request.POST.get("new_subject_name") or "").strip()
    category = (request.POST.get("category") or Subject.Category.TECHNICAL).strip()

    try:
        validate_email(email)
    except ValidationError:
        messages.error(request, "Please enter a valid faculty email address.")
        return redirect("founder_hub")

    org = get_object_or_404(Organization, id=org_id)
    user_model = get_user_model()
    faculty_user = user_model.objects.filter(email__iexact=email).first()
    temp_password = None

    if faculty_user is None:
        temp_password = secrets.token_urlsafe(10)
        faculty_user = user_model.objects.create_user(
            email=email,
            password=temp_password,
            full_name=full_name,
        )
    elif full_name and not faculty_user.full_name:
        faculty_user.full_name = full_name
        faculty_user.save(update_fields=["full_name"])

    try:
        provision_faculty_user(
            request.user,
            org,
            faculty_user,
            must_change_password=bool(temp_password),
            request=request,
        )
    except ValidationError as exc:
        messages.error(request, str(exc))
        return redirect("founder_hub")

    assigned_names = []
    if subject_ids:
        valid_subjects = Subject.objects.filter(
            id__in=[sid for sid in subject_ids if str(sid).isdigit()]
        ).filter(Q(organization=org) | Q(organization__isnull=True))
        for subj in valid_subjects:
            subj.assigned_faculty.add(faculty_user)
            assigned_names.append(subj.name)

    if new_subject_name:
        valid_cats = {c[0] for c in Subject.Category.choices}
        if category not in valid_cats:
            category = Subject.Category.TECHNICAL
        new_subj = Subject.objects.filter(
            name__iexact=new_subject_name[:120], organization=org
        ).first()
        if new_subj is None:
            base_slug = f"{org.code}-{slugify(new_subject_name)}"[:135] or f"{org.code}-subject"
            subj_slug = base_slug
            idx = 1
            while Subject.objects.filter(slug=subj_slug).exists():
                subj_slug = f"{base_slug[:128]}-{idx}"
                idx += 1
            new_subj = Subject.objects.create(
                name=new_subject_name[:120],
                slug=subj_slug,
                category=category,
                organization=org,
                icon="🎓",
                description=f"{org.name} — {new_subject_name[:100]}",
            )
        new_subj.assigned_faculty.add(faculty_user)
        assigned_names.append(new_subj.name)

    if assigned_names:
        log_audit_event(
            request.user,
            "FACULTY_SUBJECTS_ASSIGNED",
            f"faculty={faculty_user.email} subjects={','.join(assigned_names)}",
            organization=org,
            request=request,
        )

    if temp_password:
        request.session["provisioned_faculty_creds"] = {
            "email": faculty_user.email,
            "temp_password": temp_password,
            "org_name": org.name,
            "subjects": assigned_names,
        }
        messages.success(request, f"Provisioned new Faculty account for {faculty_user.email}.")
    else:
        messages.success(request, f"Updated Faculty role & subjects for {faculty_user.email}.")

    next_view = request.POST.get("next")
    if next_view in {"founder_hub", "founder_faculty"}:
        return redirect(next_view)
    return redirect("founder_hub")


# ---------------------------------------------------------------------------
# Faculty Command Center (/faculty-hub/)
# ---------------------------------------------------------------------------


def _resolve_faculty_subject_or_404(user, slug: str) -> Subject:
    if user.is_superuser:
        return get_object_or_404(Subject, slug=slug)
    return get_faculty_subject_or_404(user, slug=slug)


@faculty_required
@require_GET
def faculty_hub_view(request):
    """Faculty Command Center showing assigned college subjects & dual content studio."""
    if request.user.is_superuser:
        subjects_qs = Subject.objects.filter(organization__isnull=False)
    else:
        org = request.user.profile.organization
        subjects_qs = Subject.objects.filter(organization=org, assigned_faculty=request.user)

    subjects_qs = subjects_qs.select_related("organization").prefetch_related(
        "enrolled_students", "bank_questions"
    ).order_by("name")

    subject_cards = []
    for subj in subjects_qs:
        subj_attempts = list(TestAttempt.objects.filter(subject=subj))
        t_score = sum(a.score for a in subj_attempts)
        t_qs = sum(a.total_questions for a in subj_attempts)
        avg_score_pct = round((t_score / t_qs) * 100, 1) if t_qs else 0.0

        # Compute Top 3 Most-Missed Questions for this Subject
        bank_map = {str(q.id): q for q in subj.bank_questions.all()}
        q_stats: dict[str, dict[str, int]] = {}
        attempted_user_ids = set()
        for att in subj_attempts:
            attempted_user_ids.add(att.user_id)
            for qid_str, chosen in (att.user_answers or {}).items():
                q_obj = bank_map.get(str(qid_str))
                if q_obj is None:
                    continue
                stat = q_stats.setdefault(str(qid_str), {"attempts": 0, "wrong": 0})
                stat["attempts"] += 1
                if str(chosen).strip().upper() != q_obj.correct_option:
                    stat["wrong"] += 1

        weak_questions = []
        for qid_str, stat in q_stats.items():
            if stat["wrong"] <= 0:
                continue
            q_obj = bank_map[qid_str]
            miss_rate = round((stat["wrong"] / stat["attempts"]) * 100, 1) if stat["attempts"] else 0.0
            weak_questions.append(
                {
                    "question_text": q_obj.question_text,
                    "correct_option": q_obj.correct_option,
                    "wrong_count": stat["wrong"],
                    "attempts_count": stat["attempts"],
                    "miss_rate": miss_rate,
                }
            )
        weak_questions.sort(key=lambda x: (-x["miss_rate"], -x["wrong_count"]))

        enrolled_list = list(subj.enrolled_students.all().order_by("email"))
        unattempted_students = [
            stu.email for stu in enrolled_list if stu.id not in attempted_user_ids
        ]

        subject_cards.append(
            {
                "subject": subj,
                "enrolled_count": len(enrolled_list),
                "question_count": len(bank_map),
                "avg_score_pct": avg_score_pct,
                "weak_questions": weak_questions[:3],
                "unattempted_students": unattempted_students,
            }
        )

    return render(
        request,
        "quiz/faculty_overview.html",
        {
            "subject_cards": subject_cards,
        },
    )


@faculty_required
@csrf_protect
@require_POST
def faculty_upload_pdf_view(request, slug):
    """Tab 1: Faculty 100 MB AI PDF Extractor into private college subject bank."""
    subject = _resolve_faculty_subject_or_404(request.user, slug)
    uploaded = request.FILES.get("pdf_file")
    try:
        validated = validate_uploaded_pdf(
            uploaded,
            max_size_bytes=FACULTY_MAX_PDF_SIZE_BYTES,
            max_pages=FACULTY_MAX_PDF_PAGES,
        )
    except PDFValidationError as exc:
        messages.error(request, str(exc))
        return redirect("faculty_hub")

    try:
        added_count, extracted_count = extract_mcqs_to_subject_bank(
            subject,
            validated.temp_path,
            max_size_bytes=FACULTY_MAX_PDF_SIZE_BYTES,
            max_pages=FACULTY_MAX_PDF_PAGES,
        )
    except PDFExtractionError as exc:
        messages.error(request, str(exc))
        return redirect("faculty_hub")

    log_audit_event(
        request.user,
        "FACULTY_PDF_EXTRACTED",
        f"subject={subject.slug} added={added_count} total_parsed={extracted_count}",
        organization=subject.organization,
        request=request,
    )
    messages.success(
        request,
        f"Extracted {added_count} new unique MCQs into '{subject.name}' ({extracted_count} parsed).",
    )
    return redirect("faculty_hub")


@faculty_required
@csrf_protect
@require_POST
def faculty_add_question_view(request, slug):
    """Tab 2: Manual Question Builder appending custom MCQs directly to subject bank."""
    subject = _resolve_faculty_subject_or_404(request.user, slug)
    q_text = (request.POST.get("question_text") or "").strip()
    options = {
        "A": (request.POST.get("option_a") or "").strip(),
        "B": (request.POST.get("option_b") or "").strip(),
        "C": (request.POST.get("option_c") or "").strip(),
        "D": (request.POST.get("option_d") or "").strip(),
    }
    correct = (request.POST.get("correct_option") or "").strip().upper()
    explanation = (request.POST.get("explanation") or "").strip()

    if not q_text or correct not in {"A", "B", "C", "D"}:
        messages.error(request, "Question text and a valid correct option (A-D) are required.")
        return redirect("faculty_hub")

    try:
        validate_mcq_options(options)
    except ValidationError as exc:
        messages.error(request, str(exc))
        return redirect("faculty_hub")

    q_hash = normalize_question_hash(q_text)
    _, created = BankQuestion.objects.get_or_create(
        question_hash=q_hash,
        defaults={
            "subject": subject,
            "question_text": q_text,
            "options": options,
            "correct_option": correct,
            "explanation": explanation,
        },
    )
    if created:
        enforce_subject_question_cap(subject)
        messages.success(request, f"Added question to '{subject.name}'.")
    else:
        messages.info(request, "This question already exists in the Question Bank (skipped duplicate).")
    return redirect("faculty_hub")


@faculty_required
@csrf_protect
@require_http_methods(["GET", "POST"])
def faculty_subject_students_view(request, slug):
    """Bulk student email enrollment + downloadable credentials CSV + student performance report."""
    subject = _resolve_faculty_subject_or_404(request.user, slug)

    if request.method == "GET" and request.GET.get("download_creds") == "1":
        creds = request.session.get("faculty_new_student_creds") or []
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="student_credentials_{subject.slug}.csv"'
        writer = csv.writer(resp)
        writer.writerow(["email", "temporary_password", "subject", "organization"])
        for row in creds:
            writer.writerow(
                [
                    row.get("email", ""),
                    row.get("temp_password", ""),
                    subject.name,
                    subject.organization.name if subject.organization else "",
                ]
            )
        return resp

    if request.method == "POST":
        raw_emails = request.POST.get("emails_text") or ""
        csv_file = request.FILES.get("emails_csv")
        if csv_file:
            try:
                raw_emails += "\n" + csv_file.read().decode("utf-8", errors="ignore")
            except Exception:
                pass

        candidates = [e.strip().lower() for e in re.split(r"[\s,;]+", raw_emails) if e.strip()]
        valid_emails = []
        seen = set()
        for email in candidates:
            if email in seen:
                continue
            try:
                validate_email(email)
                seen.add(email)
                valid_emails.append(email)
            except ValidationError:
                continue

        if not valid_emails:
            messages.error(request, "No valid student email addresses found.")
            return redirect("faculty_subject_students", slug=subject.slug)

        user_model = get_user_model()
        existing_map = {
            u.email.lower(): u for u in user_model.objects.filter(email__in=valid_emails)
        }
        students_to_enroll = []
        new_creds = []

        for email in valid_emails:
            stu = existing_map.get(email)
            if stu is None:
                temp_pw = secrets.token_urlsafe(8)
                stu = user_model.objects.create_user(email=email, password=temp_pw)
                new_creds.append({"email": email, "temp_password": temp_pw})
            students_to_enroll.append(stu)

        try:
            enrolled_count = enroll_students_in_subject(
                request.user, subject, students_to_enroll, request=request
            )
        except ValidationError as exc:
            messages.error(request, str(exc))
            return redirect("faculty_subject_students", slug=subject.slug)

        if new_creds:
            request.session["faculty_new_student_creds"] = new_creds
        messages.success(
            request,
            f"Enrolled {enrolled_count} student(s) in '{subject.name}' ({len(new_creds)} new accounts created).",
        )
        return redirect("faculty_subject_students", slug=subject.slug)

    enrolled_students = subject.enrolled_students.all().order_by("email")
    performance_rows = []
    for stu in enrolled_students:
        stu_attempts = TestAttempt.objects.filter(user=stu, subject=subject)
        agg = stu_attempts.aggregate(total_score=Sum("score"), total_qs=Sum("total_questions"))
        t_score = agg["total_score"] or 0
        t_qs = agg["total_qs"] or 0
        avg_acc = round((t_score / t_qs) * 100, 1) if t_qs else 0.0
        latest = stu_attempts.order_by("-created_at").first()
        performance_rows.append(
            {
                "email": stu.email,
                "full_name": stu.full_name or "—",
                "attempts_count": stu_attempts.count(),
                "avg_accuracy": avg_acc,
                "last_attempt_at": latest.created_at if latest else None,
            }
        )

    new_creds = request.session.get("faculty_new_student_creds") or []

    return render(
        request,
        "quiz/faculty_subject_students.html",
        {
            "subject": subject,
            "performance_rows": performance_rows,
            "has_new_creds": bool(new_creds),
            "new_creds_count": len(new_creds),
        },
    )


# ---------------------------------------------------------------------------
# Dedicated Student Pages (/upload-pdf/, /history/, Practice My Mistakes)
# ---------------------------------------------------------------------------


@login_required
@csrf_protect
@require_http_methods(["GET", "POST"])
def upload_pdf_page_view(request):
    """Dedicated PDF-to-Test upload page + user's uploaded PDF library."""
    if request.method == "POST":
        doc, existing_url, err, _status = _handle_synchronous_upload(request)
        if existing_url:
            messages.info(request, "Loaded instantly from PDF cache. Ready to configure test!")
            return redirect(existing_url)
        if doc is not None and doc.status == Document.Status.READY:
            messages.success(request, f"Extracted {doc.total_questions} questions from '{doc.title}'.")
            return redirect("configure_test", doc_id=doc.pk)
        messages.error(request, err or "PDF extraction failed.")
        return redirect("upload_pdf_page")

    user_docs = list(Document.objects.filter(user=request.user).exclude(title="🔁 Mistake Revision Quiz"))
    daily_used = user_daily_ai_extractions_count(request.user)
    return render(
        request,
        "quiz/upload_pdf.html",
        {
            "documents": user_docs,
            "documents_json": [_serialize_document(doc) for doc in user_docs],
            "daily_used": daily_used,
            "daily_limit": DAILY_AI_UPLOAD_LIMIT,
            "daily_remaining": max(0, DAILY_AI_UPLOAD_LIMIT - daily_used),
        },
    )


def _collect_user_mistake_questions(user) -> list[dict]:
    """Collect deduplicated wrong questions from all of `user`'s past TestAttempts."""
    attempts = TestAttempt.objects.filter(user=user).select_related("document", "subject").order_by("-created_at")
    seen_hashes: set[str] = set()
    mistakes: list[dict] = []

    for attempt in attempts:
        for item in get_all_review_items(attempt):
            if item["is_correct"]:
                continue
            q = item["question"]
            q_hash = normalize_question_hash(q.question_text)
            if q_hash in seen_hashes:
                continue
            seen_hashes.add(q_hash)
            mistakes.append(
                {
                    "question_text": q.question_text,
                    "options": q.options,
                    "correct_option": q.correct_option,
                    "explanation": q.explanation,
                }
            )
    return mistakes


@login_required
@require_GET
def test_history_view(request):
    """Complete Test History table with filters + Practice All My Wrong Questions launcher."""
    attempts = list(
        TestAttempt.objects.filter(user=request.user).select_related("document", "subject").order_by("-created_at")
    )
    attempt_rows = []
    for att in attempts:
        if att.subject:
            title = f"{att.subject.icon} {att.subject.name}"
        elif att.document:
            title = f"📄 {att.document.title}"
        else:
            title = "Practice Session"
        acc = round((att.score / att.total_questions) * 100, 1) if att.total_questions else 0.0
        attempt_rows.append({"attempt": att, "title": title, "accuracy": acc})

    mistake_count = len(_collect_user_mistake_questions(request.user))
    return render(
        request,
        "quiz/history.html",
        {
            "attempts": attempts,
            "attempt_rows": attempt_rows,
            "mistake_count": mistake_count,
        },
    )


@login_required
@csrf_protect
@require_POST
def practice_mistakes_view(request):
    """Build an instant Practice Mode revision quiz from all previously missed questions."""
    mistakes = _collect_user_mistake_questions(request.user)
    if not mistakes:
        messages.info(request, "No incorrect answers found yet — great job!")
        return redirect("test_history")

    doc = Document.objects.create(
        user=request.user,
        title="🔁 Mistake Revision Quiz",
        is_cached_clone=True,
        status=Document.Status.READY,
        total_questions=len(mistakes),
    )
    created_qs = Question.objects.bulk_create(
        [
            Question(
                document=doc,
                question_text=m["question_text"],
                options=m["options"],
                correct_option=m["correct_option"],
                explanation=m["explanation"],
            )
            for m in mistakes
        ]
    )
    request.session[f"quiz_selected_{doc.pk}"] = {
        "question_ids": [q.id for q in created_qs],
        "mode": "practice",
        "negative_marking": 0.0,
    }
    return redirect("start_test", doc_id=doc.pk)


# ---------------------------------------------------------------------------
# Dedicated Faculty Pages (/faculty/content/, /faculty/students/)
# ---------------------------------------------------------------------------


def _get_faculty_subjects(user):
    if user.is_superuser:
        return Subject.objects.filter(organization__isnull=False).select_related("organization").order_by("name")
    org = user.profile.organization
    return (
        Subject.objects.filter(organization=org, assigned_faculty=user)
        .select_related("organization")
        .order_by("name")
    )


@faculty_required
@require_GET
def faculty_content_view(request):
    """Dedicated Faculty Content Studio (Tab 1: AI PDF Extractor, Tab 2: Manual MCQ Builder)."""
    subjects = list(_get_faculty_subjects(request.user))
    selected_slug = (request.GET.get("subject") or "").strip()
    selected_subject = next((s for s in subjects if s.slug == selected_slug), None)
    if selected_subject is None and subjects:
        selected_subject = subjects[0]

    return render(
        request,
        "quiz/faculty_content.html",
        {
            "subjects": subjects,
            "selected_subject": selected_subject,
        },
    )


@faculty_required
@require_GET
def faculty_students_overview_view(request):
    """Dedicated Faculty Student Enrollment & Batch Report landing page."""
    subjects = list(_get_faculty_subjects(request.user))
    selected_slug = (request.GET.get("subject") or "").strip()
    selected_subject = next((s for s in subjects if s.slug == selected_slug), None)
    if selected_subject is None and subjects:
        selected_subject = subjects[0]

    if selected_subject is not None:
        return redirect("faculty_subject_students", slug=selected_subject.slug)

    return render(
        request,
        "quiz/faculty_hub.html",
        {"subject_cards": []},
    )


# ---------------------------------------------------------------------------
# Dedicated Founder Pages (/founder/colleges/, /founder/faculty/, /founder/subjects/, /founder/activity/)
# ---------------------------------------------------------------------------


@super_admin_required
@require_GET
def founder_colleges_view(request):
    """Dedicated College License Manager page."""
    organizations = (
        Organization.objects.annotate(
            student_count=Count("members", filter=Q(members__role=UserProfile.Role.STUDENT), distinct=True),
            faculty_count=Count("members", filter=Q(members__role=UserProfile.Role.FACULTY), distinct=True),
        )
        .order_by("-created_at")
    )
    return render(request, "quiz/founder_colleges.html", {"organizations": organizations})


@super_admin_required
@require_GET
def founder_faculty_view(request):
    """Dedicated Faculty Provisioning & Telemetry page."""
    organizations = Organization.objects.order_by("name")
    subjects = Subject.objects.select_related("organization").order_by("name")
    faculty_profiles = (
        UserProfile.objects.filter(role=UserProfile.Role.FACULTY)
        .select_related("user", "organization")
        .prefetch_related(
            "user__teaching_subjects",
            "user__teaching_subjects__bank_questions",
            "user__teaching_subjects__enrolled_students",
        )
        .order_by("user__email")
    )
    faculty_rows = []
    for fp in faculty_profiles:
        assigned = list(fp.user.teaching_subjects.all())
        total_mcqs = sum(s.bank_questions.count() for s in assigned)
        student_ids = set()
        for s in assigned:
            student_ids.update(s.enrolled_students.values_list("id", flat=True))
        faculty_rows.append(
            {
                "email": fp.user.email,
                "full_name": fp.user.full_name or "—",
                "organization_name": fp.organization.name if fp.organization else "Unassigned",
                "assigned_subjects": [s.name for s in assigned],
                "total_mcqs": total_mcqs,
                "enrolled_students_count": len(student_ids),
                "last_active_at": fp.last_active_at,
            }
        )
    provisioned_faculty_creds = request.session.pop("provisioned_faculty_creds", None)
    return render(
        request,
        "quiz/founder_faculty.html",
        {
            "organizations": organizations,
            "subjects": subjects,
            "faculty_rows": faculty_rows,
            "provisioned_faculty_creds": provisioned_faculty_creds,
            "categories": Subject.Category.choices,
        },
    )


@super_admin_required
@require_GET
def founder_subjects_view(request):
    """Dedicated Global/College Subject & 200MB Mega-PDF Bulk Upload page."""
    subjects = Subject.objects.select_related("organization").annotate(
        question_count=Count("bank_questions")
    ).order_by("category", "name")
    return render(
        request,
        "quiz/founder_subjects.html",
        {
            "subjects": subjects,
            "categories": Subject.Category.choices,
        },
    )


@super_admin_required
@require_GET
def founder_activity_view(request):
    """Global User & Faculty Inspector: search/select any user to inspect full telemetry & AuditLog."""
    user_model = get_user_model()
    query = (request.GET.get("q") or "").strip()
    user_id = (request.GET.get("user_id") or "").strip()

    users_qs = user_model.objects.select_related("profile", "profile__organization").order_by("email")
    if query:
        users_qs = users_qs.filter(Q(email__icontains=query) | Q(full_name__icontains=query))
    matched_users = list(users_qs[:50])

    selected_user = None
    if user_id:
        selected_user = user_model.objects.select_related("profile", "profile__organization").filter(
            pk=user_id
        ).first()
    elif matched_users:
        selected_user = matched_users[0]

    user_docs = []
    user_attempts = []
    user_audit_logs = []
    if selected_user is not None:
        user_docs = list(Document.objects.filter(user=selected_user).order_by("-created_at")[:20])
        user_attempts = list(
            TestAttempt.objects.filter(user=selected_user)
            .select_related("document", "subject")
            .order_by("-created_at")[:20]
        )
        user_audit_logs = list(
            AuditLog.objects.filter(Q(actor=selected_user) | Q(target_info__icontains=selected_user.email))
            .select_related("actor", "organization")
            .order_by("-created_at")[:25]
        )

    return render(
        request,
        "quiz/founder_activity.html",
        {
            "query": query,
            "matched_users": matched_users,
            "selected_user": selected_user,
            "user_docs": user_docs,
            "user_attempts": user_attempts,
            "user_audit_logs": user_audit_logs,
        },
    )


# ---------------------------------------------------------------------------
# Scheduled Proctored College Exams (/faculty/exams/, /exams/join/)
# ---------------------------------------------------------------------------


def _parse_local_datetime(raw: str):
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if timezone.is_naive(dt):
        return timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


@faculty_required
@csrf_protect
@require_http_methods(["GET", "POST"])
def faculty_exams_view(request):
    """Faculty Exam Scheduler: create PIN-gated proctored exams & export official marks."""
    subjects = list(_get_faculty_subjects(request.user))

    if request.method == "POST":
        subject_slug = (request.POST.get("subject_slug") or "").strip()
        subject = _resolve_faculty_subject_or_404(request.user, subject_slug)
        title = (request.POST.get("title") or "").strip()[:200]
        raw_q_count = (request.POST.get("question_count") or "20").strip()
        raw_duration = (request.POST.get("duration_minutes") or "30").strip()
        raw_neg = (request.POST.get("negative_marking") or "0.0").strip()
        start_time = _parse_local_datetime(request.POST.get("start_time") or "")
        end_time = _parse_local_datetime(request.POST.get("end_time") or "")
        strict_proctoring = request.POST.get("strict_proctoring") == "on"

        available = subject.bank_questions.count()
        if available == 0:
            messages.error(request, f"'{subject.name}' has 0 questions. Add MCQs before scheduling an exam.")
            return redirect("faculty_exams")

        if not title or start_time is None or end_time is None or end_time <= start_time:
            messages.error(request, "Provide a valid exam title and a start/end window where End > Start.")
            return redirect("faculty_exams")

        q_count = int(raw_q_count) if raw_q_count.isdigit() and int(raw_q_count) >= 1 else 20
        q_count = min(q_count, available)
        duration_minutes = int(raw_duration) if raw_duration.isdigit() and int(raw_duration) >= 1 else 30
        try:
            negative_marking = float(raw_neg)
        except ValueError:
            negative_marking = 0.0

        exam = ScheduledExam.objects.create(
            subject=subject,
            organization=subject.organization,
            created_by=request.user,
            title=title,
            question_count=q_count,
            duration_minutes=duration_minutes,
            negative_marking=negative_marking,
            start_time=start_time,
            end_time=end_time,
            strict_proctoring=strict_proctoring,
        )
        log_audit_event(
            request.user,
            "EXAM_SCHEDULED",
            f"exam={exam.exam_pin} subject={subject.slug} q={q_count} strict={strict_proctoring}",
            organization=subject.organization,
            request=request,
        )
        messages.success(
            request,
            f"Scheduled '{exam.title}'! Share Exam PIN: {exam.exam_pin}",
        )
        return redirect("faculty_exams")

    subject_ids = [s.id for s in subjects]
    exams = list(
        ScheduledExam.objects.filter(subject_id__in=subject_ids)
        .select_related("subject", "organization")
        .annotate(attempt_count=Count("attempts"))
        .order_by("-created_at")
    )
    now = timezone.now()
    return render(
        request,
        "quiz/faculty_exams.html",
        {
            "subjects": subjects,
            "exams": exams,
            "now": now,
        },
    )


@faculty_required
@require_GET
def faculty_export_exam_marks_view(request, exam_id):
    """Export official institutional Marks Sheet CSV for a ScheduledExam."""
    exam = get_object_or_404(ScheduledExam.objects.select_related("subject", "organization"), id=exam_id)
    _resolve_faculty_subject_or_404(request.user, exam.subject.slug)

    attempts = (
        TestAttempt.objects.filter(scheduled_exam=exam)
        .select_related("user")
        .order_by("-created_at")
    )

    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="official_marks_{exam.exam_pin}.csv"'
    writer = csv.writer(resp)
    writer.writerow(
        [
            "Student Name",
            "Email",
            "Roll/ID",
            "Score",
            "Max Marks",
            "Percentage",
            "Tab Switches",
            "Status (Pass/Fail)",
            "Submitted At",
        ]
    )

    for att in attempts:
        max_marks = att.total_questions or exam.question_count
        net = att.net_score
        pct = round((net / max_marks) * 100, 2) if max_marks else 0.0
        status = "Pass" if pct >= 40.0 else "Fail"
        writer.writerow(
            [
                att.user.full_name or att.user.email.split("@")[0],
                att.user.email,
                str(att.user.id),
                net,
                max_marks,
                pct,
                att.tab_switch_count,
                status,
                att.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            ]
        )

    return resp


@login_required
@csrf_protect
@require_POST
def join_scheduled_exam_view(request):
    """Student PIN-gated launcher for a ScheduledExam."""
    pin = (request.POST.get("exam_pin") or "").strip().upper()
    exam = ScheduledExam.objects.select_related("subject", "organization").filter(exam_pin=pin).first()
    if exam is None:
        messages.error(request, "Invalid Exam PIN. Please check with your faculty.")
        return redirect("dashboard")

    now = timezone.now()
    if now < exam.start_time or now > exam.end_time:
        messages.warning(request, "This exam is outside its scheduled active window.")
        return redirect("dashboard")

    if exam.organization_id and not request.user.is_superuser:
        is_enrolled = exam.subject.enrolled_students.filter(pk=request.user.pk).exists()
        if not is_enrolled:
            messages.error(request, "You are not enrolled in this college exam.")
            return redirect("dashboard")

    all_ids = list(exam.subject.bank_questions.values_list("id", flat=True))
    selected_ids = select_question_ids(all_ids, count=exam.question_count, shuffle=True)
    request.session[f"subject_selected_{exam.subject.slug}"] = {
        "question_ids": selected_ids,
        "mode": "exam",
        "negative_marking": exam.negative_marking,
        "scheduled_exam_id": str(exam.id),
        "duration_seconds": exam.duration_minutes * 60,
        "strict_proctoring": exam.strict_proctoring,
        "arena_title": f"{exam.title} ({exam.exam_pin})",
    }
    return redirect("start_subject_test", slug=exam.subject.slug)
