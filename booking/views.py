import logging
import mimetypes
import uuid
from datetime import datetime, time, timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import authenticate, login, logout
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.http import FileResponse, Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_time
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods

from .operating_mode import independent_mode
from .local_calendar import cancel_staff, create_periods, visible_buffer_percent
from .simplybook_writeback import source_managed
from .simplybook_calendar import source_staff
from .emails import send_customer_booking_email
from .clinical_time import CLINIC_TZ, add_elapsed, clinic_localdate, clinic_localtime, parse_clinic_wall_time
from .models import Appointment, BlockedPeriod, Customer, PatientRecord, Service, StaffMember, WorkingHour
from .notifications import appointment_snapshot, notify_admin_changed, notify_admin_created, notify_admin_pending_created
from .services import prepare_staff_booking

logger = logging.getLogger(__name__)

CALENDAR_START_HOUR = 10
CALENDAR_END_HOUR = 20


def booking_page(request):
    meta_pageview_enabled = (
        settings.BOOKING_META_PAGEVIEW_ENABLED
        and request.is_secure()
        and request.get_host() == 'book.a-esthetic.de'
    )
    return render(request, 'booking/index.html', {'meta_pageview_enabled': meta_pageview_enabled})


@require_http_methods(['GET', 'POST'])
def admin_login(request):
    if request.user.is_authenticated and request.user.is_staff:
        return redirect('booking:dashboard')
    error = ''
    if request.method == 'POST':
        username = (request.POST.get('username') or '').strip()
        password = request.POST.get('password') or ''
        user = authenticate(request, username=username, password=password)
        if user and user.is_staff:
            login(request, user)
            next_url = (request.POST.get('next') or '').strip()
            if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
                return redirect(next_url)
            return redirect('booking:dashboard')
        error = 'Anmeldung nicht möglich. Bitte prüfe deine Zugangsdaten.'
    return render(request, 'booking/admin_login.html', {'error': error, 'next': request.GET.get('next', '')})


def admin_logout(request):
    logout(request)
    return redirect('booking:admin_login')


def _patient_file_path(stored_name):
    root = Path(settings.PATIENT_FILES_ROOT).resolve()
    candidate = (root / stored_name).resolve()
    if candidate != root and root not in candidate.parents:
        raise Http404('Datei nicht gefunden')
    return candidate


def _delete_patient_file(record):
    if not record.stored_name:
        return
    try:
        path = _patient_file_path(record.stored_name)
        if path.exists() and path.is_file():
            path.unlink()
        parent = path.parent
        root = Path(settings.PATIENT_FILES_ROOT).resolve()
        if parent != root and parent.exists() and not any(parent.iterdir()):
            parent.rmdir()
    except (OSError, Http404):
        pass


def _calendar_position(starts_at, ends_at):
    local_start = clinic_localtime(starts_at)
    local_end = clinic_localtime(ends_at)
    start_minute = max(CALENDAR_START_HOUR * 60, local_start.hour * 60 + local_start.minute)
    end_minute = min(CALENDAR_END_HOUR * 60, local_end.hour * 60 + local_end.minute)
    total = (CALENDAR_END_HOUR - CALENDAR_START_HOUR) * 60
    top = max(0, ((start_minute - CALENDAR_START_HOUR * 60) / total) * 100)
    height = max(0, ((end_minute - start_minute) / total) * 100)
    return round(top, 4), round(height, 4)


def _clean_calendar_reason(reason):
    value = (reason or '').strip()
    prefixes = ('[NOTE]', '[BLOCKNOTE]', '[ALL]', '[STAFF]', '[SERVICE]')
    changed = True
    while changed:
        changed = False
        for prefix in prefixes:
            if value.startswith(prefix):
                value = value[len(prefix):].lstrip()
                changed = True
    if value.startswith('[SERVICE:') and ']' in value:
        value = value.split(']', 1)[1].lstrip()
    return value or 'Notiz'


def _calendar_block_kind(reason):
    value = reason or ''
    if value.startswith('[NOTE]'):
        return 'note'
    if value.startswith('[BLOCKNOTE]'):
        return 'blocked-note'
    return 'blocked'


def _calendar_scope_prefix(scope, service_id=None):
    if scope == 'all':
        return '[ALL]'
    if scope == 'service' and service_id:
        return f'[SERVICE:{service_id}]'
    return '[STAFF]'



def _doctor_patient_scope(request, customer):
    """Return clinician context, denying unrelated patients before any record work."""
    from .doctor_views import _doctor_staff, _own_customer_ids
    staff = _doctor_staff(request)
    if staff and customer.pk not in _own_customer_ids(staff):
        raise Http404('Patient nicht zugeordnet')
    return staff


