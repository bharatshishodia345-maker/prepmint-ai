import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

import pymupdf
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from quiz.models import BankQuestion, Document, Question, Subject, validate_mcq_options

logger = logging.getLogger(__name__)

MAX_PDF_SIZE_BYTES = 15 * 1024 * 1024  # 15 MB
FACULTY_MAX_PDF_SIZE_BYTES = 100 * 1024 * 1024  # 100 MB
ADMIN_MAX_PDF_SIZE_BYTES = 200 * 1024 * 1024  # 200 MB
PDF_MAGIC_BYTES = b"%PDF-"
MAX_PDF_PAGES = 60
FACULTY_MAX_PDF_PAGES = 150
ADMIN_MAX_PDF_PAGES = 200
DEFAULT_CHUNK_SIZE = 10
DEFAULT_CHUNK_OVERLAP = 1
DAILY_AI_UPLOAD_LIMIT = 3
MAX_QUESTIONS_PER_SUBJECT = 1000
GEMINI_MODEL = "gemini-3.5-flash-lite"

_ANSWER_KEY_HINT_RE = re.compile(
    r"(answer\s*key|correct\s*answers?|solutions?|\b\d{1,3}[\.\)]\s*[A-D]\b)",
    re.IGNORECASE,
)
_ALNUM_RE = re.compile(r"[^a-z0-9]+")


class PDFExtractionError(Exception):
    """Raised when PDF validation, parsing, or LLM extraction fails."""


class MCQOptionsSchema(BaseModel):
    A: str
    B: str
    C: str
    D: str


class ExtractedMCQSchema(BaseModel):
    question: str = Field(..., min_length=1)
    options: MCQOptionsSchema
    correct_option: Literal["A", "B", "C", "D"]
    explanation: str = ""


class ChunkExtractionSchema(BaseModel):
    subject: str = Field(default="General")
    questions: list[ExtractedMCQSchema] = Field(default_factory=list)


def user_daily_ai_extractions_count(user) -> int:
    """Count non-cached AI PDF extractions performed by `user` today."""
    return Document.objects.filter(
        user=user,
        is_cached_clone=False,
        status=Document.Status.READY,
        created_at__date=timezone.localdate(),
    ).count()


def find_global_cached_document(file_hash: str) -> Document | None:
    """Find any READY Document across the platform matching `file_hash`."""
    if not file_hash:
        return None
    return (
        Document.objects.filter(file_hash=file_hash, status=Document.Status.READY)
        .order_by("-created_at")
        .first()
    )


def clone_document_from_cache(source_doc: Document, target_user, title: str) -> Document:
    """Clone an existing READY Document's questions for `target_user` in O(N) with 0 API calls."""
    source_questions = list(source_doc.questions.all())
    with transaction.atomic():
        cloned_doc = Document.objects.create(
            user=target_user,
            title=title[:255],
            file_hash=source_doc.file_hash,
            is_cached_clone=True,
            status=Document.Status.READY,
            total_questions=len(source_questions),
        )
        Question.objects.bulk_create(
            [
                Question(
                    document=cloned_doc,
                    question_text=q.question_text,
                    options=q.options,
                    correct_option=q.correct_option,
                    explanation=q.explanation,
                )
                for q in source_questions
            ]
        )
    return cloned_doc


