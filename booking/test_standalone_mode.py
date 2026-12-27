import json
import os
from datetime import timedelta, time
from unittest.mock import patch

from django.core import signing
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .email_cancellation import EMAIL_CANCEL_SALT, cancellation_token
from .models import Appointment, Customer, Service, StaffMember, WorkingHour
from .operating_mode import independent_mode
from .services import available_slots, create_appointment
from .simplybook_writeback import change_locked, source_editable


@override_settings(BOOKING_OPERATING_MODE='standalone')
class StandaloneBookingTests(TestCase):
    def setUp(self):
        self.staff = StaffMember.objects.create(display_name='Frau Ariane Regaei')
        self.service = Service.objects.create(
            name='Standalone test', slug='standalone-test', duration_minutes=30,
            buffer_minutes=0,
        )
        self.staff.services.add(self.service)
        for weekday in range(6):
            WorkingHour.objects.create(
                staff=self.staff, weekday=weekday,
                start_time=time(10), end_time=time(18),
            )
        self.customer = Customer.objects.create(
            first_name='Test', last_name='Patient', email='standalone@example.test',
        )
        self.starts = (timezone.localtime() + timedelta(days=2)).replace(
            hour=11, minute=0, second=0, microsecond=0,
        )
        while self.starts.weekday() == 6:
            self.starts += timedelta(days=1)

    def test_standalone_mode_ignores_vendor_flags(self):
        with patch.dict(os.environ, {
            'BOOKING_OPERATING_MODE': 'standalone',
            'SIMPLYBOOK_OUTBOUND_ENABLED': '1',
            'SIMPLYBOOK_AVAILABILITY_ENABLED': '1',
        }, clear=False):
            self.assertTrue(independent_mode())
            from .simplybook_outbound import public_availability_enabled, public_sync_enabled
            self.assertFalse(public_sync_enabled())
            self.assertFalse(public_availability_enabled())

    def test_sunday_is_closed_for_slots_and_direct_booking(self):
        sunday = self.starts + timedelta(days=(6 - self.starts.weekday()) % 7)
        self.assertEqual(sunday.weekday(), 6)
        self.assertEqual(available_slots(self.service, self.staff, sunday), [])
        with self.assertRaises(ValueError):
            create_appointment(
                customer=self.customer, service=self.service, staff=self.staff,
                starts_at=sunday.replace(hour=11), idempotency_key='standalone-sunday',
            )

    def test_linked_appointment_can_be_changed_without_vendor(self):
        item = Appointment.objects.create(
            customer=self.customer, service=self.service, staff=self.staff,
            starts_at=self.starts, ends_at=self.starts + timedelta(minutes=30),
            status='confirmed', source='web', idempotency_key='web-linked-test',
            simplybook_booking_id='1203', simplybook_sync_state='linked',
        )
        self.assertTrue(source_editable(item))
        replacement = self.starts + timedelta(hours=1)
        with patch('booking.simplybook_writeback.session', side_effect=AssertionError('vendor must not be called')):
            self.assertTrue(change_locked(item, starts_at=replacement))
        item.refresh_from_db()
        self.assertEqual(item.starts_at, replacement)
        with patch('booking.simplybook_writeback.session', side_effect=AssertionError('vendor must not be called')):
            self.assertTrue(change_locked(item, cancel=True))
        item.refresh_from_db()
        self.assertEqual(item.status, 'cancelled')

    @patch('booking.email_cancellation._post_internal', return_value={'ok': True})
    def test_email_cancel_allows_imported_record_locally(self, release):
        item = Appointment.objects.create(
            customer=self.customer, service=self.service, staff=self.staff,
            starts_at=self.starts, ends_at=self.starts + timedelta(minutes=30),
            status='confirmed', source='web', idempotency_key='simplybook-1203',
            simplybook_booking_id='1203', simplybook_sync_state='linked',
        )
        item.refresh_from_db()
        response = self.client.post(
            reverse('booking:email_booking_cancel', args=[item.public_id]),
            {'token': cancellation_token(item)},
        )
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, 'cancelled')

    def test_sync_commands_are_noops_in_standalone_mode(self):
        for command in (
            'sync_simplybook_continuous', 'sync_simplybook_outbound_only',
            'sync_simplybook_notes', 'fix_simplybook_owner',
        ):
            call_command(command)

