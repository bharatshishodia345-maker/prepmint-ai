from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.http import Http404, HttpResponse
from django.test import RequestFactory, TestCase
from django.utils import timezone

from quiz.models import AuditLog, BankQuestion, Document, Organization, Subject, UserProfile
from quiz.permissions import (
    enroll_students_in_subject,
    faculty_required,
    get_faculty_subject_or_404,
    grant_organization_license,
    provision_faculty_user,
    super_admin_required,
)
from quiz.services.pdf_extractor import enforce_subject_question_cap, normalize_question_hash

User = get_user_model()


class MultiTenantRBACAndStorageCapTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.password = "Str0ngPass!2026"
        self.admin = User.objects.create_superuser(email="super@prepmint.ai", password=self.password)
        self.faculty_a = User.objects.create_user(email="fac_a@mit.edu", password=self.password)
        self.faculty_b = User.objects.create_user(email="fac_b@vit.edu", password=self.password)
        self.student_a = User.objects.create_user(email="stu_a@mit.edu", password=self.password)
        self.public_user = User.objects.create_user(email="public@gmail.com", password=self.password)

        today = timezone.localdate()
        self.org_a = grant_organization_license(
            self.admin,
            name="MIT Campus",
            code="mit-campus",
            valid_until=today + timedelta(days=365),
            max_students=500,
            max_faculty=20,
        )
        self.org_b = grant_organization_license(
            self.admin,
            name="VIT Campus",
            code="vit-campus",
            valid_until=today + timedelta(days=365),
            max_students=500,
            max_faculty=20,
        )

    def test_provisioning_and_audit_logging(self):
        profile_a = provision_faculty_user(self.admin, self.org_a, self.faculty_a)
        self.assertEqual(profile_a.role, UserProfile.Role.FACULTY)
        self.assertEqual(profile_a.organization, self.org_a)
        self.assertTrue(profile_a.must_change_password)

        subject_a = Subject.objects.create(
            name="Operating Systems (MIT)",
            slug="mit-os",
            category=Subject.Category.TECHNICAL,
            organization=self.org_a,
        )
        subject_a.assigned_faculty.add(self.faculty_a)

        enrolled_count = enroll_students_in_subject(self.admin, subject_a, [self.student_a])
        self.assertEqual(enrolled_count, 1)
        self.student_a.profile.refresh_from_db()
        self.assertEqual(self.student_a.profile.organization, self.org_a)
        self.assertEqual(self.student_a.profile.role, UserProfile.Role.STUDENT)
        self.assertIn(self.student_a, subject_a.enrolled_students.all())

        actions = list(AuditLog.objects.values_list("action", flat=True))
        self.assertIn("LICENSE_GRANTED", actions)
        self.assertIn("FACULTY_PROVISIONED", actions)
        self.assertIn("STUDENT_BATCH_ENROLLED", actions)

    def test_strict_cross_tenant_isolation_returns_404(self):
        provision_faculty_user(self.admin, self.org_a, self.faculty_a)
        provision_faculty_user(self.admin, self.org_b, self.faculty_b)

        subject_a = Subject.objects.create(
            name="MIT DBMS",
            slug="mit-dbms",
            organization=self.org_a,
        )
        subject_a.assigned_faculty.add(self.faculty_a)

        # Assigned faculty in Org A can access
        found = get_faculty_subject_or_404(self.faculty_a, slug="mit-dbms")
        self.assertEqual(found.pk, subject_a.pk)

        # Faculty in Org B gets 404
        with self.assertRaises(Http404):
            get_faculty_subject_or_404(self.faculty_b, slug="mit-dbms")

        # Unassigned faculty in Org A also gets 404
        faculty_a2 = User.objects.create_user(email="fac_a2@mit.edu", password=self.password)
        provision_faculty_user(self.admin, self.org_a, faculty_a2)
        with self.assertRaises(Http404):
            get_faculty_subject_or_404(faculty_a2, slug="mit-dbms")

    def test_rbac_decorators_enforce_roles(self):
        provision_faculty_user(self.admin, self.org_a, self.faculty_a)

        @super_admin_required
        def admin_only(request):
            return HttpResponse("ok")

        @faculty_required
        def faculty_only(request):
            return HttpResponse("ok")

        req_fac = self.factory.get("/")
        req_fac.user = self.faculty_a
        self.assertEqual(faculty_only(req_fac).status_code, 200)
        with self.assertRaises(PermissionDenied):
            admin_only(req_fac)

        req_stu = self.factory.get("/")
        req_stu.user = self.student_a
        with self.assertRaises(PermissionDenied):
            faculty_only(req_stu)

    def test_enforce_subject_question_cap_prunes_oldest(self):
        subject = Subject.objects.create(name="Capped Subject", slug="capped-subject")
        objs = [
            BankQuestion(
                subject=subject,
                question_hash=normalize_question_hash(f"Unique question {i}"),
                question_text=f"Unique question {i}",
                options={"A": "1", "B": "2", "C": "3", "D": "4"},
                correct_option="A",
            )
            for i in range(1005)
        ]
        BankQuestion.objects.bulk_create(objs)
        self.assertEqual(BankQuestion.objects.filter(subject=subject).count(), 1005)

        pruned = enforce_subject_question_cap(subject, max_questions=1000)
        self.assertEqual(pruned, 5)
        self.assertEqual(BankQuestion.objects.filter(subject=subject).count(), 1000)
        # Oldest 5 (0..4) were pruned, newest remain
        self.assertFalse(BankQuestion.objects.filter(subject=subject, question_text="Unique question 0").exists())
        self.assertTrue(BankQuestion.objects.filter(subject=subject, question_text="Unique question 1004").exists())

    def test_cleanup_stale_docs_preserves_licensed_college_data(self):
        old_date = timezone.now() - timedelta(days=45)

        # Stale public doc -> should be deleted
        stale_pub = Document.objects.create(user=self.public_user, title="Old Public PDF")
        Document.objects.filter(pk=stale_pub.pk).update(created_at=old_date)

        # Recent public doc -> should be preserved
        recent_pub = Document.objects.create(user=self.public_user, title="Recent Public PDF")

        # Old licensed college student doc -> should be preserved
        UserProfile.objects.filter(user=self.student_a).update(organization=self.org_a)
        old_college = Document.objects.create(user=self.student_a, title="Old College PDF")
        Document.objects.filter(pk=old_college.pk).update(created_at=old_date)

        call_command("cleanup_stale_docs")

        self.assertFalse(Document.objects.filter(pk=stale_pub.pk).exists())
        self.assertTrue(Document.objects.filter(pk=recent_pub.pk).exists())
        self.assertTrue(Document.objects.filter(pk=old_college.pk).exists())
