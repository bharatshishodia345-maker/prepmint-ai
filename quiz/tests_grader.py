import json

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from quiz.models import Document, Question, TestAttempt
from quiz.services.grader import select_question_ids

User = get_user_model()


class TestGenerationAndGradingTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        call_command("createcachetable", verbosity=0)

    def setUp(self):
        self.owner = User.objects.create_user(email="grader_owner@example.com", password="Str0ngPass!2026")
        self.other = User.objects.create_user(email="grader_other@example.com", password="Str0ngPass!2026")

        self.doc = Document.objects.create(
            user=self.owner,
            title="Computer Networks",
            status=Document.Status.READY,
            total_questions=15,
        )
        self.questions = [
            Question.objects.create(
                document=self.doc,
                question_text=f"Network Question {i}?",
                options={"A": "TCP", "B": "UDP", "C": "IP", "D": "HTTP"},
                correct_option="A" if i % 2 == 0 else "C",
                explanation=f"Explanation for question {i}.",
            )
            for i in range(15)
        ]

    def test_select_question_ids_fisher_yates_and_unshuffled(self):
        all_ids = [q.id for q in self.questions]

        unshuffled = select_question_ids(all_ids, count=10, shuffle=False)
        self.assertEqual(unshuffled, all_ids[:10])

        shuffled = select_question_ids(all_ids, count=10, shuffle=True)
        self.assertEqual(len(shuffled), 10)
        self.assertEqual(len(set(shuffled)), 10)
        self.assertTrue(set(shuffled).issubset(set(all_ids)))

        all_selected = select_question_ids(all_ids, count=None, shuffle=True)
        self.assertEqual(set(all_selected), set(all_ids))

    def test_configure_test_404_for_other_user(self):
        self.client.force_login(self.other)
        resp = self.client.get(reverse("configure_test", kwargs={"doc_id": self.doc.pk}))
        self.assertEqual(resp.status_code, 404)

    def test_configure_render_json_and_grade_only_incorrect_in_review(self):
        self.client.force_login(self.owner)

        config_resp = self.client.post(
            reverse("configure_test", kwargs={"doc_id": self.doc.pk}),
            {"question_count": "10", "test_mode": "exam", "shuffle": "on"},
        )
        self.assertRedirects(config_resp, reverse("start_test", kwargs={"doc_id": self.doc.pk}))

        take_resp = self.client.get(reverse("start_test", kwargs={"doc_id": self.doc.pk}))
        self.assertEqual(take_resp.status_code, 200)
        questions_json = take_resp.context["questions_json"]
        self.assertEqual(len(questions_json), 10)
        self.assertNotIn("correct_option", questions_json[0])
        self.assertNotIn("explanation", questions_json[0])

        selected_qids = [item["id"] for item in questions_json]
        q_map = {q.id: q for q in self.questions}
        submitted = {}
        wrong_q_texts = []
        right_q_texts = []
        for idx, qid in enumerate(selected_qids):
            q_obj = q_map[qid]
            if idx < 5:
                submitted[str(qid)] = q_obj.correct_option
                right_q_texts.append(q_obj.question_text)
            else:
                wrong_opt = "B" if q_obj.correct_option != "B" else "D"
                submitted[str(qid)] = wrong_opt
                wrong_q_texts.append(q_obj.question_text)

        submit_resp = self.client.post(
            reverse("submit_test", kwargs={"doc_id": self.doc.pk}),
            {"answers_json": json.dumps(submitted), "time_taken_seconds": "135"},
        )
        attempt = TestAttempt.objects.filter(user=self.owner, document=self.doc).latest("created_at")
        self.assertRedirects(submit_resp, reverse("attempt_result", kwargs={"attempt_id": attempt.pk}))
        self.assertEqual(attempt.score, 5)
        self.assertEqual(attempt.total_questions, 10)
        self.assertEqual(attempt.time_taken_seconds, 135)

        review_resp = self.client.get(reverse("attempt_result", kwargs={"attempt_id": attempt.pk}))
        self.assertEqual(review_resp.status_code, 200)
        self.assertContains(review_resp, "5 / 10")
        self.assertContains(review_resp, "50.0%")
        self.assertContains(review_resp, "2m 15s")
        incorrect_texts = [item["question"].question_text for item in review_resp.context["incorrect_items"]]
        self.assertEqual(set(incorrect_texts), set(wrong_q_texts))
        self.assertEqual(len(review_resp.context["all_items"]), 10)

    def test_document_status_polling_and_upload_validation(self):
        self.client.force_login(self.owner)
        status_resp = self.client.get(reverse("document_status", kwargs={"pk": self.doc.pk}))
        self.assertEqual(status_resp.status_code, 200)
        self.assertEqual(status_resp.json()["status"], Document.Status.READY)
        self.assertEqual(status_resp.json()["total_questions"], 15)

        bad_upload = SimpleUploadedFile("bad.pdf", b"NOTAPDF", content_type="application/pdf")
        upload_resp = self.client.post(reverse("document_upload"), {"pdf_file": bad_upload})
        self.assertEqual(upload_resp.status_code, 400)

        self.client.force_login(self.other)
        other_status = self.client.get(reverse("document_status", kwargs={"pk": self.doc.pk}))
        self.assertEqual(other_status.status_code, 404)

    def test_practice_mode_quick_start_delete_and_dashboard_kpis(self):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("configure_test", kwargs={"doc_id": self.doc.pk}),
            {"question_count": "10", "test_mode": "practice", "shuffle": "on"},
        )
        practice_resp = self.client.get(reverse("start_test", kwargs={"doc_id": self.doc.pk}))
        self.assertEqual(practice_resp.status_code, 200)
        self.assertIn("correct_option", practice_resp.context["questions_json"][0])

        qs_resp = self.client.post(reverse("quick_start_test", kwargs={"doc_id": self.doc.pk}))
        self.assertRedirects(qs_resp, reverse("start_test", kwargs={"doc_id": self.doc.pk}))
        qs_take = self.client.get(reverse("start_test", kwargs={"doc_id": self.doc.pk}))
        self.assertEqual(len(qs_take.context["questions_json"]), 10)
        self.assertNotIn("correct_option", qs_take.context["questions_json"][0])

        TestAttempt.objects.create(
            user=self.owner,
            document=self.doc,
            score=8,
            total_questions=10,
            user_answers={},
        )
        dash_resp = self.client.get(reverse("dashboard"))
        self.assertEqual(dash_resp.context["total_pdfs"], 1)
        self.assertEqual(dash_resp.context["total_attempts"], 1)
        self.assertEqual(dash_resp.context["avg_accuracy"], 80.0)

        self.client.force_login(self.other)
        other_del = self.client.post(reverse("delete_document", kwargs={"doc_id": self.doc.pk}))
        self.assertEqual(other_del.status_code, 404)
        self.assertTrue(Document.objects.filter(pk=self.doc.pk).exists())

        self.client.force_login(self.owner)
        owner_del = self.client.post(reverse("delete_document", kwargs={"doc_id": self.doc.pk}))
        self.assertRedirects(owner_del, reverse("dashboard"))
        self.assertFalse(Document.objects.filter(pk=self.doc.pk).exists())
