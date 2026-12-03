from django.conf import settings
from django.shortcuts import render
from django.views.decorators.http import require_safe
from . import views


@require_safe
def public_entry(request):
    """Serve the existing booking wizard unless the public-entry flag is on."""
    if not getattr(settings, "PUBLIC_INFORMATION_PIXEL_ENABLED", False) or request.GET:
        # Keep deep links and query-bearing requests on the original untracked flow.
        return views.booking_page(request)
    response = render(request, "booking/public_information.html")
    response["Referrer-Policy"] = "no-referrer"
    response["Cache-Control"] = "no-store"
    return response
