"""Fail-open for *requests*, never for confirmed appointments.

Only last-successful locally mirrored daily schedules are eligible. Missing
dates are unknown, not free. Both local blocks and appointments are applied by
available_slots and the existing transactional create_appointment path.
"""
from .models import DailyAvailabilityOverride, ExternalSyncState
from .mobile_availability_cache import AvailabilityReadBusy, source_read_cooling_down, note_source_read_failure
from .simplybook_outbound import SOURCE_AVAILABILITY_ERRORS, independent_mode, integrated, public_sync_enabled
from .services import source_day


def synchronized_days(service, staff, start, finish):
    if independent_mode():
        return set()
    if not (integrated(service, staff) and public_sync_enabled()):
        raise AvailabilityReadBusy('source_fallback_not_enabled')
    if not ExternalSyncState.objects.filter(source='simplybook', last_success_at__isnull=False).exists():
        raise AvailabilityReadBusy('source_snapshot_unavailable')
    return set(DailyAvailabilityOverride.objects.filter(
        staff=staff, date__gte=start, date__lte=finish,
    ).values_list('date', flat=True))


def booking_request_availability(service, staff, day, *, fetch):
    """Fresh source read unless already in cooldown; then known local day only."""
    if independent_mode() or not integrated(service, staff):
        return source_day(fetch(service, staff, day), day), False
    if not public_sync_enabled():
        raise AvailabilityReadBusy('source_sync_not_enabled')
    try:
        if source_read_cooling_down():
            raise AvailabilityReadBusy('source_availability_cooldown')
        source = source_day(fetch(service, staff, day), day)
        if source is None:
            raise AvailabilityReadBusy('source_availability_missing')
        return source, False
    except SOURCE_AVAILABILITY_ERRORS as error:
        # Never prolong a cooldown merely because another request observed it.
        if not isinstance(error, AvailabilityReadBusy):
            note_source_read_failure(error)
        if day not in synchronized_days(service, staff, day, day):
            raise AvailabilityReadBusy('source_snapshot_day_unknown') from None
        return None, True