def _doctor_visible_records(request, customer, staff):
    records = PatientRecord.objects.filter(customer=customer)
    if staff:
        records = records.filter(
            Q(appointment__staff_id=staff.pk) | Q(uploaded_by=request.user)
            | Q(source__in=['botoxbogen', 'a_esthetic_app'])
        )
    return records


@staff_member_required(login_url='/verwaltung/login/')
@require_http_methods(['GET', 'POST'])
def patient_file(request, customer_id):
    customer = get_object_or_404(Customer, pk=customer_id)
    doctor_staff = _doctor_patient_scope(request, customer)
    notice = request.GET.get('notice', '')

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'add_record':
            from .patient_uploads import PatientUploadError, save_patient_upload
            appointment = None
            appt_id = str(request.POST.get('appointment_id') or '').strip()
            if appt_id:
                permitted = Appointment.objects.filter(pk=appt_id, customer=customer)
                if doctor_staff:
                    permitted = permitted.filter(staff_id=doctor_staff.pk)
                appointment = permitted.first()
                if doctor_staff and not appointment:
                    raise Http404('Termin nicht zugeordnet')
            shared = request.POST.get('shared_with_customer') == 'on'
            try:
                records = save_patient_upload(
                    user=request.user, customer=customer,
                    files=request.FILES.getlist('file'),
                    kind=str(request.POST.get('kind') or 'document'),
                    title=str(request.POST.get('title') or '').strip(),
                    note=str(request.POST.get('note') or '').strip(),
                    appointment=appointment, shared=shared,
                    source='book_staff' if doctor_staff else 'manual',
                )
            except PatientUploadError as exc:
                notice_code = {'file_type': 'file-type', 'file_size': 'file-size',
                               'type_error': 'type-error'}.get(str(exc), str(exc))
                return redirect(f'/verwaltung/patienten/{customer.pk}/?notice={notice_code}#akte')
            if shared:
                from .patient_portal import _notify_customer
                for record in records:
                    _notify_customer(record)
            return redirect(f'/verwaltung/patienten/{customer.pk}/?notice=added#akte')

        if doctor_staff and action == 'toggle_share':
            from .patient_portal import _notify_customer, APP_SHARED_SOURCES
            record = get_object_or_404(_doctor_visible_records(request, customer, doctor_staff),
                                       public_id=request.POST.get('record_id'))
            if record.source in APP_SHARED_SOURCES:
                return redirect(f'/verwaltung/patienten/{customer.pk}/?notice=customer-owned#akte')
            metadata = record.metadata.copy() if isinstance(record.metadata, dict) else {}
            target = not (metadata.get('shared_with_customer') is True)
            metadata['shared_with_customer'] = target
            metadata['shared_by_user_id' if target else 'unshared_by_user_id'] = request.user.pk
            record.metadata = metadata
            record.save(update_fields=['metadata'])
            if target:
                _notify_customer(record)
            return redirect(f'/verwaltung/patienten/{customer.pk}/?notice={"shared" if target else "unshared"}#akte')

        if action == 'delete_record':
            record = get_object_or_404(
                _doctor_visible_records(request, customer, doctor_staff),
                pk=request.POST.get('record_id'),
            )
            _delete_patient_file(record)
            record.delete()
            return redirect(f'/verwaltung/patienten/{customer.pk}/?notice=deleted#akte')

    appointments = (
        Appointment.objects.filter(customer=customer, **(
            {'staff_id': doctor_staff.pk} if doctor_staff else {}
        ))
        .select_related('service', 'staff')
        .order_by('-starts_at')[:80]
    )
    records = (
        _doctor_visible_records(request, customer, doctor_staff)
        .select_related('appointment', 'appointment__service', 'uploaded_by')
        .order_by('-created_at', '-pk')
    )
    last_appointment = next((item for item in appointments if item.status != 'cancelled'), None)
    context = {
        'customer': customer,
        'doctor_mode': doctor_staff is not None,
        'appointments': appointments,
        'records': records,
        'record_kinds': PatientRecord.KIND,
        'notice': notice,
        'last_appointment': last_appointment,
        'max_upload_mb': settings.PATIENT_FILE_MAX_BYTES // (1024 * 1024),
    }
    return render(request, 'booking/patient_file.html', context)


