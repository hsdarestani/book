"""Private native-app SSO bridge for the current user's notification summaries."""
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

UPSTREAM = "https://esthetic.smarbiz.sbs/api/mobile/notifications/push-summaries/"


@never_cache
@require_http_methods(["GET", "POST"])
def push_summaries(request):
    if not request.user.is_authenticated or not request.user.is_staff or not request.session.get("aplus_app_admin"):
        return JsonResponse({"ok": False}, status=403)
    external_id = str(request.session.get("aplus_admin_external_id") or "")
    authorization = str(request.session.get("aplus_admin_authorization") or "")
    if not external_id or request.user.username != f"aplus_app_admin_{external_id}"[:150] or not authorization.startswith("Bearer "):
        return JsonResponse({"ok": False}, status=403)
    body = None
    if request.method == "POST":
        try:
            payload = json.loads(request.body)
            ids = payload.get("ids") if isinstance(payload, dict) else None
            if not isinstance(ids, list) or not all(type(value) is int and value > 0 for value in ids):
                raise ValueError("invalid IDs")
            body = json.dumps({"ids": ids}).encode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"ok": False}, status=400)
    remote = Request(UPSTREAM, method=request.method, data=body, headers={
        "Accept": "application/json", "Content-Type": "application/json",
    })
    remote.add_unredirected_header("Authorization", authorization)
    try:
        with urlopen(remote, timeout=8) as result:
            data = json.loads(result.read().decode("utf-8"))
    except HTTPError as exc:
        return JsonResponse({"ok": False}, status=exc.code if exc.code in (400, 401, 403, 404) else 502)
    except (URLError, TimeoutError, ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False}, status=502)
    if not isinstance(data, dict):
        return JsonResponse({"ok": False}, status=502)
    if request.method == "GET":
        data["csrf_token"] = get_token(request)
    response = JsonResponse(data)
    response["Cache-Control"] = "private, no-store"
    return response
