import uuid
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from .models import MarketingVisit

@override_settings(MARKETING_ANALYTICS_ENABLED=True)
class MarketingAnalyticsTests(TestCase):
    def post(self, payload, origin='https://a-esthetic.de'):
        return self.client.post(reverse('booking:marketing_collect'), payload, content_type='application/json', HTTP_ORIGIN=origin)

    def test_explicit_consent_and_origin(self):
        self.assertEqual(self.post({'event':'consent','campaign':'ae_dec26_c01'}).status_code,403)
        self.assertEqual(self.post({'event':'consent','consent':True,'campaign':'ae_dec26_c01'},'https://unknown.example').status_code,403)
        self.assertFalse(MarketingVisit.objects.exists())

    def test_funnel_and_revoke(self):
        r=self.post({'event':'consent','consent':True,'campaign':'ae_dec26_c01','creative':'a01','source':'meta','device':'mobile'})
        self.assertEqual(r.status_code,200)
        token=r.json()['token']
        self.assertEqual(self.post({'event':'scroll','token':token,'value':50}).status_code,200)
        self.assertEqual(self.post({'event':'booking_start','token':token},'https://book.a-esthetic.de').status_code,200)
        visit=MarketingVisit.objects.get(token=token)
        self.assertEqual(visit.scroll,50)
        self.assertTrue(visit.booking_start)
        self.assertTrue(visit.booking_click)
        self.assertEqual(self.post({'event':'booking_success','token':token}).status_code,400)
        self.assertEqual(self.post({'event':'revoke','token':token}).status_code,200)
        self.assertFalse(MarketingVisit.objects.exists())

    def test_admin_only(self):
        url=reverse('booking:marketing_dashboard')
        self.assertEqual(self.client.get(url).status_code,302)
        staff=get_user_model().objects.create_user(username='staff',password='test-password',is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get(url).status_code,403)
        staff.is_superuser=True
        staff.save(update_fields=['is_superuser'])
        self.assertEqual(self.client.get(url).status_code,200)

    def test_collection_disabled_by_default(self):
        with override_settings(MARKETING_ANALYTICS_ENABLED=False):
            self.assertEqual(self.post({'event':'consent','consent':True,'campaign':'ae_dec26_c01'}).status_code,503)
        self.assertFalse(MarketingVisit.objects.exists())

    def test_invalid_payload_and_unknown_token(self):
        self.assertEqual(self.post({'event':'consent','consent':True,'campaign':['bad']}).status_code,400)
        self.assertEqual(self.post({'event':'revoke','token':str(uuid.uuid4())}).status_code,200)
        self.assertEqual(self.post({'event':'scroll','token':str(uuid.uuid4()),'value':50}).status_code,404)

    def test_aggregate_redirect_no_consent_or_session(self):
        from .models import MarketingBookingClickDaily
        with override_settings(MARKETING_ANALYTICS_ENABLED=False):
            url=reverse('booking:marketing_booking_redirect',args=['c01'])
            r=self.client.get(url+'?ignored=private',HTTP_SEC_FETCH_MODE='navigate',HTTP_SEC_FETCH_USER='?1')
            self.assertEqual(r.status_code,302)
            self.assertEqual(r['Location'],'https://book.a-esthetic.de/')
            self.assertEqual(r['Referrer-Policy'],'no-referrer')
            self.assertFalse(r.cookies)
            self.client.head(url)
            self.client.get(url,HTTP_SEC_PURPOSE='prefetch')
            self.client.get(url,HTTP_SEC_FETCH_MODE='cors')
            self.assertEqual(MarketingBookingClickDaily.objects.get(campaign='ae_dec26_c01').count,1)
            self.assertFalse(MarketingVisit.objects.exists())
            self.assertEqual(self.client.get(reverse('booking:marketing_booking_redirect',args=['invalid'])).status_code,404)