def validate_pdf_file(file_path: Path, *, max_size_bytes: int = MAX_PDF_SIZE_BYTES) -> None:
    """Validate that file exists, is within `max_size_bytes`, and starts with %PDF- magic bytes."""
    if not file_path.is_file():
        raise PDFExtractionError(f"PDF file not found: {file_path}")

    file_size = file_path.stat().st_size
    if file_size == 0:
        raise PDFExtractionError("Uploaded PDF file is empty.")
    if file_size > max_size_bytes:
        max_mb = max(1, max_size_bytes // (1024 * 1024))
        raise PDFExtractionError(
            f"PDF exceeds maximum allowed size of {max_mb} MB ({file_size} bytes)."
        )

    with file_path.open("rb") as fh:
        header = fh.read(len(PDF_MAGIC_BYTES))
    if not header.startswith(PDF_MAGIC_BYTES):
        raise PDFExtractionError("Invalid file signature: file is not a genuine PDF (%PDF-).")


def iter_page_chunks(
    total_pages: int,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> Iterator[tuple[int, int]]:
    """Yield 0-based (start, end) page ranges using a sliding window."""
    if total_pages <= 0:
        return
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive.")
    if overlap < 0 or overlap >= chunk_size:
        raise ValueError("overlap must be >= 0 and < chunk_size.")

    step = chunk_size - overlap
    start = 0
    while start < total_pages:
        end = min(start + chunk_size, total_pages)
        yield start, end
        if end >= total_pages:
            break
        start += step


def extract_page_text_with_bold(page: pymupdf.Page) -> str:
    """Wrap bold spans in **...** markers so inline bolded answers remain visible to Gemini."""
    try:
        page_dict = page.get_text("dict")
    except Exception:
        return page.get_text("text")

    lines_out: list[str] = []
    for block in page_dict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            parts: list[str] = []
            for span in line.get("spans", []):
                text = span.get("text", "")
                if not text:
                    continue
                font_name = span.get("font", "").lower()
                is_bold = bool(span.get("flags", 0) & 16) or ("bold" in font_name)
                if is_bold and text.strip():
                    parts.append(f"**{text.strip()}**")
                else:
                    parts.append(text)
            joined = " ".join(p for p in parts if p).strip()
            if joined:
                lines_out.append(joined)

    return "\n".join(lines_out) if lines_out else page.get_text("text")


def normalize_question_hash(question_text: str) -> str:
    """Return a SHA-256 hash of normalized lowercase alphanumeric question text."""
    alnum = _ALNUM_RE.sub("", question_text.lower())
    normalized = alnum or " ".join(question_text.strip().lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _extract_trailing_answer_key_context(pdf_doc: pymupdf.Document, max_pages: int = 2) -> str:
    """Extract text from trailing pages if they appear to contain an answer key."""
    total = len(pdf_doc)
    if total == 0:
        return ""
    start = max(0, total - max_pages)
    trailing_parts: list[str] = []
    for idx in range(start, total):
        text = pdf_doc[idx].get_text("text").strip()
        if text and _ANSWER_KEY_HINT_RE.search(text):
            trailing_parts.append(f"--- Page {idx + 1} ---\n{text}")
    return "\n\n".join(trailing_parts)


def _build_chunk_prompt(chunk_text: str, start_page: int, end_page: int, answer_key_ctx: str) -> str:
    prompt = (
        "You are an expert educational assessment parser. Extract every multiple-choice "
        "question (MCQ) from the following PDF pages AND classify the primary academic `subject` "
        "(e.g., 'DBMS', 'Operating Systems', 'Computer Networks', 'Python Programming', "
        "'Data Structures & Algorithms', 'General Aptitude', etc.).\n"
        "Rules:\n"
        "- Return a JSON object with `subject` (string) and `questions` (array of MCQ objects).\n"
        "- Each question must have exactly 4 options labeled A, B, C, and D.\n"
        "- Identify `correct_option` ('A', 'B', 'C', or 'D') from inline bolded text "
        "(marked with **...**), explicit answer markers, or the trailing answer key context.\n"
        "- Provide a concise `explanation` if present or clearly inferable; otherwise empty string.\n"
        "- Skip incomplete fragments that lack a question or 4 options.\n\n"
        f"Pages {start_page + 1}-{end_page}:\n{chunk_text}"
    )
    if answer_key_ctx:
        prompt += f"\n\nTrailing Answer Key Context (use to resolve answers if not inline):\n{answer_key_ctx}"
    return prompt


def _dump_item(item) -> dict:
    if hasattr(item, "model_dump"):
        return item.model_dump()
    if isinstance(item, dict):
        return item
    return {}


def _parse_llm_chunk(response) -> tuple[str, list[dict]]:
    """Parse structured JSON output from a Gemini response into `(subject_name, items)`."""
    parsed = getattr(response, "parsed", None)
    if parsed is not None:
        if hasattr(parsed, "model_dump"):
            dumped = parsed.model_dump()
            return str(dumped.get("subject") or "General").strip(), dumped.get("questions", [])
        if isinstance(parsed, dict):
            return str(parsed.get("subject") or "General").strip(), parsed.get("questions", [])
        if isinstance(parsed, list):
            return "General", [_dump_item(item) for item in parsed]

    raw_text = getattr(response, "text", None) or "{}"
    data = json.loads(raw_text)
    if isinstance(data, dict):
        return str(data.get("subject") or "General").strip(), data.get("questions", [])
    if isinstance(data, list):
        return "General", data
    raise PDFExtractionError("Gemini structured output returned an unexpected JSON shape.")


def _build_question_instance(document: Document, item: dict) -> Question | None:
    """Validate an extracted MCQ dict and build an unsaved Question instance."""
    question_text = str(item.get("question", "")).strip()
    options = item.get("options")
    correct_option = str(item.get("correct_option", "")).strip().upper()
    explanation = str(item.get("explanation", "")).strip()

    if not question_text or correct_option not in {"A", "B", "C", "D"}:
        return None

    clean_options = {
        k: str(options[k]).strip()
        for k in ("A", "B", "C", "D")
        if isinstance(options, dict) and k in options
    }
    validate_mcq_options(clean_options)

    return Question(
        document=document,
        question_text=question_text,
        options=clean_options,
        correct_option=correct_option,
        explanation=explanation,
    )


def enforce_subject_question_cap(
    subject: Subject,
    max_questions: int = MAX_QUESTIONS_PER_SUBJECT,
) -> int:
    """
    Keep at most `max_questions` (default 1,000) in `BankQuestion` for `subject`
    by atomically pruning the oldest questions when the cap is exceeded.
    """
    with transaction.atomic():
        total = BankQuestion.objects.filter(subject=subject).count()
        if total <= max_questions:
            return 0
        excess = total - max_questions
        oldest_ids = list(
            BankQuestion.objects.filter(subject=subject)
            .order_by("created_at", "id")
            .values_list("id", flat=True)[:excess]
        )
        deleted_count, _ = BankQuestion.objects.filter(id__in=oldest_ids).delete()
        return deleted_count


def _ingest_into_subject_bank(subject_name: str, questions: list[Question]) -> None:
    """Auto-classify Subject, bulk-insert unique questions, and enforce the 1,000-question cap."""
    clean_name = (subject_name or "General").strip()[:120] or "General"
    subject = Subject.objects.filter(name__iexact=clean_name, organization__isnull=True).first()
    if subject is None:
        slug = slugify(clean_name)[:140] or "general"
        subject, _ = Subject.objects.get_or_create(
            slug=slug,
            defaults={"name": clean_name},
        )

    bank_objects = [
        BankQuestion(
            subject=subject,
            question_hash=normalize_question_hash(q.question_text),
            question_text=q.question_text,
            options=q.options,
            correct_option=q.correct_option,
            explanation=q.explanation,
        )
        for q in questions
    ]
    with transaction.atomic():
        BankQuestion.objects.bulk_create(bank_objects, ignore_conflicts=True)
        enforce_subject_question_cap(subject)


def _friendly_error_message(exc: Exception) -> str:
    msg = str(exc).strip()
    lower = msg.lower()
    if "api_key" in lower or "api key" in lower or "permission" in lower or "401" in lower or "403" in lower:
        return "Gemini API key is missing or invalid. Please check GEMINI_API_KEY in .env."
    if isinstance(exc, PDFExtractionError):
        return msg
    return f"Could not extract questions from this PDF: {msg}"


def extract_mcqs_from_pdf(
    document: Document,
    file_path: str | Path,
    *,
    api_key: str | None = None,
    client: genai.Client | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
    max_size_bytes: int = MAX_PDF_SIZE_BYTES,
    max_pages: int = MAX_PDF_PAGES,
) -> list[Question]:
    """
    Synchronously validate, chunk (10 pages, up to `max_pages`), extract MCQs,
    deduplicate in O(1), save to `Question`, and ingest into `BankQuestion`.

    Always deletes `file_path` upon completion (success or failure).
    """
    pdf_path = Path(file_path)

    try:
        validate_pdf_file(pdf_path, max_size_bytes=max_size_bytes)

        resolved_key = api_key or getattr(settings, "GEMINI_API_KEY", None) or os.getenv("GEMINI_API_KEY")
        if client is None:
            if not resolved_key:
                raise PDFExtractionError("GEMINI_API_KEY is not configured in .env.")
            client = genai.Client(api_key=resolved_key)

        seen_hashes: set[str] = set()
        questions_to_create: list[Question] = []
        detected_subject = "General"
        found_any_text = False

        with pymupdf.open(pdf_path) as pdf_doc:
            if pdf_doc.is_encrypted or pdf_doc.needs_pass:
                raise PDFExtractionError("Encrypted or password-protected PDFs are not supported.")

            total_pages = len(pdf_doc)
            if total_pages == 0:
                raise PDFExtractionError("PDF contains zero pages.")
            if total_pages > max_pages:
                raise PDFExtractionError(
                    f"PDF has {total_pages} pages, exceeding the {max_pages}-page limit."
                )

            answer_key_ctx = _extract_trailing_answer_key_context(pdf_doc)

            for start, end in iter_page_chunks(total_pages, chunk_size=chunk_size, overlap=overlap):
                chunk_pages = []
                for idx in range(start, end):
                    page_text = extract_page_text_with_bold(pdf_doc[idx]).strip()
                    if page_text:
                        found_any_text = True
                        chunk_pages.append(f"--- Page {idx + 1} ---\n{page_text}")

                chunk_text = "\n\n".join(chunk_pages).strip()
                if not chunk_text:
                    continue

                prompt = _build_chunk_prompt(chunk_text, start, end, answer_key_ctx)
                response = client.models.generate_content(
                    model=GEMINI_MODEL,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=ChunkExtractionSchema,
                        temperature=0.1,
                    ),
                )

                chunk_subject, items = _parse_llm_chunk(response)
                if detected_subject == "General" and chunk_subject and chunk_subject != "General":
                    detected_subject = chunk_subject

                for item in items:
                    q_text = str(item.get("question", "")).strip()
                    if not q_text:
                        continue
                    q_hash = normalize_question_hash(q_text)
                    if q_hash in seen_hashes:
                        continue

                    question_obj = _build_question_instance(document, item)
                    if question_obj is None:
                        continue

                    seen_hashes.add(q_hash)
                    questions_to_create.append(question_obj)

        if not found_any_text:
            raise PDFExtractionError(
                "No selectable text found in this PDF. Scanned image-only PDFs are not supported."
            )

        if not questions_to_create:
            raise PDFExtractionError(
                "No valid multiple-choice questions were found in this PDF."
            )

        with transaction.atomic():
            created_questions = Question.objects.bulk_create(questions_to_create)
            document.status = Document.Status.READY
            document.error_message = ""
            document.total_questions = len(created_questions)
            document.save(update_fields=["status", "error_message", "total_questions"])
            _ingest_into_subject_bank(detected_subject, created_questions)

        return created_questions

    except Exception as exc:
        logger.exception("Failed to extract MCQs for Document %s", document.pk)
        friendly = _friendly_error_message(exc)
        document.status = Document.Status.FAILED
        document.error_message = friendly
        document.save(update_fields=["status", "error_message"])
        if isinstance(exc, PDFExtractionError):
            raise
        raise PDFExtractionError(friendly) from exc

    finally:
        pdf_path.unlink(missing_ok=True)


def extract_mcqs_to_subject_bank(
    subject: Subject,
    file_path: str | Path,
    *,
    api_key: str | None = None,
    client: genai.Client | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
    sleep_seconds: float = 1.0,
    max_size_bytes: int = ADMIN_MAX_PDF_SIZE_BYTES,
    max_pages: int = ADMIN_MAX_PDF_PAGES,
) -> tuple[int, int]:
    """
    Bulk extractor (up to 200 MB / 200 pages for Admin, 100 MB / 150 pages for Faculty)
    that chunks a PDF in 10-page windows via `gemini-3.5-flash-lite`, sleeps `sleep_seconds`
    between chunks, deduplicates via SHA-256 `question_hash`, and bulk-inserts directly into `BankQuestion`.

    Always deletes `file_path` in `finally:` so disk usage stays 0 MB.
    Returns `(newly_inserted_count, total_extracted_count)`.
    """
    pdf_path = Path(file_path)

    try:
        validate_pdf_file(pdf_path, max_size_bytes=max_size_bytes)

        resolved_key = api_key or getattr(settings, "GEMINI_API_KEY", None) or os.getenv("GEMINI_API_KEY")
        if client is None:
            if not resolved_key:
                raise PDFExtractionError("GEMINI_API_KEY is not configured in .env.")
            client = genai.Client(api_key=resolved_key)

        seen_hashes: set[str] = set()
        bank_objects: list[BankQuestion] = []
        found_any_text = False

        with pymupdf.open(pdf_path) as pdf_doc:
            if pdf_doc.is_encrypted or pdf_doc.needs_pass:
                raise PDFExtractionError("Encrypted or password-protected PDFs are not supported.")

            total_pages = len(pdf_doc)
            if total_pages == 0:
                raise PDFExtractionError("PDF contains zero pages.")
            if total_pages > max_pages:
                raise PDFExtractionError(
                    f"PDF has {total_pages} pages, exceeding the {max_pages}-page limit."
                )

            answer_key_ctx = _extract_trailing_answer_key_context(pdf_doc)

            for chunk_idx, (start, end) in enumerate(
                iter_page_chunks(total_pages, chunk_size=chunk_size, overlap=overlap)
            ):
                if chunk_idx > 0 and sleep_seconds > 0:
                    time.sleep(sleep_seconds)

                chunk_pages = []
                for idx in range(start, end):
                    page_text = extract_page_text_with_bold(pdf_doc[idx]).strip()
                    if page_text:
                        found_any_text = True
                        chunk_pages.append(f"--- Page {idx + 1} ---\n{page_text}")

                chunk_text = "\n\n".join(chunk_pages).strip()
                if not chunk_text:
                    continue

                prompt = _build_chunk_prompt(chunk_text, start, end, answer_key_ctx)
                response = client.models.generate_content(
                    model=GEMINI_MODEL,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=ChunkExtractionSchema,
                        temperature=0.1,
                    ),
                )

                _chunk_subject, items = _parse_llm_chunk(response)
                for item in items:
                    q_text = str(item.get("question", "")).strip()
                    if not q_text:
                        continue
                    q_hash = normalize_question_hash(q_text)
                    if q_hash in seen_hashes:
                        continue

                    raw_options = item.get("options") or {}
                    options = {k: str(raw_options.get(k, "")).strip() for k in ("A", "B", "C", "D")}
                    correct = str(item.get("correct_option", "")).strip().upper()
                    explanation = str(item.get("explanation") or "").strip()
                    if correct not in {"A", "B", "C", "D"}:
                        continue
                    try:
                        validate_mcq_options(options)
                    except Exception:
                        continue

                    seen_hashes.add(q_hash)
                    bank_objects.append(
                        BankQuestion(
                            subject=subject,
                            question_hash=q_hash,
                            question_text=q_text,
                            options=options,
                            correct_option=correct,
                            explanation=explanation,
                        )
                    )

        if not found_any_text:
            raise PDFExtractionError(
                "No selectable text found in this PDF. Scanned image-only PDFs are not supported."
            )

        if not bank_objects:
            raise PDFExtractionError("No valid multiple-choice questions were found in this PDF.")

        with transaction.atomic():
            created = BankQuestion.objects.bulk_create(bank_objects, ignore_conflicts=True)
            enforce_subject_question_cap(subject)

        return len(created), len(bank_objects)

    except Exception as exc:
        logger.exception("Admin bulk extraction failed for Subject %s", subject.slug)
        friendly = _friendly_error_message(exc)
        if isinstance(exc, PDFExtractionError):
            raise
        raise PDFExtractionError(friendly) from exc

    finally:
        pdf_path.unlink(missing_ok=True)

