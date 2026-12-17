import csv
import io
import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from quiz.models import BankQuestion, ScheduledExam, Subject, TestAttempt
from quiz.permissions import enroll_students_in_subject, grant_organization_license, provision_faculty_user

User = get_user_model()


class ScheduledProctoredExamTests(TestCase):
    def setUp(self):
        self.password = "Str0ngPass!2026"
        self.admin = User.objects.create_superuser(email="proctor_admin@prepmint.ai", password=self.password)
        self.org = grant_organization_license(
            self.admin,
            name="Proctor College",
            code="proctor-college",
            valid_until=timezone.localdate() + timedelta(days=90),
        )
        self.faculty = User.objects.create_user(email="proctor_fac@college.edu", password=self.password)
        self.other_faculty = User.objects.create_user(email="other_fac@college.edu", password=self.password)
        provision_faculty_user(self.admin, self.org, self.faculty)
        provision_faculty_user(self.admin, self.org, self.other_faculty)

        self.subject = Subject.objects.create(
            name="DBMS Sessional", slug="proctor-dbms", organization=self.org
        )
        self.subject.assigned_faculty.add(self.faculty)
        self.q1 = BankQuestion.objects.create(
            subject=self.subject,
            question_hash="proctor_q1",
            question_text="What does ACID stand for?",
            options={"A": "Atomicity...", "B": "Nothing", "C": "Array", "D": "None"},
            correct_option="A",
        )
        self.student = User.objects.create_user(
            email="proctor_stu@college.edu", full_name="Aarav Mehta", password=self.password
        )
        enroll_students_in_subject(self.admin, self.subject, [self.student])

    def test_schedule_exam_pin_proctored_submission_and_marks_csv_export(self):
        self.client.force_login(self.faculty)
        now = timezone.localtime(timezone.now())
        start_str = (now - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M")
        end_str = (now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")

        resp = self.client.post(
            reverse("faculty_exams"),
            {
                "subject_slug": self.subject.slug,
                "title": "Internal Sessional 1 - DBMS",
                "question_count": "1",
                "duration_minutes": "45",
                "negative_marking": "0.25",
                "start_time": start_str,
                "end_time": end_str,
                "strict_proctoring": "on",
            },
        )
        self.assertRedirects(resp, reverse("faculty_exams"))
        exam = ScheduledExam.objects.get(title="Internal Sessional 1 - DBMS")
        self.assertEqual(len(exam.exam_pin), 6)
        self.assertTrue(exam.strict_proctoring)

        # Student joins with 6-digit PIN
        self.client.force_login(self.student)
        join_resp = self.client.post(reverse("join_scheduled_exam"), {"exam_pin": exam.exam_pin})
        self.assertRedirects(join_resp, reverse("start_subject_test", kwargs={"slug": self.subject.slug}))

        arena = self.client.get(reverse("start_subject_test", kwargs={"slug": self.subject.slug}))
        self.assertEqual(arena.status_code, 200)
        self.assertContains(arena, "Proctoring Violation Detected!")
        self.assertContains(arena, "tab_switch_count")

        # Submit with 2 tab switches
        submit_resp = self.client.post(
            reverse("submit_subject_test", kwargs={"slug": self.subject.slug}),
            {
                "answers_json": json.dumps({str(self.q1.id): "A"}),
                "time_taken_seconds": "120",
                "tab_switch_count": "2",
            },
        )
        attempt = TestAttempt.objects.get(user=self.student, scheduled_exam=exam)
        self.assertRedirects(submit_resp, reverse("attempt_result", kwargs={"attempt_id": attempt.pk}))
        self.assertEqual(attempt.tab_switch_count, 2)
        self.assertEqual(attempt.score, 1)

        # Unassigned faculty gets 404 on marks export
        self.client.force_login(self.other_faculty)
        self.assertEqual(
            self.client.get(reverse("faculty_export_exam_marks", kwargs={"exam_id": exam.id})).status_code,
            404,
        )

        # Assigned faculty exports Official Marks Sheet CSV
        self.client.force_login(self.faculty)
        csv_resp = self.client.get(reverse("faculty_export_exam_marks", kwargs={"exam_id": exam.id}))
        self.assertEqual(csv_resp.status_code, 200)
        self.assertEqual(csv_resp["Content-Type"], "text/csv")
        rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8"))))
        self.assertEqual(
            rows[0],
            [
                "Student Name",
                "Email",
                "Roll/ID",
                "Score",
                "Max Marks",
                "Percentage",
                "Tab Switches",
                "Status (Pass/Fail)",
                "Submitted At",
            ],
        )
        self.assertEqual(rows[1][0], "Aarav Mehta")
        self.assertEqual(rows[1][1], "proctor_stu@college.edu")
        self.assertEqual(rows[1][6], "2")
        self.assertEqual(rows[1][7], "Pass")

    def test_white_label_header_weak_questions_and_unattempted_students(self):
        unattempted_stu = User.objects.create_user(
            email="absent_stu@college.edu", full_name="Absent Student", password=self.password
        )
        enroll_students_in_subject(self.admin, self.subject, [unattempted_stu])
        # Student gets q1 wrong
        TestAttempt.objects.create(
            user=self.student,
            subject=self.subject,
            score=0,
            total_questions=1,
            user_answers={str(self.q1.id): "B"},
        )

        self.client.force_login(self.faculty)
        overview = self.client.get(reverse("faculty_overview"))
        self.assertEqual(overview.status_code, 200)
        self.assertContains(overview, "Proctor College — Official Assessment Portal")
        self.assertContains(overview, "0.0% Class Average Accuracy")
        self.assertContains(overview, "Most-Missed Questions")
        self.assertContains(overview, "100.0% wrong (1/1)")
        self.assertContains(overview, "Low-Attendance / Unattempted Students (1)")
        self.assertContains(overview, "absent_stu@college.edu")
