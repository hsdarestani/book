from django.test import SimpleTestCase, override_settings
from django.urls import reverse


class PublicInformationPixelTests(SimpleTestCase):
    @override_settings(PUBLIC_INFORMATION_PIXEL_ENABLED=False)
    def test_feature_disabled_by_default(self):
        response = self.client.get(reverse("booking:home"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="details-form"')
        self.assertNotContains(response, 'public-information-pixel.js')

    @override_settings(PUBLIC_INFORMATION_PIXEL_ENABLED=True)
    def test_public_page_is_separate_and_requires_user_action(self):
        response = self.client.get(reverse("booking:home"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertContains(response, 'id="allow-public-pixel"')
        self.assertContains(response, 'id="deny-public-pixel"')
        self.assertContains(response, reverse("booking:booking_wizard"))
        self.assertNotContains(response, "connect.facebook.net")
        self.assertNotContains(response, "<form")
        self.assertNotContains(response, "details-form")
        self.assertNotContains(response, "marketing_opt_in")

    @override_settings(PUBLIC_INFORMATION_PIXEL_ENABLED=True)
    def test_booking_and_query_bearing_requests_are_untracked(self):
        for url in (reverse("booking:booking_wizard"), reverse("booking:home") + "?example=synthetic"):
            response = self.client.get(url)
            self.assertContains(response, 'id="details-form"')
            self.assertNotContains(response, 'public-information-pixel.js')
