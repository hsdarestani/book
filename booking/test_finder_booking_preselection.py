"""Browser regression coverage for Treatment Finder booking deep links."""
from importlib.util import find_spec
from unittest import skipUnless
import os

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings


@skipUnless(find_spec('playwright'), 'Chromium required')
@override_settings(STORAGES={'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                             'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}})
class FinderBookingPreselectionTests(StaticLiveServerTestCase):
    def test_valid_invalid_and_plain_booking_links(self):
        from playwright.sync_api import sync_playwright, expect

        services = [{'id': 42, 'slug': 'hyaluron', 'name': 'Hyaluron',
                     'duration_minutes': 30, 'price_label': '220 €'}]
        with sync_playwright() as p:
            launch = {'headless': True, 'args': ['--no-sandbox']}
            if os.environ.get('BOOK_QA_CHROMIUM'):
                launch['executable_path'] = os.environ['BOOK_QA_CHROMIUM']
            browser = p.chromium.launch(**launch)
            try:
                page = browser.new_page()
                page.route('**/api/services/', lambda route: route.fulfill(json={'ok': True, 'services': services}))
                staff_requests = []
                def staff(route):
                    staff_requests.append(route.request.url)
                    route.fulfill(json={'ok': True, 'staff': []})
                page.route('**/api/staff/?*', staff)

                page.goto(self.live_server_url + '/?service=hyaluron')
                expect(page.locator('[data-step="2"]')).to_have_class('step is-active')
                expect(page.locator('#staff')).to_contain_text('keine Online-Termine')
                self.assertEqual(len(staff_requests), 1)
                self.assertTrue(staff_requests[0].endswith('service_id=42'))
                page.locator('[data-back="1"]').click()
                expect(page.locator('[data-step="1"]')).to_have_class('step is-active')

                for query in ('', '?service=unknown'):
                    page.goto(self.live_server_url + '/' + query)
                    expect(page.locator('[data-slug="hyaluron"]')).to_be_visible()
                    expect(page.locator('[data-step="1"]')).to_have_class('step is-active')
                    self.assertEqual(len(staff_requests), 1)
            finally:
                browser.close()
