import hashlib
import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pymupdf
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from quiz.models import BankQuestion, Document, Question, Subject, TestAttempt

User = get_user_model()


def _make_pdf(text: str = "Sample PDF content") -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    buf = io.BytesIO()
    doc.save(buf)
    doc.close()
    return buf.getvalue()


class SubjectBankAndGlobalCacheTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        call_command("createcachetable", verbosity=0)

    def setUp(self):
        cache.clear()
        self.user_a = User.objects.create_user(email="user_a@example.com", password="Str0ngPass!2026")
        self.user_b = User.objects.create_user(email="user_b@example.com", password="Str0ngPass!2026")

    def test_seed_bank_populates_7_subjects_and_95_questions_idempotently(self):
        call_command("seed_bank")
        self.assertEqual(Subject.objects.count(), 7)
        self.assertEqual(BankQuestion.objects.count(), 95)

        # Re-running seed_bank is idempotent
        call_command("seed_bank")
        self.assertEqual(Subject.objects.count(), 7)
        self.assertEqual(BankQuestion.objects.count(), 95)

    @patch("quiz.views.extract_mcqs_from_pdf")
    def test_global_sha256_cache_clones_across_users_and_enforces_daily_limit(self, mock_extract):
        pdf_bytes = _make_pdf("Shared OS Notes")
        file_hash = hashlib.sha256(pdf_bytes).hexdigest()

        source_doc = Document.objects.create(
            user=self.user_a,
            title="OS Shared",
            file_hash=file_hash,
            status=Document.Status.READY,
            total_questions=1,
        )
        Question.objects.create(
            document=source_doc,
            question_text="What is a semaphore?",
            options={"A": "Lock", "B": "Timer", "C": "Bus", "D": "Cache"},
            correct_option="A",
            explanation="Synchronization primitive.",
        )

        # User B uploads the exact same PDF -> cloned in 0ms, 0 Gemini calls, 0 quota used
        self.client.force_login(self.user_b)
        up = SimpleUploadedFile("os_copy.pdf", pdf_bytes, content_type="application/pdf")
        resp = self.client.post(reverse("document_upload"), {"pdf_file": up})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["duplicate"])
        mock_extract.assert_not_called()

        cloned = Document.objects.get(pk=data["id"])
        self.assertEqual(cloned.user, self.user_b)
        self.assertTrue(cloned.is_cached_clone)
        self.assertEqual(cloned.questions.count(), 1)

        # Simulate 3 non-cached AI extractions today for User B -> 4th new PDF blocked with 429
        for i in range(3):
            Document.objects.create(
                user=self.user_b,
                title=f"AI Doc {i}",
                file_hash=f"hash_{i}",
                is_cached_clone=False,
                status=Document.Status.READY,
            )

        new_up = SimpleUploadedFile("brand_new.pdf", _make_pdf("Brand new content"), content_type="application/pdf")
        quota_resp = self.client.post(reverse("document_upload"), {"pdf_file": new_up})
        self.assertEqual(quota_resp.status_code, 429)

    def test_subject_bank_test_flow_and_ai_tutor(self):
        call_command("seed_bank")
        self.client.force_login(self.user_a)

        # /subjects/
        list_resp = self.client.get(reverse("subjects_list"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, "DBMS")
        self.assertContains(list_resp, "15 Unique MCQs")

        # /subjects/dbms/configure/
        cfg_resp = self.client.post(
            reverse("configure_subject_test", kwargs={"slug": "dbms"}),
            {"question_count": "5", "test_mode": "practice", "shuffle": "on"},
        )
        self.assertRedirects(cfg_resp, reverse("start_subject_test", kwargs={"slug": "dbms"}))

        # /subjects/dbms/start/
        start_resp = self.client.get(reverse("start_subject_test", kwargs={"slug": "dbms"}))
        self.assertEqual(start_resp.status_code, 200)
        q_json = start_resp.context["questions_json"]
        self.assertEqual(len(q_json), 5)

        # /subjects/dbms/submit/
        submitted = {str(item["id"]): "A" for item in q_json}
        submit_resp = self.client.post(
            reverse("submit_subject_test", kwargs={"slug": "dbms"}),
            {"answers_json": json.dumps(submitted), "time_taken_seconds": "42"},
        )
        attempt = TestAttempt.objects.filter(user=self.user_a, subject__slug="dbms").latest("created_at")
        self.assertRedirects(submit_resp, reverse("attempt_result", kwargs={"attempt_id": attempt.pk}))
        self.assertEqual(attempt.total_questions, 5)

        # Side-Panel AI Tutor for BankQuestion
        first_bq = BankQuestion.objects.get(pk=q_json[0]["id"])
        with patch("quiz.services.tutor.genai.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.models.generate_content.return_value = SimpleNamespace(text="Bank explanation")
            mock_client_cls.return_value = mock_client

            tutor_resp = self.client.post(
                reverse("explain_question_api"),
                data=json.dumps({"question_id": first_bq.id, "source": "bank", "mode": "explain"}),
                content_type="application/json",
            )
            self.assertEqual(tutor_resp.status_code, 200)
            self.assertTrue(tutor_resp.json()["cached"])  # seed_bank already populated explanation!
