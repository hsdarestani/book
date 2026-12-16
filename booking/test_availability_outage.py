import json
import os
from datetime import datetime, time, timedelta
from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import timezone
from django.core.management import call_command
from django.core.management.base import CommandError

from .clinical_time import clinic_localdate, clinic_wall_time
from .models import Appointment, DailyAvailabilityOverride, ExternalSyncState, Service, StaffMember
from .simplybook_outbound import ARIANE, RpcError, SyncConflict
from .management.commands.simplybook_import import rpc, LOGIN_URL, ADMIN_URL


class AvailabilityOutageTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'SIMPLYBOOK_OUTBOUND_ENABLED': '1', 'SIMPLYBOOK_AVAILABILITY_ENABLED': '1'})
        env.start()
        self.addCleanup(env.stop)
        self.service, _ = Service.objects.get_or_create(slug='aesthetische-erstberatung', defaults={'name':'Test Beratung'})
        self.service.duration_minutes = 30
        self.service.buffer_minutes = 0
        self.service.active = self.service.bookable = True
        self.service.save()
        self.staff, _ = StaffMember.objects.get_or_create(display_name=ARIANE)
        self.staff.active = True
        self.staff.save()
        self.staff.services.add(self.service)
        self.day = clinic_localdate() + timedelta(days=3)
        self.start = clinic_wall_time(datetime.combine(self.day, time(10)))
        DailyAvailabilityOverride.objects.update_or_create(staff=self.staff, date=self.day, defaults={
            'closed':False,'start_time_1':time(9),'end_time_1':time(17),'start_time_2':None,'end_time_2':None})
        ExternalSyncState.objects.update_or_create(source='simplybook', defaults={'last_success_at':timezone.now()})
        self.member = {'email':'outage-patient@example.invalid','phone':'+4915111110001','first_name':'Test','last_name':'Patient'}
        self.params = {'staff_id':self.staff.pk,'service_id':self.service.pk}

    def public(self, key='outage-web', **overrides):
        payload = {**self.params, **self.member, 'starts_at':self.start.isoformat(),
                   'privacy_accepted':True,'cancellation_terms_accepted':True, **overrides}
        return self.client.post('/api/appointments/', json.dumps(payload), content_type='application/json', HTTP_IDEMPOTENCY_KEY=key)

    def mobile(self, key='outage-app'):
        with patch('booking.mobile_api._member', return_value=(self.member,None)), patch('booking.mobile_api.sync_package', return_value={'ok':True,'package_used':False}):
            return self.client.post('/api/mobile/booking/', json.dumps({**self.params,'starts_at':(self.start+timedelta(hours=1)).isoformat(),'consent_acknowledged':True}), content_type='application/json', HTTP_IDEMPOTENCY_KEY=key)

    def test_outage_request_availability_parity_and_unknowns(self):
        error = RpcError('source unavailable')
        with patch('booking.api.cached_source_window', side_effect=error), patch('booking.mobile_api.cached_source_window', side_effect=error):
            public = self.client.get('/api/availability/overview/', {**self.params,'days':7})
            mobile = self.client.get('/api/mobile/slots/', {**self.params,'day':clinic_localdate().isoformat(),'days':7})
            self.assertEqual(public.status_code,200)
            self.assertEqual(mobile.status_code,200)
            self.assertTrue(public.json()['source_availability_pending'])
            self.assertTrue(mobile.json()['source_availability_pending'])
            a = {g['date']:{s['starts_at'] for s in g['slots']} for g in public.json()['days']}
            b = {g['date']:set(g['slots']) for g in mobile.json()['days'] if g['slots']}
            self.assertEqual(a,b)
            self.assertIn(self.start.isoformat(),a[self.day.isoformat()])
            ExternalSyncState.objects.filter(source='simplybook').update(last_success_at=None)
            self.assertEqual(self.client.get('/api/availability/overview/', {**self.params,'days':7}).status_code,503)

    def test_pending_durable_idempotent_and_no_local_double_booking(self):
        with patch('booking.availability_outage.source_read_cooling_down', return_value=True), patch('booking.api.notify_admin_pending_created'), patch('booking.mobile_api.notify_admin_pending_created'), patch('booking.api.send_booking_emails') as web_email, patch('booking.mobile_api.send_booking_emails') as app_email, self.captureOnCommitCallbacks(execute=True):
            first = self.public()
            retry = self.public()
            self.assertEqual(first.status_code,201,first.content)
            self.assertEqual(retry.status_code,200,retry.content)
            self.assertEqual(first.json()['appointment']['id'],retry.json()['appointment']['id'])
            self.assertTrue(first.json()['appointment']['external_confirmation_pending'])
            self.assertEqual(self.public('other-attempt').status_code,409)
            mobile = self.mobile()
            again = self.mobile()
            self.assertEqual(mobile.status_code,201,mobile.content)
            self.assertEqual(again.status_code,200,again.content)
            self.assertEqual(mobile.json()['appointment_id'],again.json()['appointment_id'])
            self.assertTrue(mobile.json()['external_confirmation_pending'])
            web_email.assert_not_called()
            app_email.assert_not_called()
        self.assertEqual(Appointment.objects.filter(status='new', simplybook_sync_state='queued',simplybook_booking_id__isnull=True).count(),2)

    def test_retryable_failure_and_conflict(self):
        with patch('booking.availability_outage.source_read_cooling_down', return_value=True):
            self.assertEqual(self.public().status_code,201)
        item = Appointment.objects.get(idempotency_key='outage-web')
        with patch('booking.simplybook_outbound.session', return_value=Mock()), patch('booking.simplybook_outbound.sync_existing', side_effect=RpcError('unavailable')):
            with self.assertRaises(CommandError):
                call_command('sync_simplybook_outbound_only')
        item.refresh_from_db()
        self.assertEqual(item.simplybook_sync_state,'queued')
        with patch('booking.simplybook_outbound.session', return_value=Mock()), patch('booking.simplybook_outbound.sync_existing', side_effect=SyncConflict('source_booking_conflict')), patch('booking.management.commands.sync_simplybook_outbound_only.notify_admin_sync_review'):
            call_command('sync_simplybook_outbound_only')
        item.refresh_from_db()
        self.assertEqual(item.simplybook_sync_state,'blocked')
        self.assertEqual(item.status,'new')

    def test_company_specific_rpc_routing(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"result": true}'
        with patch('booking.management.commands.simplybook_import.urllib.request.urlopen', return_value=response) as urlopen:
            rpc(LOGIN_URL,'getUserToken',['aplusesthetic','synthetic','synthetic'])
            self.assertEqual(urlopen.call_args.args[0].full_url,'https://user-api.simplybook.it/login')
            rpc(ADMIN_URL,'getCompanyInfo',[],headers={'X-Company-Login':'aplusesthetic'})
            self.assertEqual(urlopen.call_args.args[0].full_url,'https://user-api.simplybook.it/admin')
            rpc(ADMIN_URL,'getCompanyInfo',[],headers={'X-Company-Login':'another-company'})
            self.assertEqual(urlopen.call_args.args[0].full_url,ADMIN_URL)
