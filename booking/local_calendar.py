"""Shared staff writes. Lock staff first, then the appointment or period."""
import hashlib

from django.db import transaction

from .operating_mode import independent_mode
from .models import Appointment, BlockedPeriod, MobileStaffCancellation, StaffMember


def block_revision(item):
    value = (item.pk, item.staff_id, item.starts_at.timestamp(), item.ends_at.timestamp(), item.reason)
    return hashlib.sha256(repr(value).encode()).hexdigest()


def valid_appointment_start(staff, value, current=None):
    if not value or value.second or value.microsecond:
        return False
    if value.minute % 15 == 0:
        return True
    if not independent_mode():
        return False
    if current and current.staff_id == staff.pk and current.starts_at == value:
        return True
    return Appointment.objects.filter(staff=staff, status__in=('new', 'confirmed'),
                                      ends_at=value).exclude(pk=getattr(current, 'pk', None)).exists()


def valid_period_time(value):
    # Local administrative periods can fill a short post-treatment gap.
    return bool(value and not value.second and not value.microsecond
                and value.minute % (5 if independent_mode() else 15) == 0)


def period_conflict(staff_ids, start, end):
    return 'In diesem Zeitraum gibt es bereits einen Termin.' if occupied(staff_ids, start, end) else ''


def occupied(staff_ids, start, end):
    return Appointment.objects.filter(staff_id__in=staff_ids, status__in=('new','confirmed'),
                                      starts_at__lt=end, ends_at__gt=start).exists()


@transaction.atomic
def create_periods(members, selected, start, end, reason, *, replace=None, expected=None):
    ids = list(members.values_list('pk', flat=True))
    if not ids:
        return None
    locked = set(ids)
    if replace is not None:
        locked.update(replace.values_list('staff_id', flat=True))
    list(StaffMember.objects.filter(pk__in=locked).order_by('pk').select_for_update())
    if not reason.startswith('[NOTE]') and occupied(ids, start, end):
        return None
    if replace is not None:
        rows = list(replace.select_for_update())
        if not rows or (expected and not any(block_revision(row) == expected for row in rows)):
            return None
        replace.delete()
    result = None
    for ident in ids:
        row, _ = BlockedPeriod.objects.get_or_create(
            staff_id=ident, starts_at=start, ends_at=end, reason=reason)
        if result is None or ident == selected.pk:
            result = row
    return result


def cancel_locked(item):
    """Call under a row lock. Only new standalone cancellations opt into delivery."""
    if item.status == 'cancelled':
        return True
    if item.status not in ('new','confirmed'):
        return False
    item.status = 'cancelled'
    item.save(update_fields=['status', 'updated_at'])
    MobileStaffCancellation.objects.get_or_create(
        booking_public_id=item.public_id, defaults={'appointment': item, 'admin_pending': True})
    return True


@transaction.atomic
def cancel_staff(item, revision=None):
    StaffMember.objects.select_for_update().get(pk=item.staff_id)
    current = Appointment.objects.select_for_update().filter(pk=item.pk,staff_id=item.staff_id).first()
    if not current:
        return False
    if current.status != 'cancelled' and revision and current.updated_at.isoformat() != revision:
        return False
    return cancel_locked(current)
