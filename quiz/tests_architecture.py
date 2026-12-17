from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from quiz.models import Document, Question, Subject, TestAttempt
from quiz.permissions import grant_organization_license, provision_faculty_user

User = get_user_model()


class ArchitectureAndIdleTimeoutTests(TestCase):
    def setUp(self):
        self.password = "Str0ngPass!2026"
        self.admin = User.objects.create_superuser(email="arch_admin@prepmint.ai", password=self.password)
        self.student = User.objects.create_user(email="arch_student@example.com", password=self.password)

    def test_session_age_and_idle_timeout_middleware_logs_out_after_30_mins(self):
        self.assertEqual(settings.SESSION_COOKIE_AGE, 1800)
        self.assertTrue(settings.SESSION_SAVE_EVERY_REQUEST)

        self.client.force_login(self.student)
        # First request sets last_activity_ts
        resp1 = self.client.get(reverse("dashboard"))
        self.assertEqual(resp1.status_code, 200)

        # Simulate 31 minutes of inactivity
        session = self.client.session
        session["last_activity_ts"] = int((timezone.now() - timedelta(minutes=31)).timestamp())
        session.save()

        resp2 = self.client.get(reverse("dashboard"))
        self.assertRedirects(resp2, f"{reverse('login')}?timeout=1")
        login_page = self.client.get(f"{reverse('login')}?timeout=1")
        self.assertContains(login_page, "30 minutes of inactivity")

    def test_dedicated_student_pages_and_practice_mistakes(self):
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(reverse("upload_pdf_page")).status_code, 200)

        doc = Document.objects.create(user=self.student, title="Past Paper", total_questions=2)
        q1 = Question.objects.create(
            document=doc,
            question_text="Missed question?",
            options={"A": "Wrong", "B": "Right", "C": "No", "D": "Nope"},
            correct_option="B",
        )
        q2 = Question.objects.create(
            document=doc,
            question_text="Correct question?",
            options={"A": "Yes", "B": "No", "C": "Maybe", "D": "None"},
            correct_option="A",
        )
        TestAttempt.objects.create(
            user=self.student,
            document=doc,
            score=1,
            total_questions=2,
            user_answers={str(q1.id): "A", str(q2.id): "A"},
        )

        hist = self.client.get(reverse("test_history"))
        self.assertEqual(hist.status_code, 200)
        self.assertContains(hist, "Practice All My Wrong Questions (1)")

        resp_mistakes = self.client.post(reverse("practice_mistakes"), follow=True)
        self.assertEqual(resp_mistakes.status_code, 200)
        self.assertContains(resp_mistakes, "Missed question?")

    def test_dedicated_faculty_and_founder_pages(self):
        org = grant_organization_license(
            self.admin,
            name="Dedicated Campus",
            code="ded-campus",
            valid_until=timezone.localdate() + timedelta(days=30),
        )
        fac = User.objects.create_user(email="ded_fac@campus.edu", password=self.password)
        provision_faculty_user(self.admin, org, fac)
        subj = Subject.objects.create(name="Networks", slug="ded-networks", organization=org)
        subj.assigned_faculty.add(fac)

        self.client.force_login(fac)
        self.assertEqual(self.client.get(reverse("faculty_overview")).status_code, 200)
        self.assertEqual(self.client.get(reverse("faculty_content")).status_code, 200)
        resp_stu = self.client.get(reverse("faculty_students_overview"))
        self.assertRedirects(resp_stu, reverse("faculty_subject_students", kwargs={"slug": subj.slug}))

        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("founder_overview")).status_code, 200)
        self.assertEqual(self.client.get(reverse("founder_colleges")).status_code, 200)
        self.assertEqual(self.client.get(reverse("founder_faculty")).status_code, 200)
        self.assertEqual(self.client.get(reverse("founder_subjects")).status_code, 200)
        act_resp = self.client.get(reverse("founder_activity") + f"?q={fac.email}")
        self.assertEqual(act_resp.status_code, 200)
        self.assertContains(act_resp, fac.email)
