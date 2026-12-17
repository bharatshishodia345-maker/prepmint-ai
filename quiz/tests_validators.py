import hashlib
import io
from unittest.mock import patch

import pymupdf
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from quiz.models import Document
from quiz.validators import PDFValidationError, validate_uploaded_pdf

User = get_user_model()


def _make_pdf_bytes(num_pages: int = 1, encrypt: bool = False, blank: bool = False) -> bytes:
    doc = pymupdf.open()
    for i in range(num_pages):
        page = doc.new_page()
        if not blank:
            page.insert_text((72, 72), f"Page {i + 1}")
    buf = io.BytesIO()
    if encrypt:
        doc.save(buf, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="user")
    else:
        doc.save(buf)
    doc.close()
    return buf.getvalue()


class ProductionHardeningTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        call_command("createcachetable", verbosity=0)

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(email="hardening@example.com", password="Str0ngPass!2026")

    def test_validator_rejects_encrypted_and_over_60_pages(self):
        encrypted_bytes = _make_pdf_bytes(num_pages=1, encrypt=True)
        encrypted_file = SimpleUploadedFile("enc.pdf", encrypted_bytes, content_type="application/pdf")
        with self.assertRaises(PDFValidationError):
            validate_uploaded_pdf(encrypted_file)

        large_pages_bytes = _make_pdf_bytes(num_pages=61)
        large_pages_file = SimpleUploadedFile("61.pdf", large_pages_bytes, content_type="application/pdf")
        with self.assertRaises(PDFValidationError):
            validate_uploaded_pdf(large_pages_file)

    @patch("quiz.views.extract_mcqs_from_pdf")
    def test_duplicate_sha256_skips_extraction_and_redirects(self, mock_extract):
        pdf_bytes = _make_pdf_bytes(num_pages=2)
        file_hash = hashlib.sha256(pdf_bytes).hexdigest()

        existing = Document.objects.create(
            user=self.user,
            title="Existing Ready PDF",
            file_hash=file_hash,
            status=Document.Status.READY,
            total_questions=5,
        )

        self.client.force_login(self.user)
        uploaded = SimpleUploadedFile("dup.pdf", pdf_bytes, content_type="application/pdf")
        resp = self.client.post(
            reverse("document_upload"),
            {"pdf_file": uploaded},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["duplicate"])
        self.assertEqual(data["id"], str(existing.pk))
        mock_extract.assert_not_called()

    def test_scanned_blank_pdf_marks_failed_with_clear_error_message(self):
        blank_bytes = _make_pdf_bytes(num_pages=1, blank=True)
        self.client.force_login(self.user)
        uploaded = SimpleUploadedFile("scanned.pdf", blank_bytes, content_type="application/pdf")
        with self.settings(GEMINI_API_KEY="dummy-key"):
            resp = self.client.post(
                reverse("document_upload"),
                {"pdf_file": uploaded},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertEqual(data["status"], Document.Status.FAILED)
        self.assertIn("Scanned image-only PDFs", data["error_message"])

    @patch("quiz.views.DAILY_AI_UPLOAD_LIMIT", 10)
    @patch("quiz.views.extract_mcqs_from_pdf")
    def test_upload_rate_limit_returns_429_template(self, mock_extract):
        self.client.force_login(self.user)
        pdf_bytes = _make_pdf_bytes(num_pages=1)

        for i in range(5):
            up = SimpleUploadedFile(f"f{i}.pdf", pdf_bytes + f"%{i}".encode(), content_type="application/pdf")
            resp = self.client.post(
                reverse("document_upload"),
                {"pdf_file": up},
                HTTP_X_FORWARDED_FOR="203.0.113.10",
            )
            self.assertEqual(resp.status_code, 201)

        sixth = SimpleUploadedFile("f6.pdf", pdf_bytes + b"%6", content_type="application/pdf")
        blocked = self.client.post(
            reverse("document_upload"),
            {"pdf_file": sixth},
            HTTP_X_FORWARDED_FOR="203.0.113.10",
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertTemplateUsed(blocked, "429.html")
