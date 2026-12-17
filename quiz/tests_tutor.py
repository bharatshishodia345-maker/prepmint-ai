import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse

from quiz.models import Document, Question, TestAttempt

User = get_user_model()


class AITutorAPITests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        call_command("createcachetable", verbosity=0)

    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user(
            email="tutor_owner@example.com",
            full_name="Aarav",
            password="Str0ngPass!2026",
        )
        self.other = User.objects.create_user(
            email="tutor_other@example.com",
            password="Str0ngPass!2026",
        )
        self.doc = Document.objects.create(
            user=self.owner,
            title="DBMS Concepts",
            status=Document.Status.READY,
            total_questions=1,
        )
        self.question = Question.objects.create(
            document=self.doc,
            question_text="Which normal form eliminates transitive dependency?",
            options={"A": "1NF", "B": "2NF", "C": "3NF", "D": "BCNF"},
            correct_option="C",
            explanation="",
        )
        self.url = reverse("explain_question_api")

    def test_requires_login_and_csrf(self):
        anon_resp = self.client.post(
            self.url,
            data=json.dumps({"question_id": self.question.id, "mode": "explain"}),
            content_type="application/json",
        )
        self.assertEqual(anon_resp.status_code, 302)

        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.owner)
        csrf_resp = csrf_client.post(
            self.url,
            data=json.dumps({"question_id": self.question.id, "mode": "explain"}),
            content_type="application/json",
        )
        self.assertEqual(csrf_resp.status_code, 403)

    @patch("quiz.services.tutor.genai.Client")
    def test_other_user_gets_404_and_no_gemini_call(self, mock_client_cls):
        self.client.force_login(self.other)
        resp = self.client.post(
            self.url,
            data=json.dumps({"question_id": self.question.id, "mode": "explain"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 404)
        mock_client_cls.assert_not_called()

    @patch("quiz.services.tutor.genai.Client")
    def test_explain_caches_in_db_for_o1_repeat_lookup(self, mock_client_cls):
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = SimpleNamespace(
            text="**3NF** removes transitive dependency. Trick: *3 = No Transit*!"
        )
        mock_client_cls.return_value = mock_client

        self.client.force_login(self.owner)
        with self.settings(GEMINI_API_KEY="test-key"):
            first_resp = self.client.post(
                self.url,
                data=json.dumps({"question_id": self.question.id, "mode": "explain"}),
                content_type="application/json",
            )
            self.assertEqual(first_resp.status_code, 200)
            first_data = first_resp.json()
            self.assertFalse(first_data["cached"])
            self.assertIn("3NF", first_data["explanation"])
            self.assertEqual(mock_client.models.generate_content.call_count, 1)
            self.assertEqual(
                mock_client.models.generate_content.call_args.kwargs["model"],
                "gemini-3.5-flash-lite",
            )

            # Second call hits Question.explanation cache in O(1) with zero API calls
            second_resp = self.client.post(
                self.url,
                data=json.dumps({"question_id": self.question.id, "mode": "explain"}),
                content_type="application/json",
            )
            self.assertEqual(second_resp.status_code, 200)
            second_data = second_resp.json()
            self.assertTrue(second_data["cached"])
            self.assertEqual(second_data["explanation"], first_data["explanation"])
            self.assertEqual(mock_client.models.generate_content.call_count, 1)

        self.question.refresh_from_db()
        self.assertEqual(self.question.explanation, first_data["explanation"])

    @patch("quiz.services.tutor.genai.Client")
    def test_trick_and_followup_bypass_cache_without_overwriting_explanation(self, mock_client_cls):
        self.question.explanation = "Cached explanation"
        self.question.save(update_fields=["explanation"])

        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = SimpleNamespace(
            text="- **Trick**: Remember 3NF = 3rd wheel removed."
        )
        mock_client_cls.return_value = mock_client

        self.client.force_login(self.owner)
        with self.settings(GEMINI_API_KEY="test-key"):
            resp = self.client.post(
                self.url,
                data=json.dumps({
                    "question_id": self.question.id,
                    "mode": "trick",
                    "user_query": "Why not BCNF?",
                }),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["cached"])
        self.question.refresh_from_db()
        self.assertEqual(self.question.explanation, "Cached explanation")

    def test_drawer_present_in_test_player_and_result_review(self):
        self.client.force_login(self.owner)

        player_resp = self.client.get(reverse("start_test", kwargs={"doc_id": self.doc.pk}))
        self.assertEqual(player_resp.status_code, 200)
        self.assertContains(player_resp, "Ask Gemini Tutor")
        self.assertContains(player_resp, f"Active for {self.owner.email}")

        attempt = TestAttempt.objects.create(
            user=self.owner,
            document=self.doc,
            score=0,
            total_questions=1,
            user_answers={str(self.question.id): "A"},
        )
        review_resp = self.client.get(reverse("attempt_result", kwargs={"attempt_id": attempt.pk}))
        self.assertEqual(review_resp.status_code, 200)
        self.assertContains(review_resp, "Explain with Gemini")
        self.assertContains(review_resp, f"Active for {self.owner.email}")
