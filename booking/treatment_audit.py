"""One-time, standalone Book cutover. Keep detailed plans on the private host only."""
import hashlib
import json
from collections import Counter
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from booking.clinical_time import add_elapsed
from booking.models import Appointment, Service
from booking.operating_mode import independent_mode


def classify(row):
    # A remote interval may have been replaced independently of its snapshot.
    if ((row.idempotency_key or '').lower().startswith(('simplybook', 'legacy', 'import'))
            or row.simplybook_booking_id or row.simplybook_sync_state or row.simplybook_client_id
            or row.simplybook_remote_ends_at or row.simplybook_event_id
            or row.service.slug.startswith('simplybook-') or row.source not in ('web', 'admin', 'app')):
        return 'external_or_imported'
    minutes = row.treatment_minutes_at_booking
    if minutes is None:
        return 'missing_snapshot'
    seconds = row.reserved_duration.total_seconds()
    if not 0 < minutes <= 720 or seconds % 60 or seconds < minutes * 60:
        return 'inconsistent'
    if seconds == minutes * 60:
        return 'exact'
    if seconds > 720 * 60 or seconds - minutes * 60 > 60 * 60:
        return 'exceptional_span'
    return 'release'


def audit():
    changes, review = [], []
    counts, upcoming, tails = Counter(), Counter(), Counter()
    now = timezone.now()
    for row in Appointment.objects.select_related('service').order_by('pk').iterator():
        reason = classify(row)
        counts[reason] += 1
        future = row.status in ('new', 'confirmed') and row.ends_at > now
        if future:
            upcoming[reason] += 1
        if reason == 'release':
            end = add_elapsed(row.starts_at, timedelta(minutes=row.treatment_minutes_at_booking))
            changes.append([row.pk, row.starts_at.isoformat(), row.ends_at.isoformat(),
                            end.isoformat(), row.updated_at.isoformat(), row.service_id, row.staff_id])
            tails[int((row.ends_at - end).total_seconds() / 60)] += 1
        elif reason != 'exact':
            review.append([row.pk, reason, future])
    services = list(Service.objects.exclude(buffer_minutes=0).order_by('pk').values_list('pk','buffer_minutes'))
    digest = hashlib.sha256(json.dumps([changes, services]).encode()).hexdigest()
    summary = dict(counts=counts, upcoming=upcoming, minutes_removed=tails,
                   service_count=len(services), digest=digest)
    return dict(summary=summary, changes=changes, review=review, services=services)


@transaction.atomic
def apply_reviewed(digest):
    if not independent_mode():
        raise ValueError('Standalone mode required')
    # Serialize the short cutover with appointment and service writers.
    from django.db import connection
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '5s'")
            cursor.execute('LOCK TABLE booking_service, booking_appointment IN SHARE ROW EXCLUSIVE MODE')
    plan = audit()
    if plan['summary']['digest'] != digest:
        raise ValueError('Change set differs from audit')
    for pk, start, old, end, updated, service, staff in plan['changes']:
        changed = Appointment.objects.filter(pk=pk, starts_at=start, ends_at=old, updated_at=updated,
                                             staff_id=staff, service_id=service).update(
                                                 ends_at=end, updated_at=timezone.now())
        if changed != 1:
            raise ValueError('Reservation changed')
    if Service.objects.exclude(buffer_minutes=0).update(buffer_minutes=0) != len(plan['services']):
        raise ValueError('Catalog changed')
    after = audit()
    if after['changes'] or after['services'] or after['review'] != plan['review']:
        raise ValueError('Postcondition failed')
    return after['summary']
