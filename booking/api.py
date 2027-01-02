import hashlib
import json
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_GET, require_POST

from .marketing_views import attribute_booking
from .clinical_time import clinic_localdate, parse_appointment_start
from .emails import send_booking_emails
from .customer_identity import resolve_web_booking_identity
from .models import Customer, Service, StaffMember
from .notifications import notify_booking_created, notify_admin_pending_created
from .demo_booking_guard import is_blocked_demo_customer, blocked_demo_response, log_blocked_demo_booking
from .services import BOOKING_HORIZON_DAYS, available_slots, booking_source_availability, create_appointment, source_day
from .simplybook_outbound import SOURCE_AVAILABILITY_ERRORS, integrated, patient_booking_answers, public_availability_enabled
from .mobile_availability_cache import cached_source_window
from .availability_outage import synchronized_days, booking_request_availability


def _json(request):
    try:
        return json.loads(request.body.decode('utf-8')) if request.body else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _error(code, message, status=400):
    return JsonResponse({'ok': False, 'error': code, 'message': message}, status=status)


def _as_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {'1', 'true', 'yes', 'ja', 'on'}


@require_GET
def health(request):
    return JsonResponse({'ok': True, 'service': 'A+esthetic Buchung', 'time': timezone.now().isoformat()})


@require_GET
def services(request):
    items = Service.objects.filter(active=True, bookable=True).order_by('sort_order', 'name')
    return JsonResponse({'ok': True, 'services': [
        {
            'id': item.pk,
            'name': item.name,
            'slug': item.slug,
            'description': item.description,
            'duration_minutes': item.duration_minutes,
            'price_label': item.price_label,
        }
        for item in items
    ]})


@require_GET
def staff(request):
    service_id = request.GET.get('service_id')
    if not service_id:
        return _error('service_required', 'Bitte wähle zuerst eine Behandlung.')
    service = Service.objects.filter(pk=service_id, active=True, bookable=True).first()
    if not service:
        return _error('service_not_found', 'Die gewählte Behandlung ist nicht verfügbar.', 404)
    items = StaffMember.objects.filter(active=True, services=service).distinct().order_by('sort_order', 'display_name')
    return JsonResponse({'ok': True, 'staff': [
        {
            'id': item.pk,
            'name': item.display_name,
            'role': item.get_role_display(),
            'automatic_booking_answers': integrated(service, item),
            'bio': item.bio,
            'photo_url': item.photo.url if item.photo else '',
        }
        for item in items
    ]})


