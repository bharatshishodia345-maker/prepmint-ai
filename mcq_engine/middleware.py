from django.contrib.auth import logout
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django_ratelimit.exceptions import Ratelimited

from quiz.models import UserProfile

CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.tailwindcss.com https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com data:; "
    "img-src 'self' data: https:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


class IdleTimeoutMiddleware:
    """Auto-logout authenticated users after 30 minutes (1800s) of inactivity."""

    IDLE_TIMEOUT_SECONDS = 1800

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            now_ts = int(timezone.now().timestamp())
            last_ts = request.session.get("last_activity_ts")
            if last_ts is not None and (now_ts - int(last_ts)) > self.IDLE_TIMEOUT_SECONDS:
                logout(request)
                return redirect(f"{reverse('login')}?timeout=1")
            request.session["last_activity_ts"] = now_ts
        return self.get_response(request)


class SecurityHeadersMiddleware:
    """Inject strict HTTP security headers on every response."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response["X-Content-Type-Options"] = "nosniff"
        response["X-Frame-Options"] = "DENY"
        response["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        response["Content-Security-Policy"] = CSP_POLICY
        return response


class UserTelemetryMiddleware:
    """Update authenticated user's last_active_at at most once every 5 minutes."""

    THROTTLE_SECONDS = 300

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            now = timezone.now()
            now_ts = int(now.timestamp())
            last_ts = request.session.get("_last_active_ts")
            if last_ts is None or (now_ts - int(last_ts)) >= self.THROTTLE_SECONDS:
                updated = UserProfile.objects.filter(user=user).update(last_active_at=now)
                if updated == 0:
                    UserProfile.objects.get_or_create(user=user, defaults={"last_active_at": now})
                request.session["_last_active_ts"] = now_ts
        return response


class Ratelimit429Middleware:
    """Render templates/429.html with HTTP 429 when django-ratelimit blocks a request."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.META.get("HTTP_X_FORWARDED_FOR"):
            request.META["HTTP_X_FORWARDED_FOR"] = request.META.get("REMOTE_ADDR", "127.0.0.1")
        return self.get_response(request)

    def process_exception(self, request, exception):
        if isinstance(exception, Ratelimited):
            return render(request, "429.html", status=429)
        return None