@staff_member_required(login_url='/verwaltung/login/')
@require_http_methods(['GET'])
def patient_record_file(request, customer_id, record_id):
    customer = get_object_or_404(Customer, pk=customer_id)
    doctor_staff = _doctor_patient_scope(request, customer)
    record = get_object_or_404(_doctor_visible_records(request, customer, doctor_staff),
                               public_id=record_id)
    if not record.stored_name:
        raise Http404('Keine Datei vorhanden')
    path = _patient_file_path(record.stored_name)
    if not path.exists() or not path.is_file():
        raise Http404('Datei nicht gefunden')
    from .record_previews import content_type
    mime = content_type(record, path)
    # Android/iOS WebViews do not reliably open native PDF tabs. Old PDF links
    # enter the same authenticated viewer as the new record cards.
    if mime == 'application/pdf' and request.GET.get('download') != '1' and request.GET.get('raw') != '1':
        return redirect('booking:patient_record_view', customer_id=customer_id, record_id=record_id)
    response = FileResponse(
        path.open('rb'),
        content_type=mime,
        as_attachment=request.GET.get('download') == '1',
        filename=record.original_name or path.name,
    )
    response['Cache-Control'] = 'private, no-store, max-age=0'
    response['Pragma'] = 'no-cache'
    return response


