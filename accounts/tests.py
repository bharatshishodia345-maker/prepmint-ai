from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

User = get_user_model()


class CustomUserAuthTests(TestCase):
    def setUp(self):
        self.email = "alice@example.com"
        self.password = "Str0ngPass!2026"

    def test_landing_page_is_public_and_never_redirects_to_login(self):
        resp = self.client.get(reverse("landing"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Turn Any Exam MCQ PDF")

    def test_create_user_normalizes_email(self):
        user = User.objects.create_user(email="Alice@Example.COM", password=self.password)
        self.assertEqual(user.email, "alice@example.com")
        self.assertEqual(User.USERNAME_FIELD, "email")
        self.assertTrue(user.check_password(self.password))

    def test_signup_login_logout_flow(self):
        signup_resp = self.client.post(
            reverse("signup"),
            {
                "email": self.email,
                "full_name": "Alice",
                "password1": self.password,
                "password2": self.password,
            },
        )
        self.assertRedirects(signup_resp, reverse("dashboard"))
        self.assertTrue(User.objects.filter(email=self.email).exists())

        logout_resp = self.client.post(reverse("logout"))
        self.assertRedirects(logout_resp, reverse("landing"))

        login_resp = self.client.post(
            reverse("login"),
            {"email": "ALICE@example.com", "password": self.password},
        )
        self.assertRedirects(login_resp, reverse("dashboard"))

    def test_csrf_enforced_on_auth_endpoints(self):
        csrf_client = Client(enforce_csrf_checks=True)
        resp_login = csrf_client.post(
            reverse("login"),
            {"email": self.email, "password": self.password},
        )
        self.assertEqual(resp_login.status_code, 403)

        resp_signup = csrf_client.post(
            reverse("signup"),
            {"email": self.email, "password1": self.password, "password2": self.password},
        )
        self.assertEqual(resp_signup.status_code, 403)

    def test_anonymous_user_redirected_from_protected_views(self):
        resp = self.client.get(reverse("dashboard"))
        self.assertRedirects(resp, f"{reverse('login')}?next={reverse('dashboard')}")
