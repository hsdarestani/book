import hashlib
import json
import logging
from datetime import timedelta
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .clinical_time import add_elapsed, clinic_localdate, parse_appointment_start
from .emails import send_booking_emails
from .customer_identity import normalize_name, normalize_phone, resolve_app_booking_identity
from .models import Appointment, Customer, Service, StaffMember
from .notifications import notify_booking_created, notify_customer_cancelled, notify_customer_rescheduled, notify_admin_pending_created
from .demo_booking_guard import is_blocked_demo_customer, blocked_demo_response, log_blocked_demo_booking
from .package_bridge import sync_package
from .services import BOOKING_HORIZON_DAYS, LEAD_TIME, available_slots, booking_source_availability, create_appointment, source_day
from .simplybook_outbound import SOURCE_AVAILABILITY_ERRORS, integrated, patient_booking_answers, public_availability_enabled
from .mobile_availability_cache import cached_source_window
from .availability_outage import synchronized_days, booking_request_availability
from .operating_mode import independent_mode
from .simplybook_writeback import change_locked, source_editable, source_id

CHANGE_DEADLINE_HOURS = max(1, int(getattr(settings, 'BOOKING_CHANGE_DEADLINE_HOURS', 24)))
logger = logging.getLogger(__name__)


def _json(request):
    if not request.body:
        return {}
    try:
        return json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _error(code, message, status=400):
    return JsonResponse({'ok': False, 'error': code, 'message': message}, status=status)


def _member(request):
    authorization = request.headers.get('Authorization', '').strip()
    if not authorization.startswith('Bearer '):
        return None, _error('authentication_required', 'Bitte melden Sie sich erneut an.', 401)

    upstream = Request(
        settings.AESTHETIC_MEMBER_API_URL,
        method='GET',
        headers={
            'Authorization': authorization,
            'Accept': 'application/json',
            'User-Agent': 'Aesthetic-Booking/1.0',
        },
    )
    try:
        with urlopen(upstream, timeout=8) as response:
            payload = json.loads(response.read().decode('utf-8'))
    except HTTPError as exc:
        if exc.code == 401:
            return None, _error('authentication_required', 'Bitte melden Sie sich erneut an.', 401)
        return None, _error('identity_service_unavailable', 'Die Anmeldung konnte gerade nicht geprüft werden.', 503)
    except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
        return None, _error('identity_service_unavailable', 'Die Anmeldung konnte gerade nicht geprüft werden.', 503)

    if not payload.get('ok'):
        return None, _error('authentication_required', 'Bitte melden Sie sich erneut an.', 401)

    profile = payload.get('profile') or {}
    member = payload.get('member') or {}
    email = str(profile.get('email') or '').strip().lower()
    if not email or '@' not in email:
        return None, _error('valid_email_required', 'Für die Terminbuchung ist eine gültige E-Mail-Adresse erforderlich.', 400)

    # The profile has verified first/last fields. Never synthesize a patient
    # name from the username or email local-part: that causes false conflicts
    # against legacy SimplyBook patient records.
    first_name = str(profile.get('first_name') or '').strip()[:80]
    last_name = str(profile.get('last_name') or '').strip()[:80]
    if not first_name or not last_name:
        display_name = str(member.get('name') or '').strip()
        if display_name.casefold() not in (email.casefold(), email.split('@', 1)[0].casefold()):
            parts = display_name.split()
            if len(parts) >= 2:
                first_name = first_name or ' '.join(parts[:-1])[:80]
                last_name = last_name or parts[-1][:80]

    return {
        'email': email,
        'phone': str(profile.get('phone') or '').strip()[:40],
        'first_name': first_name,
        'last_name': last_name,
    }, None


def _customer(member):
    item, conflict = resolve_app_booking_identity(
        email=member['email'], phone=member['phone'],
        first_name=member['first_name'], last_name=member['last_name'])
    if conflict:
        raise ValueError(conflict)
    if item:
        # Booking is not a medical identity-change operation. Never overwrite
        # existing patient name/phone on a booking submission.
        return item
    return Customer.objects.create(
        first_name=member['first_name'], last_name=member['last_name'],
        phone=member['phone'], email=member['email'],
    )


