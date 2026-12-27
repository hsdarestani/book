"""Read-only, PII-minimizing comparison of SimplyBook and local appointments."""
import json
import os
from collections import Counter
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from booking.models import Appointment, DailyAvailabilityOverride, SimplyBookClientLink, StaffMember, Service
from booking.management.commands.simplybook_import import (ADMIN_URL, LOGIN_URL, _cancelled_without_source_clients, as_bool, parse_source_datetime, rpc)


BERLIN = ZoneInfo('Europe/Berlin')


def source_booking_status(row):
    # The actual getBookings payload supplies is_confirm, not is_cancelled.
    # Keep explicit cancellation flags authoritative when a source supplies them.
    if as_bool(row.get('is_cancelled', row.get('is_canceled', ''))):
        return 'cancelled'
    return 'confirmed' if as_bool(row.get('is_confirm')) else 'cancelled'


def proven_local_only(item, source_starts, future_source_identities):
    """Preserve native status and audit state; never clear ambiguous vendor links."""
    if item.simplybook_booking_id or (item.idempotency_key or '').startswith('simplybook-'):
        return False
    event = str(item.simplybook_event_id or '')
    client = str(item.simplybook_client_id or '')
    if item.simplybook_sync_state == 'blocked' and item.status == 'new':
        return (
            item.source in {'web', 'admin', 'app'} and not event and not client
            and item.starts_at not in source_starts
        )
    if item.simplybook_sync_state == 'review' and item.status == 'cancelled':
        return (
            item.source in {'web', 'admin', 'app'} and bool(event and client)
            and (event, client) not in future_source_identities
        )
    return False


