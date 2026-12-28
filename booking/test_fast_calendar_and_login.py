from datetime import datetime, time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .models import Appointment, BlockedPeriod, Customer, Service, StaffMember, WorkingHour


TEST_STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class FastCalendarDayApiTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='calendar-admin',
            password='secret-pass',
            is_staff=True,
        )
        self.service = Service.objects.create(
            name='Botox',
            slug='test-botox-fast-calendar',
            duration_minutes=30,
            buffer_minutes=0,
            active=True,
            bookable=True,
        )
        self.staff = StaffMember.objects.create(
            display_name='Frau Ariane Regaei',
            role='team',
            active=True,
        )
        self.staff.services.add(self.service)
        for weekday in range(7):
            WorkingHour.objects.create(
                staff=self.staff,
                weekday=weekday,
                start_time=time(9, 0),
                end_time=time(18, 0),
                active=True,
            )
        self.customer = Customer.objects.create(
            first_name='Anna',
            last_name='Muster',
            email='anna.fast@example.com',
            phone='015100000009',
        )
        self.day = timezone.localdate() + timedelta(days=2)
        tz = timezone.get_current_timezone()
        self.starts_at = timezone.make_aware(datetime.combine(self.day, time(10, 0)), tz)
        self.appointment = Appointment.objects.create(
            customer=self.customer,
            service=self.service,
            staff=self.staff,
            starts_at=self.starts_at,
            ends_at=self.starts_at + timedelta(minutes=30),
            status='confirmed',
        )
        self.block = BlockedPeriod.objects.create(
            staff=self.staff,
            starts_at=self.starts_at + timedelta(hours=2),
            ends_at=self.starts_at + timedelta(hours=3),
            reason='[NOTE][STAFF] Rückruf',
        )

    @override_settings(STORAGES=TEST_STORAGES)
    def test_admin_calendar_exposes_doctor_count_and_import_overlap_warning(self):
        # Imported appointments may overlap without being written through the
        # normal validated booking form. Both must stay discoverable by staff.
        import_dt = self.starts_at
        second_customer = Customer.objects.create(
            first_name='Lisa', last_name='Muster',
            email='lisa-import@example.invalid', phone='+49000000997')
        Appointment.objects.create(
            customer=second_customer, service=self.service, staff=self.staff,
            starts_at=import_dt, ends_at=import_dt + timedelta(minutes=30),
            status='confirmed', source='admin', idempotency_key='simplybook-test-overlap')
        second_staff = StaffMember.objects.create(
            display_name='Qamar Hameed', role='doctor', active=True)
        self.client.force_login(self.user)
        response = self.client.get('/verwaltung/', {
            'staff': self.staff.pk, 'date': self.day.isoformat(), 'cal_view': 'day'})
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')
        self.assertIn('2 Termine', content)
        self.assertIn('0 Termine', content)
        self.assertIn('Überschneidende Termine', content)
        self.assertIn('Beide Buchungen bleiben sichtbar', content)
        api_response = self.client.get('/verwaltung/api/calendar-day/', {
            'staff': self.staff.pk, 'date': self.day.isoformat()})
        self.assertEqual(len(api_response.json()['appointments']), 2)
        self.assertTrue(StaffMember.objects.filter(pk=second_staff.pk).exists())

    @override_settings(STORAGES=TEST_STORAGES)
    def test_op_calendar_geometry_matches_fast_api_and_server_render(self):
        # The calendar must hide 08:00–10:00 while keeping the initial HTML,
        # API geometry, and fast client navigation aligned at 10:00.
        from .views import _calendar_position
        from .calendar_admin_api import _position

        op = BlockedPeriod.objects.create(
            staff=self.staff, starts_at=self.starts_at,
            ends_at=self.starts_at + timedelta(hours=10),
            reason='[BLOCKNOTE][STAFF] OP',
        )
        self.client.force_login(self.user)
        api = self.client.get('/verwaltung/api/calendar-day/', {
            'staff': self.staff.pk, 'date': self.day.isoformat(),
        }).json()
        operation = next(block for block in api['blocks'] if block['id'] == op.pk)
        self.assertEqual(operation['start'], '10:00')
        self.assertEqual(operation['end'], '20:00')
        self.assertEqual(operation['top'], 0)
        self.assertEqual(operation['height'], 100)
        self.assertEqual(
            _calendar_position(op.starts_at, op.ends_at),
            _position(op.starts_at, op.ends_at),
        )
        page = self.client.get('/verwaltung/kalender/', {
            'staff': self.staff.pk, 'date': self.day.isoformat(),
        })
        self.assertEqual(page.status_code, 200)
        html = page.content.decode('utf-8')
        time_axis = html.split('class="sb-time-axis">', 1)[1].split('</div>', 1)[0]
        self.assertIn('>10:00</span>', time_axis)
        self.assertIn('>20:00</span>', time_axis)
        self.assertNotIn('>08:00</span>', time_axis)
        self.assertIn(
            f'top:{operation["top"]}%;height:{operation["height"]}%;',
            html,
        )

    @override_settings(STORAGES=TEST_STORAGES)
    def test_hidden_early_hours_are_excluded_but_spanning_block_is_clipped(self):
        from .views import _calendar_position
        tz = timezone.get_current_timezone()
        at = lambda hour, minute=0: timezone.make_aware(
            datetime.combine(self.day, time(hour, minute)), tz
        )
        early = BlockedPeriod.objects.create(
            staff=self.staff, starts_at=at(8), ends_at=at(9),
            reason='[NOTE][STAFF] Frühe Notiz',
        )
        spanning = BlockedPeriod.objects.create(
            staff=self.staff, starts_at=at(9, 30), ends_at=at(10, 30),
            reason='[BLOCKNOTE][STAFF] Vorbereitung',
        )
        self.client.force_login(self.user)
        api = self.client.get('/verwaltung/api/calendar-day/', {
            'staff': self.staff.pk, 'date': self.day.isoformat(),
        }).json()
        ids = {item['id'] for item in api['blocks']}
        self.assertNotIn(early.pk, ids)
        self.assertIn(spanning.pk, ids)
        segment = next(item for item in api['blocks'] if item['id'] == spanning.pk)
        self.assertEqual(segment['top'], 0)
        self.assertEqual(segment['height'], 5)
        self.assertEqual(_calendar_position(at(9, 30), at(10, 30)), (0, 5))
        response = self.client.get('/verwaltung/kalender/', {
            'staff': self.staff.pk, 'date': self.day.isoformat(),
        })
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        calendar_section = html.split('id="kalender"', 1)[1].split('id="termine"', 1)[0]
        self.assertIn('Vorbereitung', calendar_section)
        self.assertNotIn('Frühe Notiz', calendar_section)

    def test_mobile_add_button_stays_at_bottom_right_not_above_timeline(self):
        from pathlib import Path
        css = (
            Path(__file__).resolve().parent.parent / 'static' /
            'booking' / 'admin-calendar-mobile-v2.css'
        ).read_text(encoding='utf-8')
        self.assertIn('position:fixed!important;', css)
        self.assertIn('inset:auto 16px max(18px,env(safe-area-inset-bottom,0px)) auto!important;', css)
        self.assertIn('bottom:calc(100% + 10px)!important;', css)
        self.assertNotIn('Move the add control into its own compact toolbar', css)
        self.assertNotIn('content:"Hinzufügen"', css)

    def test_calendar_day_api_requires_staff_login(self):
        response = self.client.get(
            '/verwaltung/api/calendar-day/',
            {'staff': self.staff.pk, 'date': self.day.isoformat()},
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn('/verwaltung/login/', response.url)

    def test_calendar_day_api_returns_lightweight_day_payload(self):
        self.client.force_login(self.user)
        response = self.client.get(
            '/verwaltung/api/calendar-day/',
            {'staff': self.staff.pk, 'date': self.day.isoformat()},
        )
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['date'], self.day.isoformat())
        self.assertEqual(payload['staff_id'], self.staff.pk)
        self.assertEqual(payload['appointments'][0]['id'], self.appointment.pk)
        self.assertEqual(payload['appointments'][0]['customer_name'], 'Anna Muster')
        self.assertEqual(payload['appointments'][0]['start'], '10:00')
        self.assertEqual(payload['blocks'][0]['id'], self.block.pk)
        self.assertEqual(payload['blocks'][0]['kind'], 'note')
        self.assertEqual(payload['blocks'][0]['text'], 'Rückruf')
        self.assertTrue(payload['ranges'])
        self.assertIn('no-store', response['Cache-Control'])

    @patch.dict('os.environ', {'SIMPLYBOOK_ADMIN_WRITEBACK_ENABLED': 'true', 'SIMPLYBOOK_CALENDAR_WRITEBACK_ENABLED': '1'})
    def test_fast_day_preserves_imported_appointment_and_note_revision_gates(self):
        from .admin_views import _appointment_payload as initial_appointment, _block_payload as initial_block
        from .management.commands.sync_simplybook_notes import _marker
        from .models import SimplyBookCalendarRevision

        self.appointment.idempotency_key = 'simplybook-123'
        self.appointment.save(update_fields=['idempotency_key', 'updated_at'])
        self.block.reason = '[NOTE][STAFF] Synthetic' + _marker(45)
        self.block.save(update_fields=['reason'])
        revision = SimplyBookCalendarRevision.objects.create(block=self.block, source_id=45, digest='a' * 64)
        missing = BlockedPeriod.objects.create(staff=self.staff, starts_at=self.starts_at + timedelta(hours=4),
            ends_at=self.starts_at + timedelta(hours=5), reason='[BLOCKNOTE][STAFF] Synthetic' + _marker(46))
        self.client.force_login(self.user)
        result = self.client.get('/verwaltung/api/calendar-day/', {'staff': self.staff.pk, 'date': self.day.isoformat()}).json()
        appointment = result['appointments'][0]
        for key in ('source_managed', 'source_editable', 'revision'):
            self.assertEqual(appointment[key], initial_appointment(self.appointment)[key])
        self.assertTrue(appointment['source_managed'])
        self.assertTrue(appointment['source_editable'])
        self.assertTrue(appointment['revision'])
        blocks = {item['id']: item for item in result['blocks']}
        for key in ('source_managed', 'source_editable', 'source_revision', 'text'):
            self.assertEqual(blocks[self.block.pk][key], initial_block(self.block)[key])
        self.assertEqual(blocks[self.block.pk]['source_revision'], revision.pk)
        self.assertEqual(blocks[self.block.pk]['text'], 'Synthetic')
        self.assertTrue(blocks[self.block.pk]['source_editable'])
        self.assertTrue(blocks[missing.pk]['source_managed'])
        self.assertFalse(blocks[missing.pk]['source_editable'])
        self.assertEqual(blocks[missing.pk]['source_revision'], '')
        self.assertEqual(blocks[missing.pk]['text'], 'Synthetic')
        self.appointment.simplybook_sync_state = 'review'
        self.appointment.save(update_fields=['simplybook_sync_state'])
        locked = self.client.get('/verwaltung/api/calendar-day/', {'staff': self.staff.pk, 'date': self.day.isoformat()}).json()['appointments'][0]
        self.assertFalse(locked['source_editable'])

    @override_settings(STORAGES=TEST_STORAGES)
    def test_calendar_exposes_synthetic_buffer_without_creating_block(self):
        self.service.buffer_minutes = 10
        self.service.save(update_fields=['buffer_minutes'])
        self.appointment.ends_at = self.starts_at + timedelta(minutes=40)
        self.appointment.treatment_minutes_at_booking = 30
        self.appointment.save(update_fields=['ends_at', 'treatment_minutes_at_booking'])
        self.client.force_login(self.user)
        payload = self.client.get('/verwaltung/api/calendar-day/', {
            'staff': self.staff.pk, 'date': self.day.isoformat(),
        }).json()
        self.assertEqual(len(payload['buffers']), 1)
        buffer = payload['buffers'][0]
        self.assertEqual((buffer['start'], buffer['end'], buffer['duration_minutes']), ('10:30', '10:40', 10))
        self.assertFalse(BlockedPeriod.objects.filter(reason__contains='Pufferzeit').exists())
        html = self.client.get('/verwaltung/kalender/', {
            'staff': self.staff.pk, 'date': self.day.isoformat(),
        }).content.decode()
        self.assertIn('Pufferzeit', html)


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    STORAGES=TEST_STORAGES,
)
class AdminLoginCsrfRecoveryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='login-admin',
            password='secret-pass',
            is_staff=True,
        )

    def test_login_page_is_never_cached(self):
        response = self.client.get('/verwaltung/login/')
        self.assertEqual(response.status_code, 200)
        cache_control = response.get('Cache-Control', '')
        self.assertIn('no-store', cache_control)
        self.assertIn('no-cache', cache_control)

    def test_stale_or_missing_csrf_login_recovers_with_fresh_form(self):
        csrf_client = Client(enforce_csrf_checks=True)
        response = csrf_client.post(
            '/verwaltung/login/',
            {'username': 'login-admin', 'password': 'secret-pass'},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith('/verwaltung/login/?csrf=refresh'))

    def test_normal_login_redirects_directly_to_dashboard(self):
        response = self.client.get('/verwaltung/login/')
        token = response.cookies['csrftoken'].value
        response = self.client.post(
            '/verwaltung/login/',
            {
                'username': 'login-admin',
                'password': 'secret-pass',
                'csrfmiddlewaretoken': token,
            },
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/verwaltung/dashboard/')
