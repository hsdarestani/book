from django.conf import settings
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_safe


@require_safe
def public_information(request):
    """Standalone public information page; never render inside the booking wizard."""
    if not getattr(settings, "PUBLIC_INFORMATION_PIXEL_ENABLED", False):
        raise Http404
    if request.GET:
        # Never pass campaign, treatment or other URL parameters to the SDK.
        return redirect("booking:public_information")
    response = render(request, "booking/public_information.html")
    response["Referrer-Policy"] = "no-referrer"
    response["Cache-Control"] = "no-store"
    return response
