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

from quiz.models import AuditLog, BankQuestion, Organization, Subject, TestAttempt, UserProfile
from quiz.permissions import grant_organization_license, provision_faculty_user

User = get_user_model()


def _make_pdf_bytes(text: str = "What is 2+2? A) 3 B) 4 C) 5 D) 6") -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


class FounderAndFacultyPortalTests(TestCase):
    def setUp(self):
        self.password = "Str0ngPass!2026"
        self.admin = User.objects.create_superuser(email="founder@prepmint.ai", password=self.password)
        self.student = User.objects.create_user(email="plainstudent@example.com", password=self.password)

    def test_founder_license_and_faculty_provisioning_flow(self):
        self.client.force_login(self.admin)
        valid_until = (timezone.localdate() + timedelta(days=180)).isoformat()

        # 1. Create College License
        resp_lic = self.client.post(
            reverse("founder_create_license"),
            {"name": "NIT Trichy", "max_students": "300", "valid_until": valid_until},
        )
        self.assertRedirects(resp_lic, reverse("founder_hub"))
        org = Organization.objects.get(name="NIT Trichy")
        self.assertEqual(org.max_students, 300)
        self.assertTrue(org.is_active)

        # 2. Toggle License Suspend -> Active
        resp_toggle = self.client.post(reverse("founder_toggle_license", kwargs={"org_id": org.id}))
        self.assertRedirects(resp_toggle, reverse("founder_hub"))
        org.refresh_from_db()
        self.assertFalse(org.is_active)
        self.client.post(reverse("founder_toggle_license", kwargs={"org_id": org.id}))
        org.refresh_from_db()
        self.assertTrue(org.is_active)

        # 3. One-Click Faculty Provisioning with new Subject
        hub_resp = self.client.post(
            reverse("founder_provision_faculty"),
            {
                "full_name": "Prof. Vikram",
                "email": "vikram@nitt.edu",
                "organization_id": str(org.id),
                "new_subject_name": "Compiler Design",
                "category": Subject.Category.TECHNICAL,
            },
            follow=True,
        )
        self.assertEqual(hub_resp.status_code, 200)
        self.assertContains(hub_resp, "vikram@nitt.edu")
        self.assertContains(hub_resp, "New Faculty Credentials Generated")
        self.assertContains(hub_resp, "Compiler Design")

        fac_user = User.objects.get(email="vikram@nitt.edu")
        self.assertEqual(fac_user.profile.role, UserProfile.Role.FACULTY)
        self.assertTrue(fac_user.profile.must_change_password)
        self.assertTrue(AuditLog.objects.filter(action="FACULTY_PROVISIONED", organization=org).exists())

    @patch("quiz.services.pdf_extractor.genai.Client")
    def test_faculty_hub_studio_student_enrollment_and_cross_tenant_404(self, mock_client_cls):
        today = timezone.localdate()
        org_a = grant_organization_license(
            self.admin, name="Campus A", code="campus-a", valid_until=today + timedelta(days=90), max_students=2
        )
        org_b = grant_organization_license(
            self.admin, name="Campus B", code="campus-b", valid_until=today + timedelta(days=90), max_students=50
        )
        fac_a = User.objects.create_user(email="fac_a@campusa.edu", password=self.password)
        fac_b = User.objects.create_user(email="fac_b@campusb.edu", password=self.password)
        provision_faculty_user(self.admin, org_a, fac_a)
        provision_faculty_user(self.admin, org_b, fac_b)

        subj_a = Subject.objects.create(
            name="Algorithms A", slug="campus-a-algo", category=Subject.Category.TECHNICAL, organization=org_a
        )
        subj_a.assigned_faculty.add(fac_a)

        # Student should NOT see Faculty Portal link and gets 403 on /faculty-hub/
        self.client.force_login(self.student)
        dash_stu = self.client.get(reverse("dashboard"))
        self.assertNotContains(dash_stu, "Faculty Portal")
        self.assertEqual(self.client.get(reverse("faculty_hub")).status_code, 403)

        # Faculty A sees Faculty Portal link and assigned subject
        self.client.force_login(fac_a)
        hub_a = self.client.get(reverse("faculty_hub"))
        self.assertEqual(hub_a.status_code, 200)
        self.assertContains(hub_a, "Faculty Portal")
        self.assertContains(hub_a, "Algorithms A")

        # Tab 2: Manual Question Builder
        resp_manual = self.client.post(
            reverse("faculty_add_question", kwargs={"slug": subj_a.slug}),
            {
                "question_text": "What is the time complexity of Merge Sort?",
                "option_a": "O(n)",
                "option_b": "O(n log n)",
                "option_c": "O(n^2)",
                "option_d": "O(1)",
                "correct_option": "B",
                "explanation": "Divide and conquer with linear merge.",
            },
        )
        self.assertRedirects(resp_manual, reverse("faculty_hub"))
        self.assertEqual(BankQuestion.objects.filter(subject=subj_a).count(), 1)

        # Tab 1: AI PDF Extractor (100 MB limit for faculty)
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = SimpleNamespace(
            text=json.dumps(
                {
                    "subject": "Algorithms A",
                    "questions": [
                        {
                            "question": "Which traversal visits BST nodes in sorted order?",
                            "options": {"A": "Preorder", "B": "Inorder", "C": "Postorder", "D": "BFS"},
                            "correct_option": "B",
                            "explanation": "Left-Root-Right.",
                        }
                    ],
                }
            )
        )
        mock_client_cls.return_value = mock_client
        with self.settings(GEMINI_API_KEY="test-key"):
            pdf_file = SimpleUploadedFile("algo.pdf", _make_pdf_bytes(), content_type="application/pdf")
            resp_pdf = self.client.post(
                reverse("faculty_upload_pdf", kwargs={"slug": subj_a.slug}),
                {"pdf_file": pdf_file},
            )
        self.assertRedirects(resp_pdf, reverse("faculty_hub"))
        self.assertEqual(BankQuestion.objects.filter(subject=subj_a).count(), 2)

        # Bulk Student Enrollment + Credentials CSV + Cap Check (max_students=2)
        resp_enroll = self.client.post(
            reverse("faculty_subject_students", kwargs={"slug": subj_a.slug}),
            {"emails_text": "s1@campusa.edu\ns2@campusa.edu"},
        )
        self.assertRedirects(resp_enroll, reverse("faculty_subject_students", kwargs={"slug": subj_a.slug}))
        self.assertEqual(subj_a.enrolled_students.count(), 2)

        csv_resp = self.client.get(
            reverse("faculty_subject_students", kwargs={"slug": subj_a.slug}) + "?download_creds=1"
        )
        self.assertEqual(csv_resp.status_code, 200)
        csv_rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8"))))
        self.assertEqual(len(csv_rows), 3)  # header + 2 new students

        # Exceeding max_students=2 is blocked cleanly
        self.client.post(
            reverse("faculty_subject_students", kwargs={"slug": subj_a.slug}),
            {"emails_text": "s3@campusa.edu"},
        )
        self.assertEqual(subj_a.enrolled_students.count(), 2)

        # Cross-tenant isolation: Faculty B gets 404 on Org A's subject
        self.client.force_login(fac_b)
        self.assertEqual(
            self.client.get(reverse("faculty_subject_students", kwargs={"slug": subj_a.slug})).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("faculty_add_question", kwargs={"slug": subj_a.slug}),
                {"question_text": "Hack?", "option_a": "1", "option_b": "2", "option_c": "3", "option_d": "4", "correct_option": "A"},
            ).status_code,
            404,
        )

    def test_enrolled_student_dashboard_and_audit_log_card(self):
        today = timezone.localdate()
        org = grant_organization_license(
            self.admin, name="IIT Delhi", code="iit-delhi", valid_until=today + timedelta(days=90), max_students=50
        )
        fac = User.objects.create_user(email="prof@iitd.ac.in", full_name="Prof. Rao", password=self.password)
        provision_faculty_user(self.admin, org, fac)
        subj = Subject.objects.create(
            name="Machine Learning", slug="iitd-ml", category=Subject.Category.TECHNICAL, organization=org
        )
        subj.assigned_faculty.add(fac)
        BankQuestion.objects.create(
            subject=subj,
            question_hash="hash_ml_1",
            question_text="What is gradient descent?",
            options={"A": "Optimizer", "B": "Loss", "C": "Layer", "D": "Activation"},
            correct_option="A",
        )

        # Enroll student
        stu = User.objects.create_user(email="learner@iitd.ac.in", password=self.password)
        from quiz.permissions import enroll_students_in_subject
        enroll_students_in_subject(self.admin, subj, [stu])
        TestAttempt.objects.create(user=stu, subject=subj, score=1, total_questions=1)

        self.client.force_login(stu)
        dash = self.client.get(reverse("dashboard"))
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, "My College Courses (IIT Delhi)")
        self.assertContains(dash, "Machine Learning")
        self.assertContains(dash, "Prof. Rao")
        self.assertContains(dash, "Best Accuracy: 100.0%")
        self.assertContains(dash, "Start College Test")

        # Public /subjects/ NEVER leaks private college subjects (even for enrolled students)
        self.assertNotContains(self.client.get(reverse("subjects_list")), "Machine Learning")
        self.client.force_login(self.student)
        self.assertNotContains(self.client.get(reverse("subjects_list")), "Machine Learning")

        # Founder Hub shows Recent Security & Activity Audit Log
        self.client.force_login(self.admin)
        hub = self.client.get(reverse("founder_hub"))
        self.assertContains(hub, "Recent Security &amp; Activity Audit Log")
        self.assertContains(hub, "STUDENT_BATCH_ENROLLED")
