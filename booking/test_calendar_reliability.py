import json
import os
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from .clinical_time import parse_clinic_wall_time
from .models import (Appointment, BlockedPeriod, Customer, ExternalSyncState, MobileStaffCancellation,
                     Service, StaffMember)
from .simplybook_calendar import WRITE_STATE
from .simplybook_outbound import ARIANE


@patch.dict(os.environ, BOOKING_OPERATING_MODE='standalone', SIMPLYBOOK_CALENDAR_WRITEBACK_ENABLED='1',
            SIMPLYBOOK_ADMIN_WRITEBACK_ENABLED='true')
class LocalCalendarTests(TestCase):
    def setUp(self):
        self.member = StaffMember.objects.create(display_name=ARIANE)
        self.actor = {'id': 42, 'role': 'admin'}
        self.enterContext(patch('booking.mobile_staff_api._verify', return_value=(self.actor, 200)))
        for path in ('simplybook_calendar._notes_session', 'simplybook_writeback.session',
                     'mobile_staff_api.session', 'mobile_staff_api._notes_session'):
            self.enterContext(patch('booking.' + path, side_effect=AssertionError('vendor access')))
        self.block = dict(staff_id=self.member.pk, date='2027-05-16', start='09:30', end='11:30',
                          kind='block', text='Test', operation='create', key=str(uuid4()))
        ExternalSyncState.objects.update_or_create(source=WRITE_STATE, defaults={'metadata': {'pending':'legacy'}})

    def send(self, path, data, status=200):
        response = self.client.post('/api/mobile/staff/'+path+'/', json.dumps(data), content_type='application/json')
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def day(self):
        return self.client.get('/api/mobile/staff/calendar/?start=2027-05-16&days=1').json()

    def appointment(self, **kw):
        service = Service.objects.get_or_create(slug='aesthetische-erstberatung', defaults={
            'name':'Synthetic consultation', 'duration_minutes':30, 'buffer_minutes':0})[0]
        self.member.services.add(service)
        customer = Customer.objects.create(first_name='Test', last_name='Calendar', email='p0@example.test')
        start = parse_clinic_wall_time('2027-05-16','10:00')
        return Appointment.objects.create(staff=self.member, service=service, customer=customer, source='admin',
            status='new', starts_at=start, ends_at=start+timedelta(minutes=30), **kw)

    def test_december_buffer_appointment_and_period_lifecycle(self):
        from datetime import date, time
        from .models import WorkingHour
        day = '2026-12-30'
        service = Service.objects.create(name='Synthetic', slug='synthetic-reservation', duration_minutes=30,
                                         buffer_minutes=10, active=True, bookable=True)
        self.member.services.add(service)
        WorkingHour.objects.create(staff=self.member, weekday=date.fromisoformat(day).weekday(),
                                   start_time=time(10), end_time=time(19))
        patient = Customer.objects.create(first_name='Synthetic', last_name='Calendar', email='buffer@example.invalid')
        def read():
            data = self.client.get('/api/mobile/staff/calendar/', {'start': day, 'days': 1}).json()
            return {key: [row for row in data[key] if row['staff_id'] == self.member.pk]
                    for key in ('appointments','blocks','buffers')}

        booking = dict(operation='create', staff_id=self.member.pk, service_id=service.pk,
                       customer_id=patient.pk, date=day, start='14:30', key=str(uuid4()))
        with patch('booking.mobile_staff_api.send_customer_booking_email') as email, \
                patch('booking.mobile_staff_api.notify_admin_created') as admin, \
                self.captureOnCommitCallbacks(execute=True):
            ident = self.send('appointment', booking)['id']
            self.assertTrue(self.send('appointment', booking)['replayed'])
        email.assert_called_once()
        admin.assert_called_once()
        self.send('appointment', dict(booking, key=str(uuid4()), start='15:00'), 409)
        pause = dict(self.block, date=day, start='15:15', end='15:30')
        self.send('block', pause)
        data = read()
        self.assertEqual(len(data['appointments']), 1)
        self.assertEqual(len(data['blocks']), 1)
        self.assertEqual(len(data['buffers']), 1)
        appt, buffer = data['appointments'][0], data['buffers'][0]
        self.assertEqual((appt['treatment_minutes'], appt['buffer_minutes'], appt['end']), (30,10,'15:10'))
        self.assertEqual((buffer['appointment_id'],buffer['start'],buffer['end']), (ident,'15:00','15:10'))
        denied = self.send('block', dict(pause, key=str(uuid4()),start='15:00',end='15:15'),409)
        self.assertIn('Pufferzeit',denied['message'])
        self.assertIn('15:10',denied['message'])
        self.send('block', dict(pause, key=str(uuid4()),start='15:05',end='15:15'),409)
        self.send('block', dict(pause, key=str(uuid4()),start='15:11',end='15:15'),400)

        gap = dict(pause, key=str(uuid4()), start='15:10', end='15:15')
        block_id = self.send('block', gap)['id']
        self.assertTrue(self.send('block', gap)['replayed'])
        def period(pk):
            return next(row for row in read()['blocks'] if row['id']==pk)
        rev = period(block_id)['revision']
        edit = dict(gap, key=str(uuid4()), operation='update', id=block_id, text='Neu', revision=rev)
        self.send('block',edit)
        self.send('block',dict(edit, key=str(uuid4()), operation='delete'),409)
        self.send('block',dict(edit, key=str(uuid4()), operation='delete',revision=period(block_id)['revision']))
        note = dict(pause,key=str(uuid4()),kind='note',text='Rückruf')
        note_id = self.send('block',note)['id']
        note_edit = dict(note,key=str(uuid4()),operation='update',id=note_id,
                         text='Prüfen', revision=period(note_id)['revision'])
        self.send('block',note_edit)
        self.assertEqual(period(note_id)['text'],'Prüfen')
        self.send('block',dict(note_edit,operation='delete',key=str(uuid4()),revision=period(note_id)['revision']))
        move = dict(booking, key=str(uuid4()), operation='update', id=ident, start='15:30',
                    status='confirmed', revision=appt['revision'])
        self.send('appointment',move)
        self.send('appointment',dict(move,key=str(uuid4()),start='16:00'),409)
        moved = read()['appointments'][0]
        self.assertEqual((moved['start'],moved['end']), ('15:30','16:10'))
        cancel = dict(operation='cancel',key=str(uuid4()),id=ident,revision=moved['revision'])
        self.send('appointment',cancel)
        self.assertTrue(self.send('appointment',cancel)['replayed'])
        self.assertFalse(read()['appointments'])
        self.assertFalse(read()['buffers'])
        self.assertEqual(len(read()['blocks']),1)
        self.assertEqual(Appointment.objects.get(pk=ident).status,'cancelled')
        self.assertEqual(MobileStaffCancellation.objects.filter(appointment_id=ident).count(),1)

    def test_web_gap_and_stale_editor(self):
        from django.contrib.auth import get_user_model
        from .local_calendar import block_revision
        self.client.force_login(get_user_model().objects.create_user(username='synthetic-web', is_staff=True, is_superuser=True))
        session=self.client.session
        session['aplus_app_admin']=True
        session.save()
        url='/verwaltung/kalender/'
        item=self.appointment(treatment_minutes_at_booking=20)
        item.ends_at += timedelta(minutes=10)
        item.save()
        payload=dict(staff_id=self.member.pk,block_date=self.block['date'],block_start='10:30',
                     block_end='10:45',block_scope='staff',action='add_calendar_block')
        self.assertIn('block-error', self.client.post(url, payload).url)
        self.assertNotIn('block-error', self.client.post(url, dict(payload,block_start='10:40')).url)
        period = BlockedPeriod.objects.get(staff=self.member)
        stale = block_revision(period)
        period.reason = '[BLOCKNOTE][STAFF] Bearbeitet'
        period.save()
        self.assertIn('block-stale', self.client.post(url, dict(action='delete_calendar_item',
                      staff_id=self.member.pk,block_id=period.pk,item_revision=stale)).url)
        self.assertTrue(BlockedPeriod.objects.filter(pk=period.pk).exists())
        self.assertIn('appointment-edit-error', self.client.post(url, dict(action='edit_appointment',
                      appointment_id=item.pk,appointment_staff_id=self.member.pk,service_id=item.service_id,
                      customer_id=item.customer_id,appointment_date=self.block['date'],appointment_time='11:00',
                      status='confirmed',appointment_revision='stale')).url)
        item.refresh_from_db()
        self.assertEqual(item.status,'new')

    def test_create_update_delete_and_replay(self):
        ident = self.send('block', self.block)['id']
        self.assertTrue(self.send('block', self.block)['replayed'])
        self.send('block', dict(self.block, end='12:30'), 409)
        self.assertEqual(self.send('block', dict(self.block, key=str(uuid4())))['id'], ident)
        self.assertEqual([x['id'] for x in self.day()['blocks']], [ident])
        update = dict(self.block, id=ident, operation='update', key=str(uuid4()), end='11:45')
        self.send('block', update)
        self.assertEqual(self.day()['blocks'][0]['end'],'11:45')
        delete = dict(operation='delete', id=ident, staff_id=self.member.pk, key=str(uuid4()))
        self.send('block', delete)
        self.assertTrue(self.send('block', delete)['replayed'])
        self.assertFalse(self.day()['blocks'])
        self.assertEqual(ExternalSyncState.objects.get(source=WRITE_STATE).metadata, {'pending':'legacy'})

    def test_cancel_review(self):
        item = self.appointment(simplybook_sync_state='review', simplybook_event_id='8',
            simplybook_client_id='98765', simplybook_remote_ends_at=timezone.now())
        cmd = dict(id=item.pk, operation='cancel', revision=item.updated_at.isoformat(), key=str(uuid4()))
        self.send('appointment',dict(cmd,revision='2000-01-01T00:00:00Z'),409)
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            self.send('appointment',cmd)
            self.send('appointment',dict(cmd,key=str(uuid4())))
            self.assertTrue(self.send('appointment',cmd)['replayed'])
        self.assertFalse(callbacks)
        item.refresh_from_db()
        self.assertEqual((item.status,item.simplybook_client_id),('cancelled','98765'))
        self.assertFalse(self.day()['appointments'])
        self.assertEqual(MobileStaffCancellation.objects.count(),1)

    def test_overlap(self):
        self.appointment()
        self.assertIn('Termin',self.send('block',self.block,409)['message'])
        self.assertFalse(BlockedPeriod.objects.filter(staff=self.member).exists())

    def test_delivery_runs_once_outside_request_and_skips_historical_records(self):
        item = self.appointment(simplybook_booking_id='582',simplybook_sync_state='linked')
        historic = MobileStaffCancellation.objects.create(booking_public_id=uuid4())
        cmd = dict(id=item.pk, operation='cancel', revision=item.updated_at.isoformat(), key=str(uuid4()))
        root='booking.management.commands.reconcile_mobile_cancellations.'
        with (patch(root+'_post_internal',side_effect=[{'ok':False},{'ok':True}]) as relay,
              patch(root+'notify_admin_source_changed') as admin, patch(root+'notify_admin_changed') as customer):
            self.send('appointment',cmd)
            admin.assert_not_called()
            relay.assert_not_called()
            call_command('deliver_staff_booking_alerts')
            admin.assert_called_once()
            customer.assert_not_called()
            MobileStaffCancellation.objects.filter(appointment=item).update(next_attempt_at=timezone.now())
            call_command('deliver_staff_booking_alerts')
            self.send('appointment',cmd)
            call_command('deliver_staff_booking_alerts')
            admin.assert_called_once()
            customer.assert_called_once()
            self.assertEqual(relay.call_count,2)
            historic.refresh_from_db()
            self.assertEqual(historic.attempts,0)
            item.refresh_from_db()
            self.assertEqual(item.simplybook_booking_id,'582')

    def test_stale_block_revision_and_import_marker(self):
        from .management.commands.sync_simplybook_notes import _marker
        ident = self.send('block', self.block)['id']
        marker = _marker(421)
        BlockedPeriod.objects.filter(pk=ident).update(reason='[BLOCKNOTE][STAFF] Test'+marker)
        data = self.day()['blocks'][0]
        self.assertTrue(data['editable'])
        change = dict(self.block, operation='update', id=ident, key=str(uuid4()), revision=data['revision'], text='Changed')
        self.send('block',change)
        self.send('block',dict(change,key=str(uuid4()),operation='delete'),409)
        self.assertTrue(BlockedPeriod.objects.get(pk=ident).reason.endswith(marker))

    def test_desktop_and_native_consistency(self):
        from django.contrib.auth import get_user_model
        self.client.force_login(get_user_model().objects.create_user(username='synthetic',is_staff=True,is_superuser=True))
        session=self.client.session
        session['aplus_app_admin']=True
        session.save()
        url='/verwaltung/kalender/'
        payload=dict(staff_id=self.member.pk,block_date=self.block['date'],block_start='09:30',
                     block_end='11:30',block_scope='staff',action='add_calendar_block')
        for _ in range(2):
            self.assertEqual(self.client.post(url,payload).status_code,302)
        blocks=self.day()['blocks']
        self.assertEqual(len(blocks),1)
        self.send('block',dict(operation='delete', id=blocks[0]['id'],staff_id=self.member.pk,key=str(uuid4())))
        item=self.appointment(simplybook_booking_id='998')
        self.assertIn('block-error',self.client.post(url,payload).url)
        self.assertFalse(self.day()['blocks'])
        cancel=dict(action='edit_appointment',appointment_id=item.pk,status='cancelled',appointment_revision=item.updated_at.isoformat())
        for _ in range(2):
            self.assertIn('appointment-updated',self.client.post(url,cancel).url)
        self.assertEqual(MobileStaffCancellation.objects.count(),1)
        self.assertFalse(self.day()['appointments'])




