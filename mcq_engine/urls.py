from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("prepmint-vault-99/", admin.site.urls),
    path("", include("accounts.urls")),
    path("", include("quiz.urls")),
]
