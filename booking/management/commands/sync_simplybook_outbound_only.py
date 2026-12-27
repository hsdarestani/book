import os
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from booking.models import Appointment
from booking.emails import send_booking_emails, send_customer_booking_email
from booking.notifications import notify_admin_created, notify_admin_confirmed, notify_booking_created, notify_admin_sync_review


def _notify_linked(item):
    callbacks = (send_customer_booking_email, lambda appt: notify_admin_created(appt, include_admin=False), notify_admin_confirmed) if item.source == 'admin' else (send_booking_emails, notify_booking_created)
    for notify in callbacks:
        try:
            notify(item)
        except Exception:
            pass  # The confirmed source link is durable; never repeat a write for notifications.


class Command(BaseCommand):
    help = 'Process pending SimplyBook reservations and reconcile uncertain writes under the shared sync lock.'

    def handle(self, *args, **options):
        from booking.operating_mode import independent_mode
        if independent_mode():
            self.stdout.write('SimplyBook outbound sync disabled in standalone mode.')
            return
        if os.getenv('SIMPLYBOOK_OUTBOUND_ENABLED') != '1':
            return
        from booking.simplybook_outbound import ARIANE, RpcError, SyncConflict, session, sync_existing, reconcile_existing
        base = Appointment.objects.filter(
            staff__display_name=ARIANE, source__in=['admin', 'app', 'web'], status='new',
            starts_at__gt=timezone.now(), simplybook_booking_id__isnull=True,
            returning_customer_answered=True,
        ).exclude(referral_source='')
        call = None

        def get_call():
            nonlocal call
            if call is None:
                call = session()
            return call

        def report_review(pk):
            try:
                notify_admin_sync_review(Appointment.objects.select_related('customer','service','staff').get(pk=pk))
            except Exception:
                self.stderr.write('SimplyBook review notification failed.')

        # A terminated process may have left a send claim behind. Never
        # retry a possibly transmitted booking; recover it by readback only.
        stale = base.filter(simplybook_sync_state='sending', updated_at__lt=timezone.now()-timedelta(minutes=30))
        for pk in list(stale.values_list('pk', flat=True)[:10]):
            if stale.filter(pk=pk).update(simplybook_sync_state='review'):
                report_review(pk)

        # An uncertain write is never repeated. Only a readback proving the
        # exact remote booking can confirm and link it.
        reviews = base.filter(simplybook_sync_state='review').exclude(
            simplybook_client_id='',
        ).order_by('created_at').values_list('pk', flat=True)[:5]
        for pk in list(reviews):
            try:
                result = reconcile_existing(pk, apply=True, call=get_call())
            except (RpcError, OSError):
                raise CommandError('SimplyBook unavailable; pending reservations retained for next sync.') from None
            except SyncConflict:
                continue  # preserve review state for staff; no uncertain write replay
            if result.get('result') == 'linked':
                _notify_linked(Appointment.objects.select_related('customer','service','staff').get(pk=pk))

        queued = base.filter(simplybook_sync_state='queued').order_by('created_at').values_list('pk', flat=True)[:10]
        for pk in list(queued):
            try:
                result = sync_existing(pk, apply=True, call=get_call())
            except (RpcError, OSError):
                # Before the send claim, leave queued: retry next timer tick.
                # After the send claim, sync_existing has set review, and
                # only readback reconciliation is allowed. Stop this batch
                # instead of exhausting the API during an outage.
                if Appointment.objects.filter(pk=pk, simplybook_sync_state='review').exists():
                    report_review(pk)
                raise CommandError('SimplyBook unavailable; pending reservations retained for next sync.') from None
            except SyncConflict as error:
                if str(error) in {'missing_credentials', 'empty_token', 'source_read_deadline'}:
                    raise CommandError('SimplyBook unavailable; pending reservations retained for next sync.') from None
                if Appointment.objects.filter(pk=pk, simplybook_sync_state='queued').update(simplybook_sync_state='blocked'):
                    report_review(pk)
                elif Appointment.objects.filter(pk=pk, simplybook_sync_state='review').exists():
                    report_review(pk)
                self.stderr.write('SimplyBook reservation requires review.')
                continue
            except Exception:
                # Unexpected failure must not erase a durable pending request.
                # If an uncertain write was attempted, leave its review state.
                raise CommandError('SimplyBook processing stopped; existing reservations retained.') from None
            if result.get('result') == 'linked':
                _notify_linked(Appointment.objects.select_related('customer','service','staff').get(pk=pk))
