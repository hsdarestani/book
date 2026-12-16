from types import SimpleNamespace
from unittest.mock import patch, MagicMock

from django.test import SimpleTestCase, RequestFactory
from .push_summary_views import push_summaries


class PushSummaryBridgeTests(SimpleTestCase):
    def request(self, method="get", data=None):
        factory = RequestFactory()
        request = factory.get("/verwaltung/api/push-summaries/") if method == "get" else factory.post(
            "/verwaltung/api/push-summaries/", data=data, content_type="application/json")
        request.user = SimpleNamespace(is_authenticated=True, is_staff=True, username="aplus_app_admin_42")
        request.session = {"aplus_app_admin": True, "aplus_admin_external_id": "42", "aplus_admin_authorization": "Bearer test"}
        return request

    @patch("booking.push_summary_views.urlopen")
    def test_requires_matching_sso_identity(self, remote):
        request = self.request()
        request.session["aplus_admin_external_id"] = "99"
        self.assertEqual(push_summaries(request).status_code, 403)
        remote.assert_not_called()

    @patch("booking.push_summary_views.urlopen")
    def test_forwards_only_session_bearer(self, remote):
        response = MagicMock()
        response.read.return_value = b'{"ok":true,"batches":[]}'
        remote.return_value.__enter__.return_value = response
        request = self.request()
        result = push_summaries(request)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(remote.call_args.args[0].get_header("Authorization"), "Bearer test")
        self.assertNotIn(b"Bearer test", result.content)