def _app_booking_customer(member):
    """Read the same scoped patient without modifying records."""
    customer, conflict = resolve_app_booking_identity(
        email=member['email'], phone=member['phone'],
        first_name=member['first_name'], last_name=member['last_name'],
    )
    return customer if not conflict else None


def _eligible_staff(service, staff_id=None):
    items = StaffMember.objects.filter(active=True, services=service).distinct().order_by('sort_order', 'display_name')
    if staff_id:
        items = items.filter(pk=staff_id)
    return items


def _pick_staff(service, starts_at, staff_id=None, *, appointment=None):
    local_day = clinic_localdate(starts_at)
    for candidate in _eligible_staff(service, staff_id):
        if starts_at in available_slots(
            service,
            candidate,
            local_day,
            exclude_appointment_id=appointment.public_id if appointment else None,
            reserved_duration=appointment.reserved_duration if appointment else None,
        ):
            return candidate
    return None


def _appointment_payload(item):
    pending = _external_pending(item)
    return {
        'id': str(item.public_id),
        'service_id': item.service_id,
        'service_slug': item.service.slug,
        'service': item.service.name,
        'staff_id': item.staff_id,
        'staff': item.staff.display_name,
        'starts_at': item.starts_at.isoformat(),
        'status': 'Bestätigung ausstehend' if pending else item.get_status_display(),
        'status_code': 'new' if pending else item.status,
        'external_confirmation_pending': pending,
    }


def _external_pending(item):
    return (not independent_mode() and integrated(item.service, item.staff) and item.status in ('new', 'confirmed')
            and not item.simplybook_booking_id and not (item.idempotency_key or '').startswith('simplybook-'))


