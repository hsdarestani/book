import json
import os
import tempfile
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import Appointment, BlockedPeriod, Customer, PatientRecord, Service, StaffMember, WorkingHour
from .services import available_slots


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class BookingApiTests(TestCase):
    def setUp(self):
        self.service = Service.objects.create(
            name='Beratung', slug='beratung', duration_minutes=30, buffer_minutes=0,
            active=True, bookable=True,
        )
        self.staff = StaffMember.objects.create(display_name='A+esthetic Team', role='team', active=True)
        self.staff.services.add(self.service)
        for weekday in range(7):
            WorkingHour.objects.create(staff=self.staff, weekday=weekday, start_time=time(9), end_time=time(18))

    def future_slot(self, days=2, hour=10):
        day = timezone.localdate() + timedelta(days=days)
        tz = timezone.get_current_timezone()
        return timezone.make_aware(datetime.combine(day, time(hour, 0)), tz)

    def web_payload(self, slot):
        return {
            'service_id': self.service.pk,
            'staff_id': self.staff.pk,
            'starts_at': slot.isoformat(),
            'first_name': 'Anna',
            'last_name': 'Muster',
            'email': 'anna@example.com',
            'phone': '015100000000',
            'returning_customer': False,
            'referral_source': 'Google',
            'marketing_opt_in': True,
            'cancellation_terms_accepted': True,
            'privacy_accepted': True,
        }

    def test_web_booking_disambiguates_legacy_duplicate_contacts(self):
        from .customer_identity import resolve_patient_identity
        payload = self.web_payload(self.future_slot())
        canonical = Customer.objects.create(first_name='Anna', last_name='Muster',
            email=payload['email'], phone='+4915100000000')
        duplicate = Customer.objects.create(first_name='Another', last_name='Muster',
            email=payload['email'], phone=payload['phone'])
        shared_phone = Customer.objects.create(first_name='Other', last_name='Person',
            email='other@example.com', phone=payload['phone'])
        record = PatientRecord.objects.create(customer=canonical, kind='note', title='Existing record')
        _, strict_conflict = resolve_patient_identity(email=payload['email'], phone=payload['phone'],
            first_name=payload['first_name'], last_name=payload['last_name'])
        self.assertEqual(strict_conflict, 'duplicate_email')
        response = self.client.post('/api/appointments/', data=json.dumps(payload),
            content_type='application/json', HTTP_IDEMPOTENCY_KEY='duplicate-resolved')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(Appointment.objects.get().customer_id, canonical.pk)
        self.assertEqual(Customer.objects.count(), 3)
        canonical.refresh_from_db()
        duplicate.refresh_from_db()
        shared_phone.refresh_from_db()
        record.refresh_from_db()
        self.assertEqual(canonical.phone, '+4915100000000')
        self.assertEqual(duplicate.first_name, 'Another')
        self.assertEqual(shared_phone.email, 'other@example.com')
        self.assertEqual(record.customer_id, canonical.pk)

    def test_web_booking_refuses_equal_best_identity_matches(self):
        payload = self.web_payload(self.future_slot())
        for _ in range(2):
            Customer.objects.create(first_name=payload['first_name'], last_name=payload['last_name'],
                email=payload['email'], phone=payload['phone'])
        response = self.client.post('/api/appointments/', data=json.dumps(payload),
            content_type='application/json')
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['error'], 'identity_conflict')
        self.assertEqual(Appointment.objects.count(), 0)
        self.assertEqual(Customer.objects.count(), 2)

    def test_web_booking_unique_three_field_match_preserves_contact(self):
        payload = self.web_payload(self.future_slot())
        canonical = Customer.objects.create(first_name='Anna', last_name='Muster',
            email=payload['email'], phone='+4915123456789')
        Customer.objects.create(first_name='Other', last_name='Person',
            email='other@example.com', phone=payload['phone'])
        response = self.client.post('/api/appointments/', data=json.dumps(payload),
            content_type='application/json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(Appointment.objects.get().customer_id, canonical.pk)
        canonical.refresh_from_db()
        self.assertEqual(canonical.phone, '+4915123456789')
        self.assertEqual(Customer.objects.count(), 2)

    def test_web_booking_refuses_shared_contacts_with_insufficient_name_evidence(self):
        payload = self.web_payload(self.future_slot())
        for first in ('Different', 'Other'):
            Customer.objects.create(first_name=first, last_name='Person',
                email=payload['email'], phone=payload['phone'])
        response = self.client.post('/api/appointments/', data=json.dumps(payload),
            content_type='application/json')
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['error'], 'identity_conflict')
        self.assertEqual(Appointment.objects.count(), 0)

    def test_health(self):
        response = self.client.get('/api/health/')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ok'])

    def test_services_and_staff(self):
        services = self.client.get('/api/services/').json()['services']
        self.assertIn('Beratung', {item['name'] for item in services})
        staff = self.client.get(f'/api/staff/?service_id={self.service.pk}').json()['staff']
        self.assertEqual(staff[0]['name'], 'A+esthetic Team')

    def test_availability_excludes_blocked_period(self):
        slot = self.future_slot()
        BlockedPeriod.objects.create(staff=self.staff, starts_at=slot, ends_at=slot + timedelta(hours=1), reason='Fortbildung')
        slots = available_slots(self.service, self.staff, slot.date())
        self.assertNotIn(slot, slots)

    def test_availability_overview_groups_available_days(self):
        response = self.client.get(f'/api/availability/overview/?service_id={self.service.pk}&staff_id={self.staff.pk}&days=7')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['days'])
        self.assertTrue(response.json()['days'][0]['slots'])

    def test_create_appointment_and_prevent_overlap(self):
        slot = self.future_slot()
        payload = self.web_payload(slot)
        response = self.client.post('/api/appointments/', data=json.dumps(payload), content_type='application/json', HTTP_IDEMPOTENCY_KEY='abc-1')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(Appointment.objects.count(), 1)
        item = Appointment.objects.get()
        self.assertEqual(item.referral_source, 'Google')
        self.assertTrue(item.cancellation_terms_accepted)
        repeat = self.client.post('/api/appointments/', data=json.dumps(payload), content_type='application/json', HTTP_IDEMPOTENCY_KEY='abc-1')
        self.assertEqual(repeat.status_code, 200)
        self.assertEqual(Appointment.objects.count(), 1)

        payload['email'] = 'other@example.com'
        overlap = self.client.post('/api/appointments/', data=json.dumps(payload), content_type='application/json', HTTP_IDEMPOTENCY_KEY='abc-2')
        self.assertEqual(overlap.status_code, 409)
        self.assertEqual(Appointment.objects.count(), 1)

    def test_web_booking_requires_phone_and_cancellation_terms(self):
        slot = self.future_slot()
        payload = self.web_payload(slot)
        payload['phone'] = ''
        response = self.client.post('/api/appointments/', data=json.dumps(payload), content_type='application/json')
        self.assertEqual(response.status_code, 400)
        payload['phone'] = '015100000000'
        payload['cancellation_terms_accepted'] = False
        response = self.client.post('/api/appointments/', data=json.dumps(payload), content_type='application/json')
        self.assertEqual(response.status_code, 400)

    def test_cancelled_appointment_releases_slot(self):
        slot = self.future_slot()
        customer = Customer.objects.create(first_name='A', last_name='B', email='a@b.de')
        Appointment.objects.create(
            customer=customer, service=self.service, staff=self.staff,
            starts_at=slot, ends_at=slot + timedelta(minutes=30), status='cancelled',
        )
        self.assertIn(slot, available_slots(self.service, self.staff, slot.date()))

    def test_past_and_far_dates_have_no_slots(self):
        self.assertEqual(available_slots(self.service, self.staff, timezone.localdate() - timedelta(days=1)), [])
        self.assertEqual(available_slots(self.service, self.staff, timezone.localdate() + timedelta(days=91)), [])

    @patch('booking.mobile_api.booking_source_availability', return_value=None)
    def test_mobile_slots_range_matches_daily_and_fetches_source_once(self, source_mock):
        slot = self.future_slot(days=2)
        day = slot.date()
        BlockedPeriod.objects.create(staff=self.staff, starts_at=slot,
                                     ends_at=slot + timedelta(hours=1), reason='Fortbildung')
        params = {'service_id': self.service.pk, 'staff_id': self.staff.pk, 'day': day.isoformat()}
        response = self.client.get('/api/mobile/slots/', {**params, 'days': 3})
        self.assertEqual(response.status_code, 200, response.content)
        source_mock.assert_called_once_with(self.service, self.staff, day, day + timedelta(days=2))
        data = response.json()
        self.assertEqual(data['range_days'], 3)
        self.assertEqual(len(data['days']), 3)
        self.assertNotIn(slot.isoformat(), data['days'][0]['slots'])
        for group in data['days']:
            daily = self.client.get('/api/mobile/slots/', {**params, 'day': group['date']})
            self.assertEqual(daily.status_code, 200, daily.content)
            self.assertEqual(daily.json()['slots'], group['slots'])
            self.assertNotIn('days', daily.json())

    @patch('booking.mobile_api.booking_source_availability', return_value=None)
    def test_mobile_slots_range_chunks_vendor_windows(self, source_mock):
        from .clinical_time import clinic_localdate
        day = clinic_localdate()
        response = self.client.get('/api/mobile/slots/', {
            'service_id': self.service.pk, 'staff_id': self.staff.pk,
            'day': day.isoformat(), 'days': 91,
        })
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(len(response.json()['days']), 91)
        self.assertEqual(source_mock.call_count, 4)
        self.assertEqual(
            [(args[2], args[3]) for args, kwargs in source_mock.call_args_list],
            [(day + timedelta(days=offset), day + timedelta(days=min(offset + 29, 90)))
             for offset in range(0, 91, 30)],
        )

    @patch('booking.mobile_api.public_availability_enabled', return_value=True)
    @patch('booking.mobile_api.integrated', return_value=True)
    @patch('booking.mobile_api.cached_source_window', return_value=({}, []))
    def test_legacy_daily_slots_use_same_canonical_window(self, window_mock, integrated_mock, enabled_mock):
        from .clinical_time import clinic_localdate
        today = clinic_localdate()
        for offset in (0, 1, 29):
            response = self.client.get('/api/mobile/slots/', {
                'service_id': self.service.pk, 'staff_id': self.staff.pk,
                'day': (today + timedelta(days=offset)).isoformat(),
            })
            self.assertEqual(response.status_code, 200, response.content)
            self.assertIn('slots', response.json())
        self.assertEqual(window_mock.call_count, 3)
        for args, kwargs in window_mock.call_args_list:
            self.assertEqual(args[2:], (today, today + timedelta(days=29)))

    @patch('booking.mobile_api.booking_source_availability')
    def test_mobile_slots_range_rejects_out_of_horizon_before_vendor_call(self, source_mock):
        response = self.client.get('/api/mobile/slots/', {
            'service_id': self.service.pk, 'staff_id': self.staff.pk,
            'day': self.future_slot(days=2).date().isoformat(), 'days': 91,
        })
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()['error'], 'invalid_day_range')
        source_mock.assert_not_called()

    def test_mobile_slots_aggregate_staff(self):
        slot = self.future_slot()
        response = self.client.get(f'/api/mobile/slots/?service_id={self.service.pk}&day={slot.date().isoformat()}')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn(slot.isoformat(), response.json()['slots'])

    @patch('booking.mobile_api._member')
    def test_mobile_booking_uses_canonical_booking_records(self, member_mock):
        member_mock.return_value = ({
            'email': 'mitglied@example.com',
            'phone': '015100000000',
            'first_name': 'Anna',
            'last_name': 'Muster',
        }, None)
        slot = self.future_slot()
        response = self.client.post(
            '/api/mobile/booking/',
            data=json.dumps({'service_id': self.service.pk, 'starts_at': slot.isoformat()}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201, response.content)
        item = Appointment.objects.get()
        self.assertEqual(item.source, 'app')
        self.assertEqual(item.customer.email, 'mitglied@example.com')

        listing = self.client.get('/api/mobile/booking/')
        self.assertEqual(listing.status_code, 200, listing.content)
        self.assertEqual(listing.json()['appointments'][0]['id'], str(item.public_id))
        self.assertEqual(listing.json()['next_appointment']['id'], str(item.public_id))

    @patch('booking.mobile_api._member')
    def test_unverified_ariane_booking_is_pending_and_populates_answers(self, member_mock):
        member_mock.return_value = ({'email':'synthetic@example.test','phone':'015100000000',
                                     'first_name':'Anna','last_name':'Test'}, None)
        self.staff.display_name = 'Frau Ariane Regaei'
        self.staff.save(update_fields=['display_name'])
        self.service = Service.objects.get(slug='aesthetische-erstberatung')
        self.staff.services.add(self.service)
        slot = self.future_slot()
        vendor_slots = ({slot.date().isoformat(): [slot]}, [])
        with (
            patch.dict(os.environ, {'SIMPLYBOOK_OUTBOUND_ENABLED': '1', 'SIMPLYBOOK_AVAILABILITY_ENABLED': '1'}),
            patch('booking.mobile_api.booking_source_availability', return_value=vendor_slots),
            patch('booking.mobile_api.sync_package', return_value={}),
            patch('booking.mobile_api.send_booking_emails') as email,
        ):
            response = self.client.post('/api/mobile/booking/', data=json.dumps({
                'service_id':self.service.pk,'staff_id':self.staff.pk,'starts_at':slot.isoformat()}),content_type='application/json')
            self.assertEqual(response.status_code,201,response.content)
            self.assertTrue(response.json()['external_confirmation_pending'])
            self.assertEqual(response.json()['status_code'],'new')
            email.assert_not_called()
        item = Appointment.objects.get()
        self.assertEqual(item.simplybook_sync_state,'queued')
        self.assertTrue(item.returning_customer_answered)
        self.assertFalse(item.returning_customer)
        self.assertEqual(item.referral_source,'Google')
        self.assertTrue(self.client.get('/api/mobile/booking/').json()['appointments'][0]['external_confirmation_pending'])

    @patch('booking.mobile_api._member')
    def test_mobile_cancel_releases_slot(self, member_mock):
        member_mock.return_value = ({
            'email': 'mitglied@example.com',
            'phone': '',
            'first_name': 'Anna',
            'last_name': 'Muster',
        }, None)
        slot = self.future_slot(days=3)
        customer = Customer.objects.create(first_name='Anna', last_name='Muster', email='mitglied@example.com')
        item = Appointment.objects.create(
            customer=customer,
            service=self.service,
            staff=self.staff,
            starts_at=slot,
            ends_at=slot + timedelta(minutes=30),
            status='confirmed',
            source='app',
        )
        response = self.client.post(
            f'/api/mobile/booking/{item.public_id}/change/',
            data=json.dumps({'action': 'cancel'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        item.refresh_from_db()
        self.assertEqual(item.status, 'cancelled')
        self.assertIn(slot, available_slots(self.service, self.staff, slot.date()))


    @patch('booking.mobile_api._member')
    def test_mobile_cancel_deadline_is_enforced_and_visible(self, member_mock):
        member_mock.return_value = ({
            'email': 'mitglied@example.com',
            'phone': '', 'first_name': 'Anna', 'last_name': 'Muster',
        }, None)
        customer = Customer.objects.create(first_name='Anna', last_name='Muster', email='mitglied@example.com')
        start = timezone.now() + timedelta(hours=12)
        item = Appointment.objects.create(
            customer=customer, service=self.service, staff=self.staff,
            starts_at=start, ends_at=start + timedelta(minutes=30),
            status='confirmed', source='app',
        )
        manageable = self.client.get('/api/mobile/booking/manageable/')
        self.assertEqual(manageable.status_code, 200)
        self.assertEqual(manageable.json()['change_deadline_hours'], 24)
        self.assertEqual(manageable.json()['appointments'][0]['change_allowed'], False)
        response = self.client.post(
            f'/api/mobile/booking/{item.public_id}/change/',
            data=json.dumps({'action': 'cancel'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'change_deadline_passed')
        item.refresh_from_db()
        self.assertEqual(item.status, 'confirmed')

    def test_booking_confirmation_email_has_secure_account_management_link(self):
        from django.core import mail
        from .emails import send_customer_booking_email
        customer = Customer.objects.create(first_name='Anna', last_name='Muster', email='mitglied@example.com')
        start = self.future_slot(days=3)
        item = Appointment.objects.create(
            customer=customer, service=self.service, staff=self.staff,
            starts_at=start, ends_at=start + timedelta(minutes=30),
            status='confirmed', source='app',
        )
        send_customer_booking_email(item)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertIn('https://app.a-esthetic.de/?bereich=termine', message.body)
        self.assertIn('24 Stunden vor Terminbeginn', message.body)
        self.assertIn('Termin stornieren · ohne Anmeldung', message.alternatives[0][0])
        self.assertIn('/stornieren/?token=', message.alternatives[0][0])
        self.assertIn('Termin ohne Anmeldung stornieren:', message.body)


class PatientFileTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings_override = override_settings(
            PATIENT_FILES_ROOT=Path(self.tmp.name),
            PATIENT_FILE_MAX_BYTES=1024 * 1024,
            PATIENT_FILE_ALLOWED_EXTENSIONS={'.jpg', '.pdf', '.txt'},
        )
        self.settings_override.enable()
        self.user = get_user_model().objects.create_user(username='aktenadmin', password='secret', is_staff=True)
        self.customer = Customer.objects.create(
            first_name='Mina', last_name='Beispiel', email='mina@example.com', phone='015100000001'
        )

    def tearDown(self):
        self.settings_override.disable()
        self.tmp.cleanup()
        super().tearDown()

    def test_patient_file_requires_staff_login(self):
        response = self.client.get(f'/verwaltung/patienten/{self.customer.pk}/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/verwaltung/login/', response.url)

    def test_staff_can_upload_and_privately_read_photo(self):
        self.client.force_login(self.user)
        upload = SimpleUploadedFile('before.jpg', b'fake-jpeg-content', content_type='image/jpeg')
        response = self.client.post(
            f'/verwaltung/patienten/{self.customer.pk}/',
            data={'action': 'add_record', 'kind': 'photo', 'title': 'Vorher', 'note': 'Vor der Behandlung', 'file': upload},
        )
        self.assertEqual(response.status_code, 302)
        record = PatientRecord.objects.get(customer=self.customer)
        self.assertEqual(record.kind, 'photo')
        self.assertEqual(record.uploaded_by, self.user)
        stored = Path(self.tmp.name) / record.stored_name
        self.assertTrue(stored.exists())

        response = self.client.get(f'/verwaltung/patienten/{self.customer.pk}/datei/{record.public_id}/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'private, no-store, max-age=0')

        self.client.logout()
        response = self.client.get(f'/verwaltung/patienten/{self.customer.pk}/datei/{record.public_id}/')
        self.assertEqual(response.status_code, 302)

    def test_note_without_file_is_supported(self):
        self.client.force_login(self.user)
        response = self.client.post(
            f'/verwaltung/patienten/{self.customer.pk}/',
            data={'action': 'add_record', 'kind': 'note', 'title': 'Interne Notiz', 'note': 'Kontrolle in zwei Wochen.'},
        )
        self.assertEqual(response.status_code, 302)
        record = PatientRecord.objects.get(customer=self.customer)
        self.assertEqual(record.kind, 'note')
        self.assertFalse(record.has_file)

    def test_executable_upload_is_rejected(self):
        self.client.force_login(self.user)
        upload = SimpleUploadedFile('bad.exe', b'not-allowed', content_type='application/octet-stream')
        response = self.client.post(
            f'/verwaltung/patienten/{self.customer.pk}/',
            data={'action': 'add_record', 'kind': 'document', 'file': upload},
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn('notice=file-type', response.url)
        self.assertEqual(PatientRecord.objects.count(), 0)

    def test_delete_record_removes_private_file(self):
        self.client.force_login(self.user)
        upload = SimpleUploadedFile('form.pdf', b'%PDF-test', content_type='application/pdf')
        self.client.post(
            f'/verwaltung/patienten/{self.customer.pk}/',
            data={'action': 'add_record', 'kind': 'form', 'title': 'Einwilligung', 'file': upload},
        )
        record = PatientRecord.objects.get(customer=self.customer)
        path = Path(self.tmp.name) / record.stored_name
        self.assertTrue(path.exists())
        response = self.client.post(
            f'/verwaltung/patienten/{self.customer.pk}/',
            data={'action': 'delete_record', 'record_id': record.pk},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(path.exists())
        self.assertFalse(PatientRecord.objects.filter(pk=record.pk).exists())
