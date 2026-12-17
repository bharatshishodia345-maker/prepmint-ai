import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import fitz
from django.contrib.auth import get_user_model
from django.test import TestCase

from quiz.models import Document, Question
from quiz.services.pdf_extractor import (
    GEMINI_MODEL,
    PDFExtractionError,
    extract_mcqs_from_pdf,
    iter_page_chunks,
)

User = get_user_model()


def _create_sample_pdf(path: Path, num_pages: int = 12) -> None:
    doc = fitz.open()
    for i in range(num_pages):
        page = doc.new_page()
        if i == num_pages - 1:
            page.insert_text((72, 72), "Answer Key\n1. B\n2. A\n3. D")
        else:
            page.insert_text((72, 72), f"Page {i + 1} sample question content")
    doc.save(path)
    doc.close()


class PDFExtractorTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="pdfuser@example.com", password="Str0ngPass!2026")
        self.document = Document.objects.create(user=self.user, title="Algorithms PDF")

    def test_iter_page_chunks_sliding_window(self):
        self.assertEqual(list(iter_page_chunks(12, chunk_size=10, overlap=1)), [(0, 10), (9, 12)])
        self.assertEqual(list(iter_page_chunks(5, chunk_size=10, overlap=1)), [(0, 5)])

    def test_rejects_invalid_magic_bytes_and_deletes_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_file = Path(tmpdir) / "fake.pdf"
            bad_file.write_bytes(b"NOT_A_PDF_CONTENT")

            with self.assertRaises(PDFExtractionError):
                extract_mcqs_from_pdf(self.document, bad_file, client=MagicMock())

            self.document.refresh_from_db()
            self.assertEqual(self.document.status, Document.Status.FAILED)
            self.assertFalse(bad_file.exists())

    def test_rejects_oversized_pdf_and_deletes_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_file = Path(tmpdir) / "large.pdf"
            _create_sample_pdf(pdf_file, num_pages=1)

            with patch("quiz.services.pdf_extractor.MAX_PDF_SIZE_BYTES", 10):
                with self.assertRaises(PDFExtractionError):
                    extract_mcqs_from_pdf(self.document, pdf_file, client=MagicMock())

            self.document.refresh_from_db()
            self.assertEqual(self.document.status, Document.Status.FAILED)
            self.assertFalse(pdf_file.exists())

    def test_sliding_window_chunking_dedup_and_bulk_insert(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_file = Path(tmpdir) / "sample_12_pages.pdf"
            _create_sample_pdf(pdf_file, num_pages=12)

            chunk1_payload = [
                {
                    "question": "What is the time complexity of binary search?",
                    "options": {"A": "O(n)", "B": "O(log n)", "C": "O(n^2)", "D": "O(1)"},
                    "correct_option": "B",
                    "explanation": "Halves search space each step.",
                },
                {
                    "question": "Which data structure uses FIFO ordering?",
                    "options": {"A": "Queue", "B": "Stack", "C": "Tree", "D": "Graph"},
                    "correct_option": "A",
                    "explanation": "First-In-First-Out.",
                },
            ]
            chunk2_payload = [
                # Duplicate of Q2 with different casing/whitespace
                {
                    "question": "  which data structure uses   fifo ordering? ",
                    "options": {"A": "Queue", "B": "Stack", "C": "Tree", "D": "Graph"},
                    "correct_option": "A",
                    "explanation": "Duplicate across overlap.",
                },
                {
                    "question": "Which traversal visits root before children?",
                    "options": {"A": "Inorder", "B": "Postorder", "C": "Level", "D": "Preorder"},
                    "correct_option": "D",
                    "explanation": "Preorder visits root first.",
                },
            ]

            mock_client = MagicMock()
            mock_client.models.generate_content.side_effect = [
                SimpleNamespace(parsed=chunk1_payload, text=""),
                SimpleNamespace(parsed=chunk2_payload, text=""),
            ]

            created = extract_mcqs_from_pdf(self.document, pdf_file, client=mock_client)

            self.assertEqual(mock_client.models.generate_content.call_count, 2)
            for call in mock_client.models.generate_content.call_args_list:
                self.assertEqual(call.kwargs["model"], GEMINI_MODEL)

            self.assertEqual(len(created), 3)
            self.assertEqual(Question.objects.filter(document=self.document).count(), 3)

            self.document.refresh_from_db()
            self.assertEqual(self.document.status, Document.Status.READY)
            self.assertEqual(self.document.total_questions, 3)
            self.assertFalse(pdf_file.exists())

    def test_llm_failure_marks_document_failed_and_deletes_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_file = Path(tmpdir) / "fail.pdf"
            _create_sample_pdf(pdf_file, num_pages=2)

            mock_client = MagicMock()
            mock_client.models.generate_content.side_effect = RuntimeError("Gemini API error")

            with self.assertRaises(PDFExtractionError):
                extract_mcqs_from_pdf(self.document, pdf_file, client=mock_client)

            self.document.refresh_from_db()
            self.assertEqual(self.document.status, Document.Status.FAILED)
            self.assertEqual(Question.objects.filter(document=self.document).count(), 0)
            self.assertFalse(pdf_file.exists())
