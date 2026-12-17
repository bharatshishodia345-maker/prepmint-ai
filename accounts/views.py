from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.db.models import F
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods, require_POST
from django_ratelimit.decorators import ratelimit

from quiz.models import UserProfile

from .forms import EmailLoginForm, EmailSignupForm


@csrf_protect
@require_http_methods(["GET", "POST"])
@ratelimit(key="ip", rate="5/m", method="POST", block=True)
def signup_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard")

    form = EmailSignupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        login(request, user)
        messages.success(request, "Account created successfully.")
        return redirect("dashboard")

    return render(request, "quiz/signup.html", {"form": form})


@csrf_protect
@require_http_methods(["GET", "POST"])
@ratelimit(key="ip", rate="5/m", method="POST", block=True)
def login_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard")

    if request.method == "GET" and request.GET.get("timeout") == "1":
        messages.info(
            request,
            "You were logged out automatically after 30 minutes of inactivity for security.",
        )

    form = EmailLoginForm(request=request, data=request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.get_user()
        login(request, user)
        now = timezone.now()
        updated = UserProfile.objects.filter(user=user).update(
            total_logins=F("total_logins") + 1,
            last_active_at=now,
        )
        if updated == 0:
            UserProfile.objects.create(user=user, total_logins=1, last_active_at=now)
        request.session["_last_active_ts"] = int(now.timestamp())

        next_url = request.POST.get("next") or request.GET.get("next")
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return redirect(next_url)
        return redirect("dashboard")

    return render(request, "quiz/login.html", {"form": form})


@login_required
@csrf_protect
@require_POST
def logout_view(request):
    logout(request)
    messages.info(request, "You have been signed out.")
    return redirect("landing")
