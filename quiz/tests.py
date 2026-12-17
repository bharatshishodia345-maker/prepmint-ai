import uuid

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse

from .models import Document, Question, TestAttempt

User = get_user_model()


class QuizModelsAndAuthorizationTests(TestCase):
    def setUp(self):
        self.password = "Str0ngPass!2026"
        self.owner = User.objects.create_user(email="owner@example.com", password=self.password)
        self.other = User.objects.create_user(email="other@example.com", password=self.password)

        self.doc = Document.objects.create(
            user=self.owner,
            title="Private Kernel Notes 999",
            status=Document.Status.READY,
            total_questions=2,
        )
        self.q1 = Question.objects.create(
            document=self.doc,
            question_text="What schedules processes on a CPU?",
            options={"A": "Linker", "B": "Scheduler", "C": "Assembler", "D": "Loader"},
            correct_option="B",
            explanation="The OS scheduler assigns CPU time to runnable processes.",
        )
        self.q2 = Question.objects.create(
            document=self.doc,
            question_text="Which structure stores page translations?",
            options={"A": "Page table", "B": "Stack", "C": "Heap", "D": "Pipe"},
            correct_option="A",
        )
        self.attempt = TestAttempt.objects.create(
            user=self.owner,
            document=self.doc,
            mode=TestAttempt.Mode.EXAM,
            score=2,
            total_questions=2,
            time_taken_seconds=45,
            user_answers={str(self.q1.id): "B", str(self.q2.id): "A"},
        )

    def test_uuid_primary_keys_and_composite_index(self):
        self.assertIsInstance(self.doc.id, uuid.UUID)
        self.assertIsInstance(self.attempt.id, uuid.UUID)
        index_names = {idx.name for idx in Document._meta.indexes}
        self.assertIn("idx_doc_user_created_desc", index_names)

    def test_question_options_validator_rejects_invalid_keys(self):
        bad_q = Question(
            document=self.doc,
            question_text="Invalid options test",
            options={"A": "One", "B": "Two"},
            correct_option="A",
        )
        with self.assertRaises(ValidationError):
            bad_q.full_clean()

    def test_other_user_gets_404_on_document_and_attempt(self):
        self.client.force_login(self.other)

        dash_resp = self.client.get(reverse("dashboard"))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertNotContains(dash_resp, self.doc.title)

        doc_resp = self.client.get(reverse("document_detail", kwargs={"pk": self.doc.pk}))
        self.assertEqual(doc_resp.status_code, 404)

        start_get = self.client.get(reverse("start_test", kwargs={"doc_id": self.doc.pk}))
        self.assertEqual(start_get.status_code, 404)

        before_count = TestAttempt.objects.count()
        submit_post = self.client.post(
            reverse("submit_test", kwargs={"doc_id": self.doc.pk}),
            {f"question_{self.q1.id}": "B"},
        )
        self.assertEqual(submit_post.status_code, 404)
        self.assertEqual(TestAttempt.objects.count(), before_count)

        attempt_resp = self.client.get(reverse("attempt_result", kwargs={"attempt_id": self.attempt.pk}))
        self.assertEqual(attempt_resp.status_code, 404)

    def test_owner_can_take_test_and_view_attempt(self):
        self.client.force_login(self.owner)

        resp = self.client.post(
            reverse("submit_test", kwargs={"doc_id": self.doc.pk}),
            {
                f"question_{self.q1.id}": "B",
                f"question_{self.q2.id}": "C",
                "time_taken_seconds": "62",
            },
        )
        latest = TestAttempt.objects.filter(user=self.owner).order_by("-created_at").first()
        self.assertRedirects(resp, reverse("attempt_result", kwargs={"attempt_id": latest.pk}))
        self.assertEqual(latest.score, 1)
        self.assertEqual(latest.total_questions, 2)
        self.assertEqual(latest.time_taken_seconds, 62)

    def test_csrf_enforced_on_quiz_post_endpoints(self):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.owner)

        resp_submit = csrf_client.post(
            reverse("submit_test", kwargs={"doc_id": self.doc.pk}),
            {f"question_{self.q1.id}": "B"},
        )
        self.assertEqual(resp_submit.status_code, 403)

        resp_del = csrf_client.post(reverse("delete_document", kwargs={"doc_id": self.doc.pk}))
        self.assertEqual(resp_del.status_code, 403)