@require_GET
def availability(request):
    service_id = request.GET.get('service_id')
    staff_id = request.GET.get('staff_id')
    day = parse_date(request.GET.get('date', ''))
    if not service_id or not staff_id or not day:
        return _error('invalid_request', 'Behandlung, Behandler und Datum sind erforderlich.')
    if day < clinic_localdate() or day > clinic_localdate() + timedelta(days=BOOKING_HORIZON_DAYS):
        return _error('date_out_of_range', 'Dieses Datum liegt außerhalb des Buchungszeitraums.')
    service = Service.objects.filter(pk=service_id, active=True, bookable=True).first()
    member = StaffMember.objects.filter(pk=staff_id, active=True, services=service).first() if service else None
    if not service or not member:
        return _error('not_available', 'Die gewählte Kombination ist nicht verfügbar.', 404)
    pending = False
    try:
        today = clinic_localdate()
        if integrated(service, member) and public_availability_enabled():
            start = today + timedelta(days=((day - today).days // 30) * 30)
            finish = min(today + timedelta(days=BOOKING_HORIZON_DAYS), start + timedelta(days=29))
            source = cached_source_window(service, member, start, finish, fetch=booking_source_availability)
        else:
            source = booking_source_availability(service, member, day)
    except SOURCE_AVAILABILITY_ERRORS:
        try:
            if day not in synchronized_days(service, member, day, day):
                return _error('source_availability_unavailable', 'Die Terminverfügbarkeit kann gerade nicht geprüft werden.', 503)
        except SOURCE_AVAILABILITY_ERRORS:
            return _error('source_availability_unavailable', 'Die Terminverfügbarkeit kann gerade nicht geprüft werden.', 503)
        source, pending = None, True
    slots = available_slots(service, member, day, source_availability=source_day(source, day))
    return JsonResponse({'ok': True, 'source_availability_pending': pending, 'slots': [
        {'starts_at': slot.isoformat(), 'label': slot.strftime('%H:%M')}
        for slot in slots
    ]})


@require_GET
def availability_overview(request):
    service_id = request.GET.get('service_id')
    staff_id = request.GET.get('staff_id')
    try:
        days = max(7, min(int(request.GET.get('days', '30')), BOOKING_HORIZON_DAYS + 1))
    except ValueError:
        days = 30
    if not service_id or not staff_id:
        return _error('invalid_request', 'Behandlung und Behandler sind erforderlich.')
    service = Service.objects.filter(pk=service_id, active=True, bookable=True).first()
    member = StaffMember.objects.filter(pk=staff_id, active=True, services=service).first() if service else None
    if not service or not member:
        return _error('not_available', 'Die gewählte Kombination ist nicht verfügbar.', 404)

    today = clinic_localdate()
    fallback_dates = set()
    unknown_dates = set()
    try:
        if integrated(service, member) and public_availability_enabled():
            sources = {}
            for offset in range(0, days, 30):
                start = today + timedelta(days=offset)
                finish = min(today + timedelta(days=BOOKING_HORIZON_DAYS), start + timedelta(days=29))
                requested = [today + timedelta(days=index) for index in range(offset, min(offset + 30, days))]
                try:
                    window = cached_source_window(service, member, start, finish, fetch=booking_source_availability)
                    sources.update({date: window for date in requested})
                except SOURCE_AVAILABILITY_ERRORS:
                    known = synchronized_days(service, member, start, finish)
                    for date in requested:
                        if date in known:
                            sources[date] = None
                            fallback_dates.add(date)
                        else:
                            unknown_dates.add(date)
        else:
            source = booking_source_availability(service, member, today, today + timedelta(days=days - 1))
            sources = {today + timedelta(days=offset): source for offset in range(days)}
    except SOURCE_AVAILABILITY_ERRORS:
        return _error('source_availability_unavailable', 'Die Terminverfügbarkeit kann gerade nicht geprüft werden.', 503)
    if not sources:
        return _error('source_availability_unavailable', 'Die Terminverfügbarkeit kann gerade nicht geprüft werden.', 503)
    groups = []
    for offset in range(days):
        day = today + timedelta(days=offset)
        if day not in sources:
            continue
        slots = available_slots(service, member, day, source_availability=source_day(sources[day], day))
        if not slots:
            continue
        groups.append({
            'date': day.isoformat(),
            'weekday': day.strftime('%A'),
            'date_label': day.strftime('%d.%m.%Y'),
            'source_availability_pending': day in fallback_dates,
            'slots': [
                {'starts_at': slot.isoformat(), 'label': slot.strftime('%H:%M')}
                for slot in slots
            ],
        })
    return JsonResponse({'ok': True, 'days': groups, 'range_days': days,
                         'source_availability_pending': bool(fallback_dates), 'availability_partial': bool(unknown_dates)})


@require_POST
def appointments(request):
    data = _json(request)
    required = ['service_id', 'staff_id', 'starts_at', 'first_name', 'last_name', 'email', 'phone']
    if any(not str(data.get(key) or '').strip() for key in required):
        return _error('missing_fields', 'Bitte fülle alle Pflichtfelder aus.')
    if not _as_bool(data.get('cancellation_terms_accepted')):
        return _error('cancellation_terms_required', 'Bitte bestätige die Stornierungsbedingungen.')
    if not _as_bool(data.get('privacy_accepted')):
        return _error('privacy_required', 'Bitte bestätige die Datenschutzhinweise.')

    service = Service.objects.filter(pk=data.get('service_id'), active=True, bookable=True).first()
    member = StaffMember.objects.filter(pk=data.get('staff_id'), active=True).first()
    starts_at = parse_appointment_start(data.get('starts_at'))
    if not service or not member or not member.services.filter(pk=service.pk).exists():
        return _error('not_available', 'Die gewählte Behandlung ist nicht verfügbar.', 404)
    if not integrated(service, member) and not str(data.get('referral_source') or '').strip():
        return _error('missing_fields', 'Bitte fülle alle Pflichtfelder aus.')
    if not starts_at:
        return _error('invalid_start', 'Die gewählte Uhrzeit ist ungültig.')

    email = str(data.get('email') or '').strip().lower()
    if '@' not in email:
        return _error('invalid_email', 'Bitte gib eine gültige E-Mail-Adresse ein.')
    if is_blocked_demo_customer(email):
        log_blocked_demo_booking("web_booking")
        return blocked_demo_response()

    idempotency_key = (request.headers.get('Idempotency-Key') or str(data.get('idempotency_key') or '')).strip()[:80] or None
    if not idempotency_key:
        digest = hashlib.sha256(f'web|{email}|{service.pk}|{member.pk}|{starts_at.isoformat()}'.encode()).hexdigest()[:60]
        idempotency_key = f'web-{digest}'
    if idempotency_key:
        from .models import Appointment
        existing = Appointment.objects.select_related('customer', 'service', 'staff').filter(idempotency_key=idempotency_key).first()
        if existing:
            if (existing.customer.email.casefold() != email.casefold() or existing.service_id != service.pk or
                    existing.staff_id != member.pk or existing.starts_at != starts_at or existing.status not in ('new', 'confirmed')):
                return _error('time_not_available', 'Dieser Termin ist inzwischen nicht mehr verfügbar.', 409)
            return JsonResponse({
                'ok': True,
                'created': False,
                'appointment': {
                    'id': str(existing.public_id),
                    'status': existing.status,
                    'status_label': existing.get_status_display(),
                    'external_confirmation_pending': bool(existing.simplybook_sync_state and not existing.simplybook_booking_id),
                },
            })

    day = clinic_localdate(starts_at)
    try:
        availability, pending = booking_request_availability(service, member, day, fetch=booking_source_availability)
    except SOURCE_AVAILABILITY_ERRORS:
        return _error('source_availability_unavailable', 'Die Terminverfügbarkeit kann gerade nicht geprüft werden.', 503)
    returning = data.get('returning_customer')
    referral = str(data.get('referral_source') or '').strip()
    with transaction.atomic():
        first = str(data.get('first_name') or '').strip()[:80]
        last = str(data.get('last_name') or '').strip()[:80]
        phone = str(data.get('phone') or '').strip()[:40]
        customer, conflict, preserve_identity = resolve_web_booking_identity(
            email=email, phone=phone, first_name=first, last_name=last)
        if conflict:
            return _error('identity_conflict', 'Patientendaten bitte mit der Praxis klären.', 409)
        if customer:
            if not preserve_identity:
                customer.first_name, customer.last_name = first, last
                customer.phone, customer.email = phone, email
                customer.save(update_fields=['first_name', 'last_name', 'phone', 'email', 'updated_at'])
        else:
            customer = Customer.objects.create(
                first_name=first, last_name=last, phone=phone, email=email)
        answered = isinstance(returning, bool)
        if integrated(service, member):
            returning, referral = patient_booking_answers(customer)
            answered = True
        try:
            appointment, created = create_appointment(
                customer=customer,
                service=service,
                staff=member,
                starts_at=starts_at,
                idempotency_key=idempotency_key,
                source='web',
                returning_customer=_as_bool(returning),
                returning_customer_answered=answered,
                referral_source=referral,
                simplybook_sync_state='queued' if (availability is not None or pending) else '',
                source_availability=availability,
                require_synchronized_day=pending,
                marketing_opt_in=_as_bool(data.get('marketing_opt_in'), default=True),
                cancellation_terms_accepted=True,
                privacy_accepted=True,
            )
        except (ValueError, ValidationError, IntegrityError):
            return _error('time_not_available', 'Dieser Termin ist inzwischen nicht mehr verfügbar.', 409)
        if created and data.get('analytics_token'):
            transaction.on_commit(lambda token=data.get('analytics_token'), pk=appointment.pk: attribute_booking(token, pk))
        if created and pending:
            transaction.on_commit(lambda appointment=appointment: notify_admin_pending_created(appointment), robust=True)
        if created and not appointment.simplybook_sync_state:
            transaction.on_commit(lambda appointment=appointment: send_booking_emails(appointment))
            transaction.on_commit(lambda appointment=appointment: notify_booking_created(appointment))

    return JsonResponse({
        'ok': True,
        'created': created,
        'message': 'Bestätigung ausstehend.' if appointment.simplybook_sync_state == 'queued' else 'Dein Termin wurde erfolgreich gespeichert.',
        'appointment': {
            'id': str(appointment.public_id),
            'status': appointment.status,
            'status_label': appointment.get_status_display(),
            'external_confirmation_pending': bool(appointment.simplybook_sync_state and not appointment.simplybook_booking_id),
            'service': appointment.service.name,
            'staff': appointment.staff.display_name,
            'starts_at': appointment.starts_at.isoformat(),
        },
    }, status=201 if created else 200)
