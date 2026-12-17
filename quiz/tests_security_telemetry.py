from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from quiz.models import Document, Question, Subject, TestAttempt, UserProfile
from quiz.services.grader import grade_attempt

User = get_user_model()


class SecurityHardeningTests(TestCase):
    def setUp(self):
        cache.clear()
        self.password = "Str0ngPass!2026"
        self.user = User.objects.create_user(email="sec@example.com", password=self.password)

    def test_admin_url_obscured(self):
        old_admin = self.client.get("/admin/")
        self.assertEqual(old_admin.status_code, 404)

        new_admin = self.client.get("/prepmint-vault-99/login/")
        self.assertEqual(new_admin.status_code, 200)

    def test_security_headers_present_on_responses(self):
        resp = self.client.get(reverse("landing"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp["X-Frame-Options"], "DENY")
        self.assertEqual(resp["Referrer-Policy"], "strict-origin-when-cross-origin")
        self.assertEqual(resp["Permissions-Policy"], "geolocation=(), microphone=(), camera=()")
        csp = resp["Content-Security-Policy"]
        self.assertIn("'self'", csp)
        self.assertIn("https://cdn.tailwindcss.com", csp)
        self.assertIn("https://cdn.jsdelivr.net", csp)
        self.assertIn("https://fonts.googleapis.com", csp)
        self.assertIn("https://fonts.gstatic.com", csp)

    def test_cookie_and_browser_security_settings(self):
        self.assertTrue(settings.SESSION_COOKIE_HTTPONLY)
        self.assertTrue(settings.CSRF_COOKIE_HTTPONLY)
        self.assertEqual(settings.SESSION_COOKIE_SAMESITE, "Lax")
        self.assertTrue(settings.SECURE_BROWSER_XSS_FILTER)

    def test_login_rate_limit_blocks_after_five_posts(self):
        login_url = reverse("login")
        for _ in range(5):
            resp = self.client.post(
                login_url,
                {"username": "sec@example.com", "password": "wrong-password"},
                REMOTE_ADDR="10.10.10.50",
            )
            self.assertEqual(resp.status_code, 200)

        blocked = self.client.post(
            login_url,
            {"username": "sec@example.com", "password": "wrong-password"},
            REMOTE_ADDR="10.10.10.50",
        )
        self.assertEqual(blocked.status_code, 429)

    def test_signup_rate_limit_blocks_after_five_posts(self):
        signup_url = reverse("signup")
        for idx in range(5):
            resp = self.client.post(
                signup_url,
                {
                    "email": f"bad{idx}@example.com",
                    "password1": "short",
                    "password2": "mismatch",
                },
                REMOTE_ADDR="10.10.10.51",
            )
            self.assertEqual(resp.status_code, 200)

        blocked = self.client.post(
            signup_url,
            {
                "email": "bad5@example.com",
                "password1": "short",
                "password2": "mismatch",
            },
            REMOTE_ADDR="10.10.10.51",
        )
        self.assertEqual(blocked.status_code, 429)


class TelemetryAndMultiExamTests(TestCase):
    def setUp(self):
        cache.clear()
        self.password = "Str0ngPass!2026"
        self.user = User.objects.create_user(email="mluser@example.com", password=self.password)

    def test_user_profile_auto_created_via_signal(self):
        profile = UserProfile.objects.get(user=self.user)
        self.assertEqual(profile.plan_tier, UserProfile.PlanTier.FREE)
        self.assertEqual(profile.total_logins, 1)
        self.assertEqual(profile.total_tests_taken, 0)
        self.assertEqual(profile.total_questions_solved, 0)
        self.assertEqual(profile.average_accuracy, 0.0)

    def test_login_increments_total_logins_and_telemetry_updates_on_grade(self):
        self.client.post(
            reverse("login"),
            {"email": self.user.email, "password": self.password},
            REMOTE_ADDR="10.10.10.60",
        )
        profile = UserProfile.objects.get(user=self.user)
        self.assertEqual(profile.total_logins, 2)

        doc = Document.objects.create(user=self.user, title="Telemetry Doc", total_questions=2)
        q1 = Question.objects.create(
            document=doc,
            question_text="Q1?",
            options={"A": "1", "B": "2", "C": "3", "D": "4"},
            correct_option="A",
        )
        q2 = Question.objects.create(
            document=doc,
            question_text="Q2?",
            options={"A": "1", "B": "2", "C": "3", "D": "4"},
            correct_option="B",
        )
        result = grade_attempt(
            document=doc,
            user=self.user,
            submitted_answers={str(q1.id): "A", str(q2.id): "C"},
            negative_marking=0.25,
        )
        self.assertEqual(result.attempt.negative_marking, 0.25)
        self.assertEqual(result.attempt.net_score, 0.75)

        profile.refresh_from_db()
        self.assertEqual(profile.total_tests_taken, 1)
        self.assertEqual(profile.total_questions_solved, 2)
        self.assertEqual(profile.average_accuracy, 50.0)

    def test_last_active_at_throttled_to_five_minutes(self):
        self.client.force_login(self.user)
        stale_time = timezone.now() - timedelta(minutes=10)
        UserProfile.objects.filter(user=self.user).update(last_active_at=stale_time)

        # First request updates last_active_at and sets session throttle
        self.client.get(reverse("dashboard"))
        profile = UserProfile.objects.get(user=self.user)
        first_active = profile.last_active_at
        self.assertGreater(first_active, stale_time)

        # Second immediate request is throttled (does not rewrite DB)
        sentinel_time = first_active - timedelta(seconds=30)
        UserProfile.objects.filter(user=self.user).update(last_active_at=sentinel_time)
        self.client.get(reverse("dashboard"))
        profile.refresh_from_db()
        self.assertEqual(profile.last_active_at, sentinel_time)

    def test_seed_bank_multi_exam_categories(self):
        call_command("seed_bank")
        self.assertTrue(Subject.objects.filter(category=Subject.Category.SSC_GOVT).count() >= 3)
        self.assertTrue(Subject.objects.filter(category=Subject.Category.BANKING).count() >= 1)
        self.assertTrue(Subject.objects.filter(category=Subject.Category.TECHNICAL).count() >= 3)
        for slug in [
            "ssc-cgl-quantitative-aptitude",
            "ssc-cgl-general-awareness",
            "ssc-cgl-reasoning-english",
            "banking-ibps-sbi-prelims",
            "dbms",
            "operating-systems",
            "python-data-structures",
        ]:
            subj = Subject.objects.get(slug=slug)
            self.assertGreaterEqual(subj.bank_questions.count(), 12)
