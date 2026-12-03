from django.test import SimpleTestCase, override_settings
from django.urls import reverse


class PublicInformationPixelTests(SimpleTestCase):
    @override_settings(PUBLIC_INFORMATION_PIXEL_ENABLED=False)
    def test_feature_disabled_by_default(self):
        self.assertEqual(self.client.get(reverse("booking:public_information")).status_code, 404)

    @override_settings(PUBLIC_INFORMATION_PIXEL_ENABLED=True)
    def test_public_page_is_separate_and_requires_user_action(self):
        response = self.client.get(reverse("booking:public_information"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertContains(response, 'id="allow-public-pixel"')
        self.assertContains(response, 'id="deny-public-pixel"')
        self.assertNotContains(response, "connect.facebook.net")
        self.assertNotContains(response, "<form")
        self.assertNotContains(response, "details-form")
        self.assertNotContains(response, "marketing_opt_in")

    @override_settings(PUBLIC_INFORMATION_PIXEL_ENABLED=True)
    def test_query_parameters_are_not_rendered(self):
        url = reverse("booking:public_information")
        response = self.client.get(url + "?example=synthetic")
        self.assertRedirects(response, url, fetch_redirect_response=False)