class Command(BaseCommand):
    help = 'Read-only SimplyBook reconciliation with counts and stable booking IDs only.'

    def handle(self, *args, **options):
        company = (os.environ.get('SIMPLYBOOK_COMPANY_LOGIN') or '').strip()
        user = (os.environ.get('SIMPLYBOOK_USER_LOGIN') or '').strip()
        credential = (os.environ.get('SIMPLYBOOK_API_USER_KEY') or os.environ.get('SIMPLYBOOK_USER_PASSWORD') or '').strip()
        if not company or not user or not credential:
            raise CommandError('SimplyBook credentials are missing from environment.')

        token = rpc(LOGIN_URL, 'getUserToken', [company, user, credential])
        if not token:
            raise CommandError('SimplyBook returned an empty user token.')
        headers = {'X-Company-Login': company, 'X-User-Token': token}
        timezone_info = rpc(ADMIN_URL, 'getCompanyTimezoneOffset', [], headers=headers) or {}
        source_tz = BERLIN
        if isinstance(timezone_info, dict) and timezone_info.get('timezone'):
            try:
                source_tz = ZoneInfo(str(timezone_info['timezone']))
            except Exception:
                pass
        services = rpc(ADMIN_URL, 'getEventList', [False, True, None, ''], headers=headers) or []
        providers = rpc(ADMIN_URL, 'getUnitList', [False, True, None, ''], headers=headers) or []
        clients = rpc(ADMIN_URL, 'getClientList', ['', None], headers=headers) or []
        bookings = rpc(ADMIN_URL, 'getBookings', [{
            'date_from': '2000-01-01', 'date_to': '2035-12-31',
            'booking_type': 'all', 'order': 'date_start_asc',
        }], headers=headers) or []
        if not all(isinstance(row, dict) for row in bookings):
            raise CommandError('SimplyBook returned an invalid bookings payload.')

        source_rows = [
            (str(row.get('id') or '').strip(), row)
            for row in bookings
            if str(row.get('id') or '').strip()
        ]
        source_ids = [value for value, _row in source_rows]
        source_id_counts = Counter(source_ids)
        source_by_id = {value: row for value, row in source_rows}
        cancelled_tombstones = _cancelled_without_source_clients(clients, bookings, headers)
        cancelled_source_ids = {identity[0] for identity in cancelled_tombstones}

        local = list(Appointment.objects.select_related('service', 'staff'))
        local_by_id = {}
        for item in local:
            stable = str(item.simplybook_booking_id or '').strip()
            if not stable and (item.idempotency_key or '').startswith('simplybook-'):
                stable = item.idempotency_key.removeprefix('simplybook-')
            if stable:
                local_by_id.setdefault(stable, []).append(item)

        source_set = set(source_ids) - cancelled_source_ids
        local_set = set(local_by_id)
        missing_local = sorted(source_set - local_set)
        local_only = sorted(local_set - source_set)
        duplicate_source = sorted(key for key, count in source_id_counts.items() if count > 1)
        duplicate_local = sorted(key for key, rows in local_by_id.items() if len(rows) > 1)
        mismatches = []
        for booking_id in sorted(source_set & local_set):
            rows = local_by_id[booking_id]
            if len(rows) != 1:
                continue
            remote = source_by_id[booking_id]
            item = rows[0]
            start = parse_source_datetime(remote.get('start_date'), source_tz)
            end = parse_source_datetime(remote.get('end_date'), source_tz)
            expected_status = source_booking_status(remote)
            reasons = []
            if start and item.starts_at != start:
                reasons.append('start')
            if end and (item.simplybook_remote_ends_at or item.ends_at) != end:
                reasons.append('end')
            if str(remote.get('event_id') or '') != str(item.simplybook_event_id or ''):
                reasons.append('service')
            if str(remote.get('client_id') or '') != str(item.simplybook_client_id or ''):
                reasons.append('customer')
            if item.status != expected_status:
                reasons.append('status')
            if reasons:
                mismatches.append({'booking_id': booking_id, 'fields': reasons})

        state_counts = dict(Counter(item.simplybook_sync_state or 'local' for item in local))
        unresolved = [
            str(item.simplybook_booking_id or item.idempotency_key)
            for item in local
            if item.simplybook_sync_state in {'blocked', 'queued', 'sending', 'review'}
        ]
        now = timezone.now()
        source_starts = set()
        future_source_identities = set()
        for row in bookings:
            parsed = parse_source_datetime(row.get('start_date'), source_tz)
            if parsed is None:
                # An incomplete source must never establish vendor absence.
                raise CommandError('Source booking has no parseable start time; reconciliation refused.')
            source_starts.add(parsed)
            if parsed > now:
                future_source_identities.add((str(row.get('event_id') or ''), str(row.get('client_id') or '')))
        future_unresolved = []
        proven_native = []
        for item in local:
            if item.starts_at <= now or item.simplybook_sync_state not in {'blocked', 'queued', 'sending', 'review'}:
                continue
            identity = str(item.simplybook_booking_id or item.idempotency_key)
            if proven_local_only(item, source_starts, future_source_identities):
                proven_native.append(identity)
            else:
                future_unresolved.append(identity)

        payload = {
            'source': {
                'appointments': len(source_ids),
                'customers': len(clients) if isinstance(clients, list) else 0,
                'services': len(services) if isinstance(services, list) else 0,
                'providers': len(providers) if isinstance(providers, list) else 0,
            },
            'local': {
                'appointments': len(local),
                'customers_with_source_links': SimplyBookClientLink.objects.count(),
                'services_with_source_slugs': Service.objects.filter(slug__startswith='simplybook-event-').count(),
                'staff_count': StaffMember.objects.filter(active=True).count(),
                'ariane_overrides': DailyAvailabilityOverride.objects.filter(staff__display_name='Frau Ariane Regaei').count(),
            },
            'reconciliation': {
                'missing_local_booking_ids': missing_local,
                'cancelled_without_local_record_booking_ids': sorted(cancelled_source_ids),
                'local_only_booking_ids': local_only,
                'duplicate_source_booking_ids': duplicate_source,
                'duplicate_local_booking_ids': duplicate_local,
                'field_mismatches': mismatches,
                'sync_state_counts': state_counts,
                'unresolved_booking_ids': sorted(unresolved),
                'future_unresolved_booking_ids': sorted(future_unresolved),
                'proven_native_only_future_booking_ids': sorted(proven_native),
            },
        }
        self.stdout.write('STANDALONE_RECONCILIATION_JSON=' + json.dumps(payload, sort_keys=True, ensure_ascii=False))