@csrf_exempt
@require_http_methods(['GET'])
def mobile_slots(request):
    service = Service.objects.filter(
        pk=request.GET.get('service_id'), active=True, bookable=True,
    ).first()
    if not service:
        return _error('service_not_found', 'Diese Terminart ist aktuell nicht verfügbar.', 400)

    try:
        day = parse_date(str(request.GET.get('day') or ''))
        range_requested = 'days' in request.GET
        days = int(request.GET.get('days', '1'))
    except (ValueError, TypeError):
        return _error('invalid_day', 'Bitte wählen Sie ein gültiges Datum.', 400)
    today = clinic_localdate()
    horizon = today + timedelta(days=BOOKING_HORIZON_DAYS)
    if not day or day < today or day > horizon:
        return _error('invalid_day', 'Dieses Datum liegt außerhalb des Buchungszeitraums.', 400)
    if not 1 <= days <= BOOKING_HORIZON_DAYS + 1 or days > (horizon - day).days + 1:
        return _error('invalid_day_range', 'Der Zeitraum liegt außerhalb des Buchungszeitraums.', 400)
    end_day = day + timedelta(days=days - 1)

    staff_id = request.GET.get('staff_id') or None
    exclude_id = request.GET.get('exclude_appointment_id')
    reserved_duration = None
    if exclude_id:
        try:
            exclude_id = UUID(exclude_id)
        except ValueError:
            return _error('invalid_appointment', 'Ungültiger Termin.', 400)
        identity, error = _member(request)
        if error:
            return error
        customer = _app_booking_customer(identity)
        appointment = Appointment.objects.filter(
            public_id=exclude_id, customer=customer, service=service,
            status__in=['new', 'confirmed'],
        ).first()
        if appointment is None:
            return _error('appointment_not_found', 'Termin nicht gefunden.', 404)
        reserved_duration = appointment.reserved_duration
    staff = _eligible_staff(service, staff_id)
    if not staff.exists():
        return _error('staff_not_found', 'Für diese Terminart ist aktuell kein passender Termin verfügbar.', 400)

    dates = [day + timedelta(days=offset) for offset in range(days)]
    slots_by_day = {date: set() for date in dates}
    provider_available = False
    fallback_dates = set()
    unknown_dates = set()
    for member in staff:
        try:
            # SimplyBook rejects oversized windows. Match the proven public
            # booking overview's 30-day windows while retaining the mobile
            # range contract and the legacy single-day response.
            sources = []
            if integrated(service, member) and public_availability_enabled():
                # Align windows to the clinic's current horizon, not to the
                # requesting device. Legacy single-day requests coalesce into
                # exactly the same windows as the new batched client.
                first_offset = ((day - today).days // 30) * 30
                last_offset = ((end_day - today).days // 30) * 30
                for offset in range(first_offset, last_offset + 1, 30):
                    start = today + timedelta(days=offset)
                    finish = min(horizon, start + timedelta(days=29))
                    window = [date for date in dates if start <= date <= finish]
                    try:
                        source = cached_source_window(service, member, start, finish, fetch=booking_source_availability)
                        sources.append((window, source))
                    except SOURCE_AVAILABILITY_ERRORS:
                        if exclude_id:
                            raise  # rescheduling still requires live remote availability
                        known = synchronized_days(service, member, start, finish)
                        known_window = [date for date in window if date in known]
                        fallback_dates.update(known_window)
                        unknown_dates.update(date for date in window if date not in known)
                        if known_window:
                            sources.append((known_window, None))
            elif range_requested:
                for offset in range(0, days, 30):
                    start = dates[offset]
                    finish = min(end_day, start + timedelta(days=29))
                    source = booking_source_availability(service, member, start, finish)
                    sources.append((dates[offset:offset + 30], source))
            else:
                sources.append((dates, booking_source_availability(service, member, day)))
        except SOURCE_AVAILABILITY_ERRORS:
            continue
        provider_available = provider_available or bool(sources)
        for window, source in sources:
            for date in window:
                slots_by_day[date].update(available_slots(
                    service, member, date, exclude_appointment_id=exclude_id,
                    reserved_duration=reserved_duration, source_availability=source_day(source, date),
                ))
    if not provider_available:
        return _error('source_availability_unavailable', 'Die Terminverfügbarkeit kann gerade nicht geprüft werden.', 503)
    if range_requested:
        return JsonResponse({
            'ok': True,
            'service_id': service.pk,
            'range_days': days,
            'days': [{'date': date.isoformat(), 'slots': [slot.isoformat() for slot in sorted(slots_by_day[date])],
                      'source_availability_pending': date in fallback_dates} for date in dates],
            'source_availability_pending': bool(fallback_dates),
            'availability_partial': bool(unknown_dates),
            'source_answers_required': False,
        })
    return JsonResponse({
        'ok': True,
        'service_id': service.pk,
        'day': day.isoformat(),
        'source_availability_pending': day in fallback_dates,
        'availability_partial': day in unknown_dates,
        'slots': [item.isoformat() for item in sorted(slots_by_day[day])],
        'source_answers_required': False,
    })



def _same_booking_for_member(item, member, service, starts_at, requested_staff_id):
    """Replay only this member's exact appointment; an idempotency key is not proof of ownership."""
    return (
        item.customer.email.casefold() == member['email'].casefold()
        and item.service_id == service.pk
        and item.starts_at == starts_at
        and (not requested_staff_id or str(item.staff_id) == str(requested_staff_id))
    )


def _booking_result(item, *, created, authorization):
    """The canonical record is saved even if a secondary package bridge is unavailable."""
    try:
        package = sync_package(authorization, 'reserve', item)
    except Exception:
        logger.exception('Package bridge failed after appointment persistence')
        package = {'ok': False, 'package_used': False, 'error': 'package_service_unavailable'}
    return JsonResponse({
        'ok': True,
        'appointment_id': str(item.public_id),
        'status': 'Bestätigung ausstehend' if _external_pending(item) else item.get_status_display(),
        'status_code': 'new' if _external_pending(item) else item.status,
        'external_confirmation_pending': _external_pending(item),
        'staff': item.staff.display_name,
        'starts_at': item.starts_at.isoformat(),
        'package': package,
    }, status=201 if created else 200)


def _safe_new_booking_notifications(item):
    """Never turn a saved appointment into HTTP 500 because a notification fails."""
    # Do not send a confirmation for an unverified source reservation.
    if _external_pending(item):
        return
    for sender in (send_booking_emails, notify_booking_created):
        try:
            sender(item)
        except Exception:
            logger.exception('Post-booking notification failed for appointment id=%s', item.pk)


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def mobile_booking(request):
    member, error = _member(request)
    if error:
        return error
    authorization = request.headers.get('Authorization', '').strip()

    if request.method == 'POST':
        if is_blocked_demo_customer(member['email']):
            log_blocked_demo_booking("mobile_app")
            return blocked_demo_response()
        data = _json(request)
        service = Service.objects.filter(pk=data.get('service_id'), active=True, bookable=True).first()
        if not service:
            return _error('service_not_found', 'Diese Terminart ist aktuell nicht verfügbar.', 400)

        starts_at = parse_appointment_start(data.get('starts_at'))
        if not starts_at:
            return _error('invalid_start_time', 'Bitte wählen Sie Datum und Uhrzeit.', 400)
        supplied_key = (request.headers.get('Idempotency-Key') or '').strip()[:80]
        if supplied_key:
            idem_key = supplied_key
        else:
            digest = hashlib.sha256(
                f"app|{member['email']}|{service.pk}|{starts_at.isoformat()}".encode('utf-8')
            ).hexdigest()[:60]
            idem_key = f'app-{digest}'

        # Check idempotency BEFORE rechecking the occupied slot. Otherwise a
        # successful booking whose HTTP response was lost becomes a false 409
        # on every retry, even though the patient's appointment already exists.
        previous = Appointment.objects.select_related('customer', 'service', 'staff').filter(
            idempotency_key=idem_key,
        ).first()
        if previous:
            if not _same_booking_for_member(previous, member, service, starts_at, data.get('staff_id')):
                return _error('time_not_available', 'Diese Zeit ist inzwischen nicht mehr verfügbar.', 409)
            if previous.status in ('new', 'confirmed'):
                return _booking_result(previous, created=False, authorization=authorization)
            if supplied_key:
                return _error('booking_attempt_closed',
                              'Dieser Buchungsversuch wurde bereits abgeschlossen. Bitte wählen Sie den Termin erneut.', 409)
            # Legacy callers without a key can rebook a previously cancelled
            # appointment; their replacement receives a distinct key.
            idem_key = f'{idem_key[:62]}-{int(timezone.now().timestamp())}'[:80]

        if starts_at < timezone.now() + LEAD_TIME:
            return _error('start_time_too_soon', 'Bitte wählen Sie einen späteren Termin.', 400)

        day = clinic_localdate(starts_at)
        staff = None
        availability = None
        pending = False
        source_unavailable = False
        for candidate in _eligible_staff(service, data.get('staff_id')):
            try:
                candidate_slots, candidate_pending = booking_request_availability(service, candidate, day, fetch=booking_source_availability)
            except SOURCE_AVAILABILITY_ERRORS:
                source_unavailable = True
                continue
            if starts_at in available_slots(service, candidate, day, source_availability=candidate_slots):
                staff, availability, pending = candidate, candidate_slots, candidate_pending
                break
        if not staff and source_unavailable:
            return _error('source_availability_unavailable', 'Die Terminverfügbarkeit kann gerade nicht geprüft werden.', 503)
        if not staff:
            return _error('time_not_available', 'Diese Zeit ist inzwischen nicht mehr verfügbar.', 409)

        try:
            customer = _customer(member)
        except ValueError as exc:
            if str(exc) == 'missing_name':
                return _error('profile_completion_required',
                              'Bitte ergänze deinen Vor- und Nachnamen in deinem Profil.', 422)
            return _error('identity_conflict',
                          'Die Patientendaten können nicht eindeutig zugeordnet werden. Bitte kontaktiere die Praxis.', 409)
        legacy_consent = bool(data.get('consent_acknowledged'))
        marketing_opt_in = bool(data.get('marketing_opt_in', True))
        cancellation_terms_accepted = bool(data.get('cancellation_terms_accepted', legacy_consent))
        privacy_accepted = bool(data.get('privacy_accepted', legacy_consent))
        returning = data.get('returning_customer')
        referral = str(data.get('referral_source') or '')
        answered = isinstance(returning, bool)
        sync_state = ''
        if not independent_mode() and integrated(service, staff):
            returning, referral = patient_booking_answers(customer)
            answered = True
            sync_state = 'queued'

        try:
            appointment, created = create_appointment(
                customer=customer,
                service=service,
                staff=staff,
                starts_at=starts_at,
                message=str(data.get('notes') or ''),
                idempotency_key=idem_key,
                source='app',
                marketing_opt_in=marketing_opt_in,
                cancellation_terms_accepted=cancellation_terms_accepted,
                privacy_accepted=privacy_accepted,
                returning_customer=returning is True,
                returning_customer_answered=answered,
                referral_source=referral,
                simplybook_sync_state=sync_state,
                source_availability=availability,
                require_synchronized_day=pending,
            )
        except (ValueError, ValidationError, IntegrityError):
            # Includes model overlap validation and concurrent unique-key races.
            existing = Appointment.objects.select_related('customer', 'service', 'staff').filter(
                idempotency_key=idem_key,
            ).first()
            if existing and existing.status in ('new', 'confirmed') and _same_booking_for_member(
                existing, member, service, starts_at, data.get('staff_id')
            ):
                return _booking_result(existing, created=False, authorization=authorization)
            return _error('time_not_available', 'Diese Zeit ist inzwischen nicht mehr verfügbar.', 409)

        if created:
            if pending:
                transaction.on_commit(lambda appointment=appointment: notify_admin_pending_created(appointment), robust=True)
            transaction.on_commit(lambda appointment=appointment: _safe_new_booking_notifications(appointment))
        return _booking_result(appointment, created=created, authorization=authorization)

    services = Service.objects.filter(active=True, bookable=True).order_by('sort_order', 'name')
    staff = StaffMember.objects.filter(active=True).prefetch_related('services').order_by('sort_order', 'display_name')
    customer = _app_booking_customer(member)
    appointments = Appointment.objects.none()
    if customer:
        appointments = Appointment.objects.filter(customer=customer).select_related('service', 'staff').order_by('-starts_at')[:20]
    next_appointment = None
    if customer:
        next_appointment = Appointment.objects.filter(
            customer=customer,
            status__in=['new', 'confirmed'],
            starts_at__gte=timezone.now(),
        ).select_related('service', 'staff').order_by('starts_at').first()

    return JsonResponse({
        'ok': True,
        'slot_mode': True,
        'services': [
            {
                'id': item.pk,
                'slug': item.slug,
                'name': item.name,
                'duration_minutes': item.duration_minutes,
                'price_label': item.price_label,
            }
            for item in services
        ],
        'staff': [
            {
                'id': item.pk,
                'name': item.display_name,
                'service_ids': list(item.services.filter(active=True, bookable=True).values_list('id', flat=True)),
            }
            for item in staff
        ],
        'appointments': [_appointment_payload(item) for item in appointments],
        'next_appointment': _appointment_payload(next_appointment) if next_appointment else None,
    })


@csrf_exempt
@require_http_methods(['GET'])
def mobile_manageable_appointments(request):
    member, error = _member(request)
    if error:
        return error
    customer = _app_booking_customer(member)
    items = Appointment.objects.none()
    if customer:
        items = Appointment.objects.filter(
            customer=customer,
            status__in=['new', 'confirmed'],
            starts_at__gt=timezone.now(),
        ).select_related('service', 'staff').order_by('starts_at')[:20]
    staff = StaffMember.objects.filter(active=True).prefetch_related('services').order_by('sort_order', 'display_name')
    now = timezone.now()
    return JsonResponse({
        'ok': True,
        'change_deadline_hours': CHANGE_DEADLINE_HOURS,
        'appointments': [
            {
                **_appointment_payload(item),
                'change_allowed': now <= item.starts_at - timedelta(hours=CHANGE_DEADLINE_HOURS) and (
                    source_editable(item) if source_id(item)
                    else independent_mode() or item.simplybook_sync_state not in {'sending', 'review'}
                ),
            }
            for item in items
        ],
        'staff': [
            {
                'id': item.pk,
                'name': item.display_name,
                'service_ids': list(item.services.filter(active=True, bookable=True).values_list('id', flat=True)),
            }
            for item in staff
        ],
    })


@csrf_exempt
@require_http_methods(['POST'])
def mobile_appointment_change(request, appointment_id):
    member, error = _member(request)
    if error:
        return error
    authorization = request.headers.get('Authorization', '').strip()
    data = _json(request)
    action = str(data.get('action') or '').strip().lower()
    if action not in {'cancel', 'reschedule'}:
        return _error('invalid_change_action', 'Diese Änderung ist nicht möglich.', 400)

    customer = _app_booking_customer(member)
    if not customer:
        return _error('appointment_not_found', 'Termin nicht gefunden.', 404)

    owned = Appointment.objects.filter(public_id=appointment_id, customer=customer)
    initial = owned.values('staff_id').first()
    if not initial:
        return _error('appointment_not_found', 'Termin nicht gefunden.', 404)

    with transaction.atomic():
        StaffMember.objects.select_for_update().get(pk=initial['staff_id'])
        item = owned.select_for_update().select_related('service', 'staff').first()
        if not item or item.staff_id != initial['staff_id']:
            return _error('appointment_not_found', 'Termin nicht gefunden.', 404)
        if item.status == 'cancelled' and action == 'cancel':
            return JsonResponse({'ok': True, 'action': 'cancel', 'status': item.get_status_display(), 'replayed': True})
        if item.status not in {'new', 'confirmed'}:
            return _error('appointment_not_changeable', 'Dieser Termin kann nicht mehr geändert werden.', 409)
        if not independent_mode() and item.simplybook_sync_state in {'sending', 'review'}:
            return _error('source_change_requires_review', 'Bitte kontaktiere die Praxis für diese Terminänderung.', 409)
        if timezone.now() > item.starts_at - timedelta(hours=CHANGE_DEADLINE_HOURS):
            return JsonResponse({
                'ok': False,
                'error': 'change_deadline_passed',
                'message': 'Die Änderungsfrist für diesen Termin ist abgelaufen.',
                'deadline_hours': CHANGE_DEADLINE_HOURS,
            }, status=409)

        if not independent_mode() and source_id(item):
            if not source_editable(item):
                return _error('source_change_requires_review', 'Bitte kontaktiere die Praxis für diese Terminänderung.', 409)
            starts_at = None
            if action == 'reschedule':
                starts_at = parse_appointment_start(data.get('starts_at'))
                if not starts_at or starts_at < timezone.now() + LEAD_TIME:
                    return _error('invalid_start_time', 'Bitte wähle einen späteren Termin.', 400)
                if data.get('staff_id') and str(data['staff_id']) != str(item.staff_id):
                    return _error('source_provider_change', 'Bitte kontaktiere die Praxis für einen Behandlerwechsel.', 409)
            try:
                changed = change_locked(item, starts_at=starts_at, cancel=action == 'cancel')
            except SOURCE_AVAILABILITY_ERRORS:
                changed = False
            if not changed:
                return _error('source_change_requires_review', 'Die Änderung wurde von SimplyBook noch nicht bestätigt.', 409)
        elif action == 'cancel':
            item.status = 'cancelled'
            item.save(update_fields=['status', 'updated_at'])
        else:
            if _external_pending(item):
                return _error('source_change_requires_review', 'Bitte kontaktiere die Praxis für diese Terminänderung.', 409)
            starts_at = parse_appointment_start(data.get('starts_at'))
            if not starts_at:
                return _error('invalid_start_time', 'Bitte wählen Sie Datum und Uhrzeit.', 400)
            if starts_at < timezone.now() + LEAD_TIME:
                return _error('start_time_too_soon', 'Bitte wählen Sie einen späteren Termin.', 400)

            staff = _pick_staff(
                item.service,
                starts_at,
                data.get('staff_id'),
                appointment=item,
            )
            if not staff:
                return _error('time_not_available', 'Diese Zeit ist inzwischen nicht mehr verfügbar.', 409)

            duration = item.reserved_duration
            item.staff = staff
            item.starts_at = starts_at
            item.ends_at = add_elapsed(starts_at, duration)
            item.status = 'new' if item.service.requires_confirmation else 'confirmed'
            item.reminder_1h_sent_at = None
            item.reminder_1h_admin_email_sent_at = None
            item.reminder_1h_admin_push_sent_at = None
            item.full_clean()
            item.save(update_fields=[
                'staff', 'starts_at', 'ends_at', 'status', 'reminder_1h_sent_at',
                'reminder_1h_admin_email_sent_at', 'reminder_1h_admin_push_sent_at',
                'updated_at',
            ])

    if action == 'cancel':
        notify_customer_cancelled(item)
        package = sync_package(authorization, 'release', item)
        return JsonResponse({
            'ok': True,
            'action': 'cancel',
            'status': item.get_status_display(),
            'package': package,
        })

    notify_customer_rescheduled(item)
    return JsonResponse({
        'ok': True,
        'action': 'reschedule',
        'appointment': _appointment_payload(item),
    })
