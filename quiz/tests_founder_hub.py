import csv
import io
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pymupdf
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from quiz.models import BankQuestion, Subject, UserProfile
from quiz.validators import PDFValidationError, validate_uploaded_pdf

User = get_user_model()


def _make_pdf_bytes(num_pages: int = 2, text_prefix: str = "Sample MCQ Question") -> bytes:
    doc = pymupdf.open()
    for i in range(num_pages):
        page = doc.new_page()
        page.insert_text((72, 72), f"{text_prefix} page {i + 1}\nA) Opt1 B) Opt2 C) Opt3 D) Opt4")
    data = doc.tobytes()
    doc.close()
    return data


class FounderHubTests(TestCase):
    def setUp(self):
        self.password = "Str0ngPass!2026"
        self.student = User.objects.create_user(email="student@example.com", password=self.password)
        self.founder = User.objects.create_superuser(email="founder@example.com", password=self.password)

    def test_founder_hub_restricted_to_superuser(self):
        # Anonymous -> redirected to login
        resp_anon = self.client.get(reverse("founder_hub"))
        self.assertEqual(resp_anon.status_code, 302)

        # Standard user -> redirected (cannot access founder_hub) and no Founder Hub nav link
        self.client.force_login(self.student)
        resp_student = self.client.get(reverse("founder_hub"))
        self.assertEqual(resp_student.status_code, 302)

        dash_student = self.client.get(reverse("dashboard"))
        self.assertNotContains(dash_student, "Founder Hub")

        # Superuser -> 200 OK and sees Founder Hub nav link
        self.client.force_login(self.founder)
        resp_founder = self.client.get(reverse("founder_hub"))
        self.assertEqual(resp_founder.status_code, 200)
        self.assertContains(resp_founder, "Founder Hub")
        self.assertContains(resp_founder, "Export User Telemetry CSV")

    def test_user_segmentation_and_ml_csv_export(self):
        now = timezone.now()
        # Power user: active within 3 days and >= 3 tests
        UserProfile.objects.filter(user=self.student).update(
            last_active_at=now - timedelta(days=1),
            total_tests_taken=4,
            total_questions_solved=40,
            average_accuracy=82.5,
        )
        # Churn risk user: inactive > 7 days
        dormant = User.objects.create_user(email="dormant@example.com", password=self.password)
        UserProfile.objects.filter(user=dormant).update(
            last_active_at=now - timedelta(days=12),
            total_tests_taken=1,
        )

        self.client.force_login(self.founder)
        hub_resp = self.client.get(reverse("founder_hub"))
        self.assertContains(hub_resp, "Power User")
        self.assertContains(hub_resp, "Churn Risk")

        csv_resp = self.client.get(reverse("founder_export_ml_csv"))
        self.assertEqual(csv_resp.status_code, 200)
        self.assertEqual(csv_resp["Content-Type"], "text/csv")

        rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8"))))
        self.assertEqual(
            rows[0],
            [
                "user_id",
                "days_since_signup",
                "days_since_last_active",
                "total_logins",
                "total_tests",
                "total_questions_solved",
                "avg_accuracy",
                "engagement_label",
            ],
        )
        labels_by_id = {r[0]: r[7] for r in rows[1:]}
        self.assertEqual(labels_by_id[str(self.student.id)], "power_user")
        self.assertEqual(labels_by_id[str(dormant.id)], "churn_risk")

    def test_role_based_page_limits(self):
        pdf_65_bytes = _make_pdf_bytes(num_pages=65)
        upload_65_std = SimpleUploadedFile("book65.pdf", pdf_65_bytes, content_type="application/pdf")
        with self.assertRaises(PDFValidationError):
            validate_uploaded_pdf(upload_65_std, is_superuser=False)

        upload_65_admin = SimpleUploadedFile("book65.pdf", pdf_65_bytes, content_type="application/pdf")
        validated = validate_uploaded_pdf(upload_65_admin, is_superuser=True)
        try:
            self.assertEqual(validated.page_count, 65)
        finally:
            validated.temp_path.unlink(missing_ok=True)

    @patch("quiz.services.pdf_extractor.genai.Client")
    def test_founder_bulk_upload_publishes_deduplicated_bank_questions(self, mock_client_cls):
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = SimpleNamespace(
            text=json.dumps(
                {
                    "subject": "SSC CGL Tier-2",
                    "questions": [
                        {
                            "question": "What is 15% of 200?",
                            "options": {"A": "20", "B": "25", "C": "30", "D": "35"},
                            "correct_option": "C",
                            "explanation": "0.15 * 200 = 30.",
                        },
                        {
                            "question": "What is 15% of 200?",
                            "options": {"A": "20", "B": "25", "C": "30", "D": "35"},
                            "correct_option": "C",
                            "explanation": "Duplicate should be skipped.",
                        },
                    ],
                }
            )
        )
        mock_client_cls.return_value = mock_client

        self.client.force_login(self.founder)
        with self.settings(GEMINI_API_KEY="test-key"):
            pdf_file = SimpleUploadedFile(
                "ssc_mega.pdf",
                _make_pdf_bytes(num_pages=2),
                content_type="application/pdf",
            )
            resp = self.client.post(
                reverse("founder_bulk_upload"),
                {
                    "new_subject_name": "SSC CGL Tier-2 Maths",
                    "category": Subject.Category.SSC_GOVT,
                    "pdf_file": pdf_file,
                },
            )

        self.assertRedirects(resp, reverse("founder_hub"))
        subj = Subject.objects.get(name="SSC CGL Tier-2 Maths")
        self.assertEqual(subj.category, Subject.Category.SSC_GOVT)
        self.assertEqual(BankQuestion.objects.filter(subject=subj).count(), 1)
