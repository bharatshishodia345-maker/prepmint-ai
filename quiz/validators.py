import hashlib
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pymupdf

MAX_PDF_SIZE_BYTES = 15 * 1024 * 1024  # 15 MB (standard users)
FACULTY_MAX_PDF_SIZE_BYTES = 100 * 1024 * 1024  # 100 MB (faculty)
ADMIN_MAX_PDF_SIZE_BYTES = 200 * 1024 * 1024  # 200 MB (superusers)
PDF_MAGIC_BYTES = b"%PDF-"
MAX_PDF_PAGES = 60
FACULTY_MAX_PDF_PAGES = 150
ADMIN_MAX_PDF_PAGES = 200


class PDFValidationError(Exception):
    """Raised when an uploaded PDF fails size, signature, encryption, or page-limit checks."""


@dataclass(frozen=True)
class ValidatedPDF:
    temp_path: Path
    file_hash: str
    page_count: int


def validate_uploaded_pdf(
    uploaded_file,
    *,
    is_superuser: bool = False,
    max_size_bytes: int | None = None,
    max_pages: int | None = None,
) -> ValidatedPDF:
    """
    Validate an uploaded Django file:
    1. Max 15 MB (standard), 100 MB (faculty), or 200 MB (superuser)
    2. Genuine %PDF- magic bytes
    3. Non-encrypted PDF (PyMuPDF)
    4. Max 60 pages (standard), 150 pages (faculty), or 200 pages (superuser)
    5. Compute SHA-256 file_hash while streaming in chunks
    """
    if not uploaded_file:
        raise PDFValidationError("No PDF file provided.")

    if uploaded_file.size == 0:
        raise PDFValidationError("Uploaded PDF file is empty.")

    resolved_size = (
        max_size_bytes
        if max_size_bytes is not None
        else (ADMIN_MAX_PDF_SIZE_BYTES if is_superuser else MAX_PDF_SIZE_BYTES)
    )
    resolved_pages = (
        max_pages
        if max_pages is not None
        else (ADMIN_MAX_PDF_PAGES if is_superuser else MAX_PDF_PAGES)
    )
    max_size_mb = max(1, resolved_size // (1024 * 1024))

    if uploaded_file.size > resolved_size:
        raise PDFValidationError(f"File exceeds the {max_size_mb} MB maximum size limit.")

    header = uploaded_file.read(len(PDF_MAGIC_BYTES))
    uploaded_file.seek(0)
    if not header.startswith(PDF_MAGIC_BYTES):
        raise PDFValidationError("Invalid file signature. File must be a genuine PDF (%PDF-).")

    hasher = hashlib.sha256()
    tmp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
    tmp_path = Path(tmp_file.name)

    try:
        for chunk in uploaded_file.chunks():
            hasher.update(chunk)
            tmp_file.write(chunk)
        tmp_file.close()

        with pymupdf.open(tmp_path) as pdf_doc:
            if pdf_doc.is_encrypted or pdf_doc.needs_pass:
                raise PDFValidationError("Encrypted or password-protected PDFs are not supported.")
            page_count = len(pdf_doc)
            if page_count == 0:
                raise PDFValidationError("PDF contains zero pages.")
            if page_count > resolved_pages:
                raise PDFValidationError(
                    f"PDF has {page_count} pages, exceeding the {resolved_pages}-page limit."
                )
    except PDFValidationError:
        tmp_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        raise PDFValidationError(f"Corrupted or unreadable PDF: {exc}") from exc

    return ValidatedPDF(
        temp_path=tmp_path,
        file_hash=hasher.hexdigest(),
        page_count=page_count,
    )
