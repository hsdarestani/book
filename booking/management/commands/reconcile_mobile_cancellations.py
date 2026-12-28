from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from ...models import MobileStaffCancellation
from ...notifications import notify_admin_source_changed, _post_internal, appointment_snapshot, notify_admin_changed


class Command(BaseCommand):
    help = 'Retry package credit restoration for cancelled mobile-staff appointments.'

    def add_arguments(self, parser):
        parser.add_argument('--standalone-queue', action='store_true')

    def handle(self, **options):
        now = timezone.now()
        ready = MobileStaffCancellation.objects.filter(completed_at__isnull=True, next_attempt_at__lte=now)
        if options['standalone_queue']:
            ready = ready.filter(admin_pending__isnull=False, appointment__status='cancelled')
        due = list(ready.order_by('next_attempt_at').values_list('pk', flat=True)[:20])
        for pk in due:
            # Claim the one-off admin notification before sending it. Package
            # retries below must not repeat this push or email.
            if MobileStaffCancellation.objects.filter(
                    pk=pk, admin_pending=True, appointment__status='cancelled',
                    completed_at__isnull=True).update(admin_pending=False):
                cancelled = MobileStaffCancellation.objects.get(pk=pk).appointment
                if cancelled and cancelled.status == 'cancelled':
                    try:
                        notify_admin_source_changed(cancelled, {**appointment_snapshot(cancelled), 'status':'confirmed'})
                    except Exception:
                        self.stderr.write(f'Cancellation {pk} admin notification failed.')
            appointment = None
            with transaction.atomic():
                item = MobileStaffCancellation.objects.select_for_update().get(pk=pk)
                if item.completed_at or item.next_attempt_at > now:
                    continue
                if item.admin_pending is not None and (not item.appointment or item.appointment.status != 'cancelled'):
                    continue
                item.attempts += 1
                reply = _post_internal(
                    getattr(settings, 'MOBILE_STAFF_PACKAGE_CANCEL_URL',
                            'https://app.a-esthetic.de/api/mobile/internal/staff-cancel-package/'),
                    {'booking_public_id': str(item.booking_public_id)},
                )
                if reply.get('ok'):
                    item.completed_at = timezone.now()
                    appointment = item.appointment
                else:
                    backoff = min(3600, 60 * 2 ** min(6, item.attempts - 1))
                    item.next_attempt_at = timezone.now() + timedelta(seconds=backoff)
                    self.stderr.write(f'Cancellation {pk} pending after attempt {item.attempts}.')
                item.save(update_fields=['attempts', 'next_attempt_at', 'completed_at'])
            if appointment and appointment.status == 'cancelled':
                try:
                    notify_admin_changed(appointment, {**appointment_snapshot(appointment), 'status': 'confirmed'}, include_admin=False)
                except Exception:
                    self.stderr.write(f'Cancellation {pk} credit settled. Notification failed.')