class ConcurrentWrites(TransactionTestCase):
    def test_distinct_uuids_for_same_block_and_cancellation(self):
        from concurrent.futures import ThreadPoolExecutor
        from django.db import connection, connections
        from django.test import Client
        if connection.vendor != 'postgresql':
            self.skipTest('Requires PostgreSQL row locks')
        member = StaffMember.objects.create(display_name=ARIANE)
        customer = Customer.objects.create(first_name='Synthetic', last_name='Calendar', email='p0@example.test')
        service = Service.objects.create(name='Synthetic',slug='p0',duration_minutes=30)
        member.services.add(service)
        start = timezone.now()+timedelta(days=6)
        item = Appointment.objects.create(staff=member,customer=customer,service=service,
            status='confirmed',starts_at=start,ends_at=start+timedelta(minutes=30))

        def post(_):
            try:
                reply=Client().post('/api/mobile/staff/'+path+'/',json.dumps(dict(payload,key=str(uuid4()))),
                                    content_type='application/json')
                return reply.status_code,reply.json().get('id')
            finally:
                connections.close_all()

        with (patch.dict(os.environ,BOOKING_OPERATING_MODE='standalone',SIMPLYBOOK_CALENDAR_WRITEBACK_ENABLED='1'),
              patch('booking.mobile_staff_api._verify',return_value=({'id':42,'role':'admin'},200))):
            for path,payload in [('block',dict(staff_id=member.pk,operation='create',kind='block',
                date='2027-05-16',start='09:30',end='11:30')),('appointment',dict(id=item.pk,
                operation='cancel',revision=item.updated_at.isoformat()))]:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results=list(pool.map(post,range(4)))
                self.assertEqual(len(set(results)),1)
                self.assertEqual(results[0][0],200)
        self.assertEqual(BlockedPeriod.objects.filter(staff=member).count(),1)
        self.assertEqual(MobileStaffCancellation.objects.filter(appointment=item).count(),1)