@staff_member_required(login_url='/verwaltung/login/')
@require_http_methods(['GET', 'POST'])
def dashboard(request):
    doctor_staff = getattr(request, 'doctor_staff_scope', None)
    staff_qs = StaffMember.clinical_choices().filter(active=True).order_by('sort_order', 'display_name')
    if doctor_staff is not None:
        staff_qs = staff_qs.filter(pk=doctor_staff.pk)
    selected_staff = None
    selected_id = request.POST.get('staff_id') or request.GET.get('staff')
    if selected_id:
        selected_staff = staff_qs.filter(pk=selected_id).first()
    if not selected_staff:
        selected_staff = staff_qs.first()

    calendar_date = parse_date(request.GET.get('date') or '') or clinic_localdate()
    calendar_view = request.GET.get('cal_view') or 'day'
    if calendar_view not in {'day', 'week', 'provider', 'service'}:
        calendar_view = 'day'

    notice = request.GET.get('notice', '')
    if request.method == 'POST':
        action = request.POST.get('action')
        return_date = request.POST.get('return_date') or calendar_date.isoformat()
        return_view = request.POST.get('return_view') or calendar_view
        staff_suffix = f'&staff={selected_staff.pk}' if selected_staff else ''
        calendar_return = f'/verwaltung/?date={return_date}&cal_view={return_view}{staff_suffix}'

        if action == 'save_hours' and selected_staff:
            if source_staff(selected_staff):
                return redirect(f'/verwaltung/?staff={selected_staff.pk}&notice=hours-source#einstellungen')
            WorkingHour.objects.filter(staff=selected_staff).delete()
            for weekday in range(7):
                if request.POST.get(f'day_{weekday}_enabled') != 'on':
                    continue
                for period in (1, 2):
                    start = parse_time(request.POST.get(f'day_{weekday}_start_{period}', '') or '')
                    end = parse_time(request.POST.get(f'day_{weekday}_end_{period}', '') or '')
                    if start and end and end > start:
                        WorkingHour.objects.create(
                            staff=selected_staff,
                            weekday=weekday,
                            start_time=start,
                            end_time=end,
                            active=True,
                        )
            return redirect(f'/verwaltung/?staff={selected_staff.pk}&notice=hours#einstellungen')

        if action == 'add_block' and selected_staff:
            starts_at = parse_clinic_wall_time(request.POST.get('block_date'), request.POST.get('block_start'))
            ends_at = parse_clinic_wall_time(request.POST.get('block_date'), request.POST.get('block_end'))
            if not starts_at or not ends_at or ends_at <= starts_at:
                return redirect(f'/verwaltung/?staff={selected_staff.pk}&notice=block-error#einstellungen')
            reason = (request.POST.get('block_reason') or 'Gesperrt').strip()[:120]
            if not create_periods(staff_qs.filter(pk=selected_staff.pk), selected_staff, starts_at, ends_at,
                                  '[BLOCKNOTE][STAFF] ' + reason):
                return redirect(f'{calendar_return}&notice=block-error')
            return redirect(f'/verwaltung/?staff={selected_staff.pk}&notice=block#einstellungen')

        if action == 'delete_block' and selected_staff:
            block = BlockedPeriod.objects.filter(pk=request.POST.get('block_id'), staff=selected_staff).first()
            if block and block.simplybook_managed:
                return redirect(f'/verwaltung/?staff={selected_staff.pk}&notice=simplybook-block-read-only#einstellungen')
            if block:
                block.delete()
            return redirect(f'/verwaltung/?staff={selected_staff.pk}&notice=block-deleted#einstellungen')

        if action == 'add_calendar_note' and selected_staff:
            starts_at = parse_clinic_wall_time(request.POST.get('note_date'), request.POST.get('note_start'))
            ends_at = parse_clinic_wall_time(request.POST.get('note_date'), request.POST.get('note_end'))
            if not starts_at or not ends_at or ends_at <= starts_at:
                return redirect(f'{calendar_return}&notice=note-error')
            text = (request.POST.get('note_text') or '').strip()[:120]
            scope = request.POST.get('note_scope') or 'all'
            service_id = request.POST.get('note_service_id') or None
            is_blocked = request.POST.get('note_blocked') == 'on'
            prefix = '[BLOCKNOTE]' if is_blocked else '[NOTE]'
            scope_prefix = _calendar_scope_prefix(scope, service_id)
            reason = f'{prefix}{scope_prefix} {text or "Notiz"}'[:160]

            targets = staff_qs
            if scope == 'staff':
                targets = staff_qs.filter(pk=selected_staff.pk)
            elif scope == 'service' and service_id:
                targets = staff_qs.filter(services__pk=service_id).distinct()
            if not create_periods(targets, selected_staff, starts_at, ends_at, reason):
                return redirect(f'{calendar_return}&notice=note-error')
            return redirect(f'{calendar_return}&notice=note')

        if action == 'delete_calendar_item':
            item = BlockedPeriod.objects.filter(pk=request.POST.get('block_id')).first()
            if item and item.simplybook_managed:
                return redirect(f'{calendar_return}&notice=simplybook-block-read-only')
            if item:
                item.delete()
            return redirect(calendar_return)

        if action == 'add_customer':
            first_name = (request.POST.get('first_name') or '').strip()[:80]
            last_name = (request.POST.get('last_name') or '').strip()[:80]
            email = (request.POST.get('email') or '').strip().lower()
            phone = (request.POST.get('phone') or '').strip()[:40]
            if not first_name or not email or '@' not in email:
                return redirect('/verwaltung/?notice=customer-error#kunden')
            customer = Customer.objects.filter(email__iexact=email).order_by('pk').first()
            if customer:
                customer.first_name = first_name
                customer.last_name = last_name or customer.last_name
                customer.phone = phone or customer.phone
                customer.save(update_fields=['first_name', 'last_name', 'phone', 'updated_at'])
            else:
                customer = Customer.objects.create(first_name=first_name, last_name=last_name, email=email, phone=phone)
            destination = request.POST.get('return_to') or 'kunden'
            return redirect(f'/verwaltung/?notice=customer#{destination}')

        if action == 'add_appointment':
            service = Service.objects.filter(pk=request.POST.get('service_id'), active=True).first()
            staff = staff_qs.filter(pk=request.POST.get('appointment_staff_id') or (selected_staff.pk if selected_staff else None)).first()
            customer = Customer.objects.filter(pk=request.POST.get('customer_id')).first()
            starts_at = parse_clinic_wall_time(request.POST.get('appointment_date'), request.POST.get('appointment_time'))
            if not service or not staff or not customer or not starts_at:
                return redirect(f'{calendar_return}&notice=booking-error')
            if not staff.services.filter(pk=service.pk).exists():
                return redirect(f'{calendar_return}&notice=booking-service-error')
            request_key = request.POST.get('appointment_request_key')
            try:
                key = f'web-staff-{request.user.pk}-{uuid.UUID(request_key)}' if request_key else None
            except ValueError:
                return redirect(f'{calendar_return}&notice=booking-error')
            with transaction.atomic():
                staff = StaffMember.objects.select_for_update().get(pk=staff.pk)
                if key:
                    previous = Appointment.objects.filter(idempotency_key=key).first()
                    if previous:
                        same = (previous.customer_id, previous.staff_id, previous.service_id, previous.starts_at) == (
                            customer.pk, staff.pk, service.pk, starts_at)
                        outcome = ('booking-pending' if previous.simplybook_sync_state in {'queued', 'sending', 'review', 'blocked'}
                                   else 'booking') if same else 'booking-conflict'
                        return redirect(f'{calendar_return}&notice={outcome}')
                ends_at = add_elapsed(starts_at, service.reserved_duration)
                if BlockedPeriod.objects.filter(staff=staff, starts_at__lt=ends_at, ends_at__gt=starts_at).exclude(
                    reason__startswith='[NOTE]',
                ).exists():
                    return redirect(f'{calendar_return}&notice=booking-conflict')
                appointment = Appointment(
                    customer=customer, service=service, staff=staff, starts_at=starts_at, ends_at=ends_at,
                    treatment_minutes_at_booking=service.duration_minutes, status='confirmed', source='admin',
                    returning_customer=Appointment.objects.filter(customer=customer).exists(),
                    marketing_opt_in=False, idempotency_key=key,
                )
                try:
                    prepare_staff_booking(appointment, request_key=key)
                except ValidationError:
                    return redirect(f'{calendar_return}&notice=booking-source-unavailable')
                try:
                    appointment.full_clean()
                    appointment.save()
                except ValidationError:
                    return redirect(f'{calendar_return}&notice=booking-conflict')
            if appointment.simplybook_sync_state == 'queued':
                try:
                    notify_admin_pending_created(appointment)
                except Exception:
                    logger.exception('Admin-Buchungsanfrage konnte nicht gemeldet werden')
                return redirect(f'{calendar_return}&notice=booking-pending')
            try:
                send_customer_booking_email(appointment)
            except Exception:
                logger.exception('Admin-Termin gespeichert, Bestätigungs-E-Mail konnte nicht versendet werden')
            notify_admin_created(appointment)
            return redirect(f'{calendar_return}&notice=booking')

        if action == 'appointment_status':
            appointment = get_object_or_404(
                Appointment.objects.select_related('customer', 'service', 'staff'),
                pk=request.POST.get('appointment_id'),
            )
            previous = appointment_snapshot(appointment)
            if independent_mode() and request.POST.get('status') == 'cancelled':
                ok = cancel_staff(appointment, request.POST.get('appointment_revision'))
                return redirect('/verwaltung/kalender/?notice=' + ('appointment-updated' if ok else 'appointment-edit-error'))
            if source_managed(appointment):
                return redirect('/verwaltung/kalender/?notice=appointment-edit-error')
            status = request.POST.get('status')
            allowed = {item[0] for item in Appointment.STATUS}
            if status not in allowed:
                return HttpResponseBadRequest('Ungültiger Status')
            with transaction.atomic():
                StaffMember.objects.select_for_update().get(pk=appointment.staff_id)
                current = Appointment.objects.select_for_update().filter(pk=appointment.pk,staff_id=appointment.staff_id).first()
                expected = request.POST.get('appointment_revision') or appointment.updated_at.isoformat()
                if not current or current.updated_at.isoformat() != expected or current.status == 'cancelled':
                    return redirect('/verwaltung/kalender/?notice=appointment-edit-error')
                appointment = current
                if status in ('new','confirmed') and appointment.status not in ('new','confirmed'):
                    if (BlockedPeriod.objects.filter(staff_id=appointment.staff_id, starts_at__lt=appointment.ends_at,
                        ends_at__gt=appointment.starts_at).exclude(reason__startswith='[NOTE]').exists() or
                        Appointment.objects.filter(staff_id=appointment.staff_id, status__in=('new','confirmed'),
                        starts_at__lt=appointment.ends_at, ends_at__gt=appointment.starts_at).exclude(pk=appointment.pk).exists()):
                        return redirect('/verwaltung/kalender/?notice=appointment-edit-error')
                appointment.status = status
                appointment.save(update_fields=['status', 'updated_at'])
            notify_admin_changed(appointment, previous)
            suffix = f'&staff={selected_staff.pk}' if selected_staff else ''
            return redirect(f'/verwaltung/?notice=appointment{suffix}#termine')

        if action == 'save_service':
            service = get_object_or_404(Service, pk=request.POST.get('service_id'))
            service.name = (request.POST.get('name') or service.name).strip()[:140]
            service.price_label = (request.POST.get('price_label') or '').strip()[:80]
            try:
                service.duration_minutes = max(5, int(request.POST.get('duration_minutes') or service.duration_minutes))
                service.buffer_minutes = max(0, int(request.POST.get('buffer_minutes') or 0))
            except ValueError:
                return redirect('/verwaltung/?notice=service-error#behandlungen')
            service.active = request.POST.get('active') == 'on'
            service.bookable = request.POST.get('bookable') == 'on'
            service.requires_confirmation = request.POST.get('requires_confirmation') == 'on'
            service.save()
            return redirect('/verwaltung/?notice=service#behandlungen')

    now = timezone.now()
    today = clinic_localdate()
    appointment_scope = Appointment.objects.all()
    customer_scope = Customer.objects.all()
    if doctor_staff is not None:
        appointment_scope = appointment_scope.filter(staff_id=doctor_staff.pk)
        from .models import DoctorPatientAccess
        customer_scope = customer_scope.filter(
            Q(pk__in=appointment_scope.values('customer_id')) |
            Q(pk__in=DoctorPatientAccess.objects.filter(staff_id=doctor_staff.pk).values('customer_id'))
        )
    upcoming = (
        appointment_scope.select_related('customer', 'service', 'staff')
        .filter(starts_at__gte=now)
        .order_by('starts_at')[:80]
    )
    customers = (
        customer_scope.annotate(
            record_count=Count('patient_records', distinct=True),
            appointment_count=Count('appointments', distinct=True),
        )
        .order_by('last_name', 'first_name')[:250]
    )
    canonical_service_slugs = [
        'aesthetische-erstberatung', 'botox-neupatient', 'botox-bestandspatient', 'hyaluron',
        'laser-haarentfernung', 'rf-microneedling', 'skinbooster', 'infusionstherapie',
        'injektionslipolyse', 'kontrolltermin',
    ]
    services = Service.objects.filter(slug__in=canonical_service_slugs).order_by('sort_order', 'name')
    if doctor_staff is not None:
        services = services.filter(staff_members=doctor_staff)

    weekday_labels = dict(WorkingHour.WEEKDAYS)
    hour_map = {day: [] for day in range(7)}
    if selected_staff:
        for item in WorkingHour.objects.filter(staff=selected_staff, active=True).order_by('weekday', 'start_time'):
            hour_map[item.weekday].append(item)
    availability_rows = []
    for weekday in range(7):
        intervals = hour_map[weekday][:2]
        availability_rows.append({
            'weekday': weekday,
            'label': weekday_labels[weekday],
            'enabled': bool(intervals),
            'start_1': intervals[0].start_time.strftime('%H:%M') if len(intervals) > 0 else '09:00',
            'end_1': intervals[0].end_time.strftime('%H:%M') if len(intervals) > 0 else '18:00',
            'start_2': intervals[1].start_time.strftime('%H:%M') if len(intervals) > 1 else '',
            'end_2': intervals[1].end_time.strftime('%H:%M') if len(intervals) > 1 else '',
        })

    blocked = []
    if selected_staff:
        blocked = BlockedPeriod.objects.filter(staff=selected_staff, ends_at__gte=now).order_by('starts_at')[:30]

    if calendar_view == 'week':
        range_start = calendar_date - timedelta(days=calendar_date.weekday())
        range_end = range_start + timedelta(days=7)
        previous_date = range_start - timedelta(days=7)
        next_date = range_start + timedelta(days=7)
    else:
        range_start = calendar_date
        range_end = range_start + timedelta(days=1)
        previous_date = range_start - timedelta(days=1)
        next_date = range_start + timedelta(days=1)

    calendar_appointments = Appointment.objects.none()
    calendar_blocks = BlockedPeriod.objects.none()
    # Day/week/service are scoped to the selected clinician. Provider mode
    # shows the same date as one real column per *authorized* clinician.
    # doctor_staff_scope restricts staff_qs server-side before reaching here.
    group_staff_members = list(staff_qs)
    visible_staff_ids = (
        [member.pk for member in group_staff_members]
        if calendar_view == 'provider'
        else ([selected_staff.pk] if selected_staff else [])
    )
    if visible_staff_ids:
        start_dt = timezone.make_aware(datetime.combine(range_start, datetime.min.time()), CLINIC_TZ)
        end_dt = timezone.make_aware(datetime.combine(range_end, datetime.min.time()), CLINIC_TZ)
        calendar_appointments = (
            Appointment.objects.filter(
                staff_id__in=visible_staff_ids,
                starts_at__lt=end_dt,
                ends_at__gt=start_dt,
            )
            .exclude(status='cancelled')
            .select_related('customer', 'service', 'staff')
            .order_by('starts_at')
        )
        calendar_blocks = BlockedPeriod.objects.filter(
            staff_id__in=visible_staff_ids,
            starts_at__lt=end_dt,
            ends_at__gt=start_dt,
        ).order_by('starts_at')

    day_names = ['Mo', 'Di', 'Mi', 'Do', 'Fr', 'Sa', 'So']
    calendar_days = []
    day_cursor = range_start
    tz = CLINIC_TZ
    while day_cursor < range_end:
        visible_start = timezone.make_aware(datetime.combine(day_cursor, time(CALENDAR_START_HOUR)), tz)
        visible_end = timezone.make_aware(datetime.combine(day_cursor, time(CALENDAR_END_HOUR)), tz)
        working_segments = []
        for working in hour_map.get(day_cursor.weekday(), []):
            start = timezone.make_aware(datetime.combine(day_cursor, working.start_time), CLINIC_TZ)
            end = timezone.make_aware(datetime.combine(day_cursor, working.end_time), CLINIC_TZ)
            if end <= visible_start or start >= visible_end:
                continue
            top, height = _calendar_position(start, end)
            working_segments.append({'top': top, 'height': height, 'label': f'{working.start_time:%H:%M}–{working.end_time:%H:%M}'})

        appointments_for_day = []
        for item in calendar_appointments:
            if item.ends_at <= visible_start or item.starts_at >= visible_end:
                continue
            top, height = _calendar_position(max(item.starts_at, visible_start), min(item.ends_at, visible_end))
            appointments_for_day.append({'item': item, 'top': top, 'height': height,
                                          'buffer_percent': visible_buffer_percent(item, visible_start, visible_end)})

        blocks_for_day = []
        for block in calendar_blocks:
            if block.ends_at <= visible_start or block.starts_at >= visible_end:
                continue
            top, height = _calendar_position(max(block.starts_at, visible_start), min(block.ends_at, visible_end))
            blocks_for_day.append({
                'item': block,
                'top': top,
                'height': height,
                'kind': _calendar_block_kind(block.reason),
                'label': _clean_calendar_reason(block.reason),
            })

        calendar_days.append({
            'date': day_cursor,
            'day_name': day_names[day_cursor.weekday()],
            'working_segments': working_segments,
            'appointments': appointments_for_day,
            'blocks': blocks_for_day,
            'is_today': day_cursor == today,
        })
        day_cursor += timedelta(days=1)

    # True timeline columns for the additional SimplyBook modes. Reuse
    # the existing appointments, block labels and working-hour geometry.
    # Never reuse the selected admin's data in another clinician's column.
    if calendar_view in {'provider', 'service'}:
        grouped_day = calendar_date
        visible_start = timezone.make_aware(datetime.combine(grouped_day, time(CALENDAR_START_HOUR)), tz)
        visible_end = timezone.make_aware(datetime.combine(grouped_day, time(CALENDAR_END_HOUR)), tz)
        all_appointments = list(calendar_appointments)
        all_blocks = list(calendar_blocks)

        def make_group_column(*, title, group_appointments, group_blocks, schedule):
            working_segments = []
            for working in schedule:
                start = timezone.make_aware(datetime.combine(grouped_day, working.start_time), tz)
                end = timezone.make_aware(datetime.combine(grouped_day, working.end_time), tz)
                if end > visible_start and start < visible_end:
                    top, height = _calendar_position(start, end)
                    working_segments.append({
                        'top': top, 'height': height,
                        'label': f'{working.start_time:%H:%M}–{working.end_time:%H:%M}',
                    })
            appointments = []
            for item in group_appointments:
                if item.ends_at > visible_start and item.starts_at < visible_end:
                    top, height = _calendar_position(max(item.starts_at, visible_start), min(item.ends_at, visible_end))
                    appointments.append({'item': item, 'top': top, 'height': height,
                                          'buffer_percent': visible_buffer_percent(item, visible_start, visible_end)})
            blocks = []
            for item in group_blocks:
                if item.ends_at > visible_start and item.starts_at < visible_end:
                    top, height = _calendar_position(max(item.starts_at, visible_start), min(item.ends_at, visible_end))
                    blocks.append({
                        'item': item, 'top': top, 'height': height,
                        'kind': _calendar_block_kind(item.reason),
                        'label': _clean_calendar_reason(item.reason),
                    })
            return {
                'date': grouped_day, 'day_name': title, 'column_label': title,
                'working_segments': working_segments,
                'appointments': appointments, 'blocks': blocks,
                'is_today': grouped_day == today,
            }

        if calendar_view == 'provider':
            # This query also obeys doctor_staff_scope through visible_staff_ids.
            schedules = WorkingHour.objects.filter(
                staff_id__in=visible_staff_ids, active=True,
                weekday=grouped_day.weekday(),
            ).order_by('start_time')
            hours_by_staff = {}
            for working in schedules:
                hours_by_staff.setdefault(working.staff_id, []).append(working)
            calendar_days = [
                make_group_column(
                    title=member.display_name,
                    group_appointments=[a for a in all_appointments if a.staff_id == member.pk],
                    group_blocks=[b for b in all_blocks if b.staff_id == member.pk],
                    schedule=hours_by_staff.get(member.pk, []),
                )
                for member in group_staff_members
            ]
        else:
            # Expose real configured services as columns. Imported appointments
            # also count, even if a service was later deactivated.
            configured = list(
                Service.objects.filter(
                    staff_members=selected_staff, active=True,
                ).order_by('sort_order', 'name')
            ) if selected_staff else []
            seen_ids = {service.pk for service in configured}
            for item in all_appointments:
                if item.service_id not in seen_ids:
                    configured.append(item.service)
                    seen_ids.add(item.service_id)
            calendar_days = [
                make_group_column(
                    title=service.name,
                    group_appointments=[a for a in all_appointments if a.service_id == service.pk],
                    # A staff-wide blocked period affects every service.
                    group_blocks=[b for b in all_blocks if b.staff_id == selected_staff.pk],
                    schedule=hour_map.get(grouped_day.weekday(), []),
                )
                for service in configured
            ]
        # One empty-state column rather than an invalid zero-column grid.
        if not calendar_days:
            calendar_days = [make_group_column(
                title='Keine Einträge', group_appointments=[],
                group_blocks=[], schedule=[],
            )]

    # Keep appointment totals visible per clinician even when the currently selected
    # clinician has no bookings. The calendar itself remains scoped to one doctor.
    staff_members = list(staff_qs)
    day_start = timezone.make_aware(
        datetime.combine(range_start, datetime.min.time()),
        CLINIC_TZ,
    )
    day_end = timezone.make_aware(
        datetime.combine(range_end, datetime.min.time()),
        CLINIC_TZ,
    )
    count_rows = (
        Appointment.objects.filter(
            staff_id__in=[member.pk for member in staff_members],
            starts_at__lt=day_end,
            ends_at__gt=day_start,
        )
        .exclude(status='cancelled')
        .values('staff_id')
        .annotate(total=Count('pk'))
    )
    count_by_staff = {row['staff_id']: row['total'] for row in count_rows}
    for member in staff_members:
        member.calendar_period_count = count_by_staff.get(member.pk, 0)

    # External imports can contain overlapping confirmed appointments. Do not
    # silently hide them or delete either patient record: flag the overlap.
    calendar_overlaps = []
    known_end_by_staff = {}
    for item in calendar_appointments:
        # Two simultaneous bookings for different doctors are not a conflict.
        known_end = known_end_by_staff.get(item.staff_id)
        if known_end is not None and item.starts_at < known_end:
            start_label = clinic_localtime(item.starts_at).strftime('%d.%m. %H:%M')
            if start_label not in calendar_overlaps:
                calendar_overlaps.append(start_label)
        known_end_by_staff[item.staff_id] = max(known_end, item.ends_at) if known_end else item.ends_at

    route = getattr(request.resolver_match, 'url_name', None)
    admin_page, admin_page_title = {
        'admin_bookings': ('bookings', 'Buchungen'),
        'admin_customers': ('customers', 'Patienten & Akten'),
        'admin_settings': ('settings', 'Einstellungen'),
        'admin_services': ('services', 'Behandlungen'),
        'admin_information': ('information', 'Informationen'),
    }.get(route, ('calendar', 'Kalender'))
    context = {
        'admin_page': admin_page,
        'admin_page_title': admin_page_title,
        'doctor_mode': doctor_staff is not None,
        'today_count': appointment_scope.filter(starts_at__date=today).exclude(status='cancelled').count(),
        'new_count': appointment_scope.filter(status='new', starts_at__gte=now).count(),
        'pending_sync_count': appointment_scope.filter(status='new', simplybook_sync_state__in=['queued','sending']).count(),
        'sync_review_count': appointment_scope.filter(status='new', simplybook_sync_state__in=['review','blocked']).count(),
        'customer_count': customer_scope.count(),
        'staff_count': staff_qs.count(),
        'staff_members': staff_members,
        'calendar_overlaps': calendar_overlaps[:5],
        'selected_staff': selected_staff,
        'availability_rows': availability_rows,
        'blocked_periods': blocked,
        'upcoming': upcoming,
        'services': services,
        'customers': customers,
        'appointment_statuses': Appointment.STATUS,
        'notice': notice,
        'calendar_date': calendar_date,
        'calendar_view': calendar_view,
        'calendar_days': calendar_days,
        'calendar_strip_days': [
            {
                'date': calendar_date - timedelta(days=calendar_date.weekday()) + timedelta(days=offset),
                'label': ['Mo', 'Di', 'Mi', 'Do', 'Fr', 'Sa', 'So'][offset],
                'selected': (calendar_date - timedelta(days=calendar_date.weekday()) + timedelta(days=offset)) == calendar_date,
                'today': (calendar_date - timedelta(days=calendar_date.weekday()) + timedelta(days=offset)) == today,
            }
            for offset in range(7)
        ],
        'calendar_hour_labels': [f'{hour:02d}:00' for hour in range(CALENDAR_START_HOUR, CALENDAR_END_HOUR + 1)],
        'calendar_start_hour': CALENDAR_START_HOUR,
        'calendar_end_hour': CALENDAR_END_HOUR,
        'previous_date': previous_date,
        'next_date': next_date,
        'range_start': range_start,
        'range_end_display': range_end - timedelta(days=1),
    }
    context['appointment_request_key'] = uuid.uuid4()
    context['working_hours_source_managed'] = bool(selected_staff and source_staff(selected_staff))
    return render(request, 'booking/dashboard.html', context)
