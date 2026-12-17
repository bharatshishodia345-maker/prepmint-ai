from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator


@method_decorator(login_required, name="dispatch")
class OwnerRequiredMixin(LoginRequiredMixin):
    """
    Enforces strict object-level authorization.

    Scopes all queryset lookups to `request.user` so any attempt to access,
    query, or mutate a resource owned by another user results in HTTP 404
    rather than leaking resource existence via HTTP 403.
    """

    owner_field = "user"

    def get_queryset(self):
        queryset = super().get_queryset()
        return queryset.filter(**{self.owner_field: self.request.user})

    def get_owned_object(self, model, **lookup):
        return get_object_or_404(model, **{self.owner_field: self.request.user, **lookup})
