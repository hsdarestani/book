"""API for the bundled staff workspace. Desktop routes retain their existing contracts."""

import base64
import binascii
import hashlib
import json
import logging
import os
import re
from copy import copy
from io import BytesIO
from datetime import datetime, timedelta
from uuid import UUID
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models import Prefetch, Q, Count
from django.http import FileResponse, HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .operating_mode import independent_mode
from .local_calendar import valid_appointment_start, block_revision, cancel_locked, period_conflict, valid_period_time
from .app_admin_api import _day_bounds, _private as _staff_private, _service_payload
from .calendar_admin_api import _block_payload
from .clinical_time import CLINIC_TZ, add_elapsed, clinic_localdate, clinic_localtime, clinic_wall_time, parse_clinic_wall_time, parse_appointment_start
from .doctor_views import _save_availability, _save_weekly, _time
from .emails import send_customer_booking_email
from .internal_api import _patient_path
from .patient_uploads import save_patient_upload, PatientUploadError
from .models import (
    Appointment, BlockedPeriod, Customer, DailyAvailabilityOverride, DoctorPatientAccess,
    MobileStaffCancellation, MobileStaffCommand, PatientRecord, Service, StaffMember, WorkingHour, OfficeIntakeForm, StaffBookingAlert,
)
from .intake_forms import build_intake_pdf, confirm_form_link
from .notifications import appointment_snapshot, notify_admin_changed, notify_admin_created, notify_manual_app_reminder, notify_admin_source_changed, notify_admin_pending_created
from .simplybook_writeback import source_managed as _managed_appointment, source_editable, change_locked, source_id, _details, _identity, pending_review_cancellable, cancel_pending_review_locked
from .simplybook_outbound import ARIANE, UNIT_ID, SOURCE_AVAILABILITY_ERRORS, integrated, session, _same_booking
from .simplybook_calendar import ACTION_ID_BASE, CalendarSourceConflict, mutate_note, notes_enabled, source_revision, source_staff, _notes_session, _note, note_fields, _digest
from .services import effective_working_ranges, prepare_staff_booking
from .patient_identity_review import possible_duplicate_pairs
from .patient_identity_views import process_decision

logger = logging.getLogger(__name__)

# Public protocol identifier, not a process identity or deployment secret.
CALENDAR_EDITABILITY_CONTRACT = 'source-revisions-v2'


def _private(payload, status=200):
    response = _staff_private(payload, status)
    response['X-APlus-Staff-Contract'] = CALENDAR_EDITABILITY_CONTRACT
    return response


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _verify(request):
    header = request.headers.get('Authorization', '')
    if not header.startswith('Bearer '):
        return None, 401
    origin = getattr(settings, 'MOBILE_STAFF_IDENTITY_ORIGIN', 'https://app.a-esthetic.de')
    remote = Request(
        f'{origin}/api/mobile/staff/session/',
        headers={'Authorization': header, 'Accept': 'application/json'},
    )
    try:
        with build_opener(NoRedirect).open(remote, timeout=5) as response:
            payload = json.loads(response.read(8192))
    except HTTPError as exc:
        return None, exc.code if exc.code in (401, 403) else 503
    except (URLError, TimeoutError, OSError, ValueError):
        return None, 503
    if (not isinstance(payload, dict) or type(payload.get('id')) is not int or payload['id'] < 1
            or payload.get('role') not in ('admin', 'doctor')):
        return None, 403
    return payload, 200


def _providers(actor):
    qs = StaffMember.objects.filter(active=True).order_by('sort_order', 'display_name')
    if actor['role'] == 'doctor':
        qs = qs.filter(role='doctor', display_name__iexact='Qamar Hameed')
    return qs


def _people(actor, providers):
    qs = Customer.objects.all()
    if actor['role'] == 'doctor':
        qs = qs.filter(
            Q(pk__in=Appointment.objects.filter(staff__in=providers).values('customer_id'))
            | Q(pk__in=DoctorPatientAccess.objects.filter(staff__in=providers).values('customer_id'))
        )
    return qs


def _records(actor, person, providers):
    records = person.patient_records.all()
    if actor['role'] == 'doctor':
        records = records.filter(
            Q(appointment__staff__in=providers)
            | Q(uploaded_by__username=f"aplus_app_admin_{actor['id']}")
            | Q(source='mobile_staff', metadata__actor_id=actor['id'])
            | Q(source__in=['botoxbogen', 'a_esthetic_app'])
        )
    return records


def _person(person):
    return {'id': person.pk, 'name': person.full_name, 'email': person.contact_email, 'phone': person.contact_phone}


def _contact(person):
    payload = _person(person)
    serialized = json.dumps([person.pk, payload['email'], payload['phone']])
    return payload | {'contact_revision': hashlib.sha256(serialized.encode()).hexdigest()}


def _save_contact(request, actor, ident):
    if actor['role'] != 'admin':
        return _private({'ok': False, 'error': 'admin_required'}, 403)
    if len(request.body) > 2048:
        raise ValueError('Invalid contact payload')
    data = json.loads(request.body)
    if not isinstance(data, dict) or set(data) - {'revision', 'phone', 'email'}:
        raise ValueError('Invalid contact payload')
    revision = data.get('revision')
    if not isinstance(revision, str) or not re.fullmatch(r'[a-f0-9]{64}', revision):
        raise ValueError('Invalid contact revision')
    changes = {field: data[field] for field in ('email', 'phone') if field in data}
    if not changes or any(not isinstance(item, str) for item in changes.values()):
        raise ValueError('Invalid contact payload')
    if email := changes.get('email'):
        if len(email) > 254 or re.search(r'[<>,;?&#%]', email) or email.lower().endswith('@invalid.local'):
            raise ValueError('Invalid contact email')
        validate_email(email)
        if '.' not in email.rsplit('@', 1)[1]:
            raise ValueError('Invalid contact email')
    if (phone := changes.get('phone')) and not re.fullmatch(r'\+[1-9][0-9]{6,14}', phone):
        raise ValueError('Invalid contact telephone')

    with transaction.atomic():
        person = Customer.objects.select_for_update().filter(pk=ident).first()
        if not person:
            return _private({'ok': False, 'error': 'not_found'}, 404)
        contact = _contact(person)
        changes = {field: item for field, item in changes.items() if contact[field] != item}
        if not changes:
            return _private({'ok': True, 'patient': contact})
        if revision != contact['contact_revision']:
            return _private({'ok': False, 'error': 'contact_conflict'}, 409)
        if (email := changes.get('email')) and Customer.objects.exclude(pk=ident).filter(
            Q(email__iexact=email) | Q(contact_email_override__iexact=email)
        ).exists():
            return _private({'ok': False, 'error': 'contact_conflict'}, 409)
        updates = {f'contact_{field}_override': item for field, item in changes.items()}
        for field, item in updates.items():
            setattr(person, field, item)
        person.save(update_fields=[*updates, 'updated_at'])
        # Do not write the contact details themselves into the audit log.
        logger.info('Staff contact updated: actor_id=%s customer_id=%s fields=%s',
                    actor['id'], ident, ','.join(changes))
        return _private({'ok': True, 'patient': _contact(person)})


def _appointment_editability_reason(item):
    if independent_mode() or not _managed_appointment(item):
        return 'local'
    if os.getenv('SIMPLYBOOK_ADMIN_WRITEBACK_ENABLED', '').lower() != 'true':
        return 'writeback_disabled'
    if item.staff.display_name != ARIANE:
        return 'provider_out_of_scope'
    if item.starts_at <= timezone.now():
        return 'not_future'
    if item.status != 'confirmed':
        return 'not_confirmed'
    if item.simplybook_sync_state not in {'', 'linked'}:
        return 'sync_state_not_ready'
    if source_id(item) is None:
        return 'source_booking_id_missing'
    return 'eligible'


def _block_editability_reason(item, *, admin):
    if independent_mode() or not item.simplybook_managed:
        return 'local'
    if not admin:
        return 'administrator_required'
    if not notes_enabled():
        return 'writeback_disabled'
    if not source_staff(item.staff):
        return 'provider_out_of_scope'
    if item.starts_at <= timezone.now():
        return 'not_future'
    start, end = clinic_localtime(item.starts_at), clinic_localtime(item.ends_at)
    if start.date() != end.date():
        return 'cross_day_interval'
    if any(t.minute % 15 or t.second or t.microsecond for t in (start, end)):
        return 'interval_not_quarter_hour'
    return 'eligible' if source_revision(item) else 'source_revision_missing'


def _source_readback_diagnostic(kind, item):
    """An explicit administrator-only read of a single visible source entry.

    Return finite categories, never a source record, identifier or token. No
    external or local write, and no extra RPCs during ordinary calendar loads.
    """
    if kind == 'appointment':
        if source_id(item) is None:
            return 'source_booking_id_missing'
        try:
            remote = _details(session(), source_id(item))
            event, client = _identity(item, remote)
            expected = copy(item)
            expected.ends_at = item.simplybook_remote_ends_at or item.ends_at
            return 'source_identity_verified' if _same_booking(remote, expected, event, client) else 'source_booking_changed'
        except SOURCE_AVAILABILITY_ERRORS as exc:
            code = str(exc)
            return code if code in {'source_service_mismatch', 'source_client_not_verified', 'source_client_not_unique', 'source_identity_unverified'} else 'source_readback_unverified'
        except Exception:
            return 'source_readback_unverified'
    if independent_mode() or not item.simplybook_managed:
        return 'local'
    try:
        marker = item.reason[:-1].rpartition('\u2063')[2]
        ident = int(marker.replace('\u200b', '0').replace('\u200c', '1'), 2)
        if not 0 < ident < 10**18:
            return 'source_note_id_missing'
        remote = _note(_notes_session(), ident)
        if remote is None:
            return 'source_note_not_found'
        if remote.get('mode') != 'provider' or str(remote.get('provider_id')) != str(UNIT_ID) or remote.get('service_id') not in (None, '', 0, '0'):
            return 'source_scope_not_supported'
        fields = note_fields(remote)
        text = fields['note']
        if len(text) > 120 or text != ' '.join(text.split()):
            return 'source_text_not_lossless'
        if parse_appointment_start(fields['start_date_time']) != item.starts_at or parse_appointment_start(fields['end_date_time']) != item.ends_at:
            return 'source_time_mismatch'
        rev = source_revision(item)
        if not rev:
            return 'source_revision_missing_with_valid_source'
        if rev.source_id != ident or rev.digest != _digest(fields):
            return 'source_revision_mismatch'
        return 'source_identity_verified'
    except Exception:
        # Source exceptions may contain private information. Never forward them.
        return 'source_readback_unverified'


def _pending_local_cancellable(item):
    """Only reservations never claimed for an outbound booking mutation."""
    return (item.source == 'admin' and item.status == 'new'
            and item.simplybook_sync_state in {'queued', 'blocked'}
            and source_id(item) is None and not item.simplybook_event_id
            and not item.simplybook_client_id and item.simplybook_remote_ends_at is None)


def _appointment(item):
    start = clinic_localtime(item.starts_at)
    end = clinic_localtime(item.ends_at)
    treatment_end = clinic_localtime(item.calendar_treatment_end)
    source_managed = _managed_appointment(item)
    return {
        'id': item.pk, 'customer_id': item.customer_id, 'customer_name': item.customer.full_name,
        'staff_id': item.staff_id, 'staff_name': item.staff.display_name, 'service_id': item.service_id,
        'service_name': item.service.name, 'start_at': start.isoformat(), 'end_at': end.isoformat(),
        'date': start.date().isoformat(), 'start': start.strftime('%H:%M'), 'end': end.strftime('%H:%M'),
        'status': item.status, 'notes': item.notes_customer, 'revision': item.updated_at.isoformat(),
        'source_managed': source_managed,
        'source_editable': source_editable(item) or _pending_local_cancellable(item) or pending_review_cancellable(item),
        'source_editability_reason': _appointment_editability_reason(item),
        'sync_state': '' if independent_mode() else item.simplybook_sync_state,
        'source_identity_available': source_id(item) is not None,
        'source_time_supported': item.staff.display_name == ARIANE and item.starts_at > timezone.now()
        and item.status == 'confirmed',
        'treatment_end_at': treatment_end.isoformat(), 'reserved_end_at': end.isoformat(),
        'buffer_minutes': item.calendar_buffer_minutes,
        'treatment_minutes': int(item.reserved_duration.total_seconds() // 60),
        'management_system': 'SimplyBook' if source_managed and not independent_mode() else 'Book',
        'credit_pending': hasattr(item, 'mobile_cancellation') and item.mobile_cancellation.completed_at is None,
    }


def _block(item, editable, *, admin):
    # SimplyBook note sync stores its source identifier after an invisible
    # separator. This is read-only provenance, NOT permission to change source.
    imported = item.simplybook_managed
    payload = _block_payload(item)
    revision = source_revision(item) if imported and admin and notes_enabled() else None
    if imported:
        payload['text'] = payload['text'].split('\u2063', 1)[0].strip()
    return payload | {
        'id': ACTION_ID_BASE + revision.pk if revision else item.pk,
        'record_id': item.pk,
        'revision': block_revision(item),
        'editable': bool(revision) if imported and not independent_mode() else editable and not (
            '[ALL]' in item.reason or '[SERVICE:' in item.reason),
        'source_editable': bool(revision) or (admin and imported and independent_mode()),
        'source_editability_reason': _block_editability_reason(item, admin=admin),
        'source_revision_available': bool(source_revision(item)) if imported and admin else False,
        'source_managed': imported,
        'management_system': 'SimplyBook' if imported and not independent_mode() else 'Book',
        'start_at': clinic_localtime(item.starts_at).isoformat(),
        'end_at': clinic_localtime(item.ends_at).isoformat(),
    }


def _appointments(providers):
    return Appointment.objects.filter(staff__in=providers).select_related(
        'customer', 'staff', 'service', 'mobile_cancellation',
    )


def _date(value):
    try:
        day = parse_date(str(value or ''))
    except ValueError:
        day = None
    if day is None or abs((day - clinic_localdate()).days) > 730:
        raise ValidationError('Datum außerhalb des zulässigen Bereichs.')
    return day


def _calendar(request, providers, *, admin):
    start = _date(request.GET.get('start'))
    count = int(request.GET.get('days', '1'))
    if count not in (1, 7):
        raise ValidationError('Ungültiger Zeitraum.')
    days = [start + timedelta(days=offset) for offset in range(count)]
    lower = _day_bounds(start)[0]
    upper = _day_bounds(days[-1])[1]
    working = Prefetch('working_hours', queryset=WorkingHour.objects.filter(active=True), to_attr='mobile_hours')
    staff = list(providers.prefetch_related(working))
    overrides = {
        (row.staff_id, row.date): row for row in
        DailyAvailabilityOverride.objects.filter(staff__in=providers, date__range=(start, days[-1]))
    }
    availability = []
    for day in days:
        for person in staff:
            override = overrides.get((person.pk, day))
            ranges = override.ranges() if override else [
                (row.start_time, row.end_time) for row in person.mobile_hours if row.weekday == day.weekday()
            ]
            availability.append({
                'date': day.isoformat(), 'staff_id': person.pk, 'override': bool(override),
                'ranges': [{'start': a.strftime('%H:%M'), 'end': b.strftime('%H:%M')} for a, b in ranges],
            })
    blocks = list(BlockedPeriod.objects.filter(staff__in=providers, starts_at__lt=upper, ends_at__gt=lower)
                  .select_related('simplybook_revision', 'staff'))
    editable = set(MobileStaffCommand.objects.filter(action='block', object_id__in=[row.pk for row in blocks])
                   .values_list('object_id', flat=True))
    appointments = list(_appointments(providers).filter(starts_at__lt=upper, ends_at__gt=lower).exclude(status='cancelled'))
    appointment_payloads = [_appointment(item) for item in appointments]
    block_payloads = [_block(item, admin or item.pk in editable, admin=admin) for item in blocks]
    requested = request.GET.get('diagnose', '')
    match = re.fullmatch(r'(appointment|block):([1-9]\d{0,17})', requested) if admin else None
    if match and not independent_mode():
        kind, ident = match.group(1), int(match.group(2))
        rows, payloads = (appointments, appointment_payloads) if kind == 'appointment' else (blocks, block_payloads)
        for item, payload in zip(rows, payloads):
            if item.pk == ident and (_managed_appointment(item) if kind == 'appointment' else item.simplybook_managed):
                payload['source_readback_diagnostic'] = _source_readback_diagnostic(kind, item)
                break
    return _private({
        'ok': True, 'availability': availability,
        'calendar_editability_contract': CALENDAR_EDITABILITY_CONTRACT,
        'calendar_actor_role': 'admin' if admin else 'doctor',
        'appointments': appointment_payloads, 'buffers': [],
        'blocks': block_payloads,
    })


def _catalog(providers):
    staff = providers.prefetch_related('working_hours', 'services')
    return _private({
        'ok': True,
        'providers': [{
            'id': item.pk, 'name': item.display_name, 'role': item.role,
            'source_managed': item.display_name.startswith('A+ Esthetic (SimplyBook #'),
            'working_hours_source_managed': source_staff(item) or item.display_name.startswith('A+ Esthetic (SimplyBook #'),
            'management_system': ('SimplyBook' if item.display_name.startswith('A+ Esthetic (SimplyBook #') else 'Book'),
            'services': [service.pk for service in item.services.all() if service.active],
            'working_hours': [
                {'weekday': row.weekday, 'start': row.start_time.strftime('%H:%M'), 'end': row.end_time.strftime('%H:%M')}
                for row in item.working_hours.all() if row.active
            ],
        } for item in staff],
        'services': [
            _service_payload(item) | {
                'source_managed': item.slug.startswith('simplybook-event-'),
                'management_system': 'SimplyBook' if item.slug.startswith('simplybook-event-') else 'Book',
            }
            for item in Service.objects.filter(
                staff_members__in=providers).distinct().order_by('sort_order', 'name')
        ],
    })


def _record_file(actor, providers, person, record_id):
    record = _records(actor, person, providers).filter(public_id=record_id).first()
    if not record or not record.stored_name:
        return _private({'ok': False, 'error': 'not_found'}, 404)
    path = _patient_path(record.stored_name)
    if not path.is_file():
        return _private({'ok': False, 'error': 'not_found'}, 404)
    response = FileResponse(path.open('rb'), as_attachment=True, filename=record.original_name,
                            content_type='application/octet-stream')
    response['Cache-Control'] = 'private, no-store, max-age=0'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def _record_editable(actor, item):
    return item.kind=='note' and item.source=='mobile_staff' and (actor['role']=='admin' or item.metadata.get('actor_id')==actor['id'])


def _record_revision(item):
    return hashlib.sha256(json.dumps([item.title,item.note,len(item.metadata.get('native_revisions',[]))],ensure_ascii=False).encode()).hexdigest()


def _read(request, actor, providers, action, ident, record_id):
    if action == 'calendar':
        return _calendar(request, providers, admin=actor['role'] == 'admin')
    if action == 'catalog':
        return _catalog(providers)
    items = _appointments(providers)
    if action == 'overview':
        today, tomorrow = _day_bounds(clinic_localdate())
        active = items.exclude(status='cancelled')
        daily = active.filter(starts_at__gte=today, starts_at__lt=tomorrow)
        upcoming = active.filter(starts_at__gte=timezone.now())
        counts = dict(daily.values('staff_id').annotate(total=Count('pk')).values_list('staff_id','total'))
        return _private({'ok': True, 'today': daily.count(), 'upcoming_count': upcoming.count(),
                         'patient_count': _people(actor, providers).count(), 'provider_count': providers.count(),
                         'provider_today': [{'id': p.pk, 'name': p.display_name, 'count': counts.get(p.pk,0)} for p in providers],
                         **({'intake_review_count': OfficeIntakeForm.objects.filter(status='review').count()} if actor['role']=='admin' else {}),
                         'upcoming': [_appointment(row) for row in upcoming.order_by('starts_at')[:12]]})
    query = request.GET.get('q', '').strip()[:100]
    page = min(10000, max(1, int(request.GET.get('page', '1'))))
    offset = (page - 1) * 30
    if action == 'appointments':
        for term in query.split():
            items = items.filter(Q(customer__first_name__icontains=term) |
                                 Q(customer__last_name__icontains=term) | Q(service__name__icontains=term))
        rows = list(items.order_by('-starts_at', '-pk')[offset:offset+31])
        return _private({'ok': True, 'items': [_appointment(item) for item in rows[:30]], 'has_more': len(rows) > 30})
    people = _people(actor, providers)
    if action == 'patients':
        for term in query.split():
            people = people.filter(Q(first_name__icontains=term) | Q(last_name__icontains=term) |
                                   Q(email__icontains=term) | Q(phone__icontains=term) |
                                   Q(contact_email_override__icontains=term) | Q(contact_phone_override__icontains=term))
        rows = list(people.order_by('last_name', 'first_name', 'pk')[offset:offset+31])
        return _private({'ok': True, 'items': [_person(row) for row in rows[:30]], 'has_more': len(rows) > 30})
    person = people.filter(pk=ident).first()
    if not person:
        return _private({'ok': False, 'error': 'not_found'}, 404)
    if action == 'patient-contact':
        return _private({'ok': True, 'patient': _contact(person)})
    if action == 'visit':
        if actor['role'] != 'admin':
            return _private({'ok': False, 'error': 'admin_required'}, 403)
        visit = items.filter(customer=person, public_id=record_id).first()
        if not visit:
            return _private({'ok': False, 'error': 'not_found'}, 404)
        return _private({'ok': True, 'visit': _appointment(visit) | {'public_id': str(visit.public_id)}})
    if action == 'record':
        return _record_file(actor, providers, person, record_id)
    return _private({
        'ok': True, 'patient': _person(person) | ({'first_name': person.first_name, 'last_name': person.last_name,
                                     'date_of_birth': person.date_of_birth.isoformat() if person.date_of_birth else None}
                                    if actor['role'] == 'admin' else {}),
        'records': [{
            'id': str(item.public_id), 'title': item.title, 'note': item.note,
            'date': item.created_at.isoformat(), 'has_file': item.has_file, 'filename': item.original_name,
            'kind': item.kind, 'mime_type': item.mime_type, 'source': item.source,
            'editable':_record_editable(actor,item),'revision':_record_revision(item) if _record_editable(actor,item) else '',
        } for item in _records(actor, person, providers).order_by('-created_at', '-pk')[offset:offset+31]][:30],
        'has_more': _records(actor, person, providers).count() > offset+30,
        'appointments': [_appointment(row) | {'public_id': str(row.public_id)} for row in items.filter(customer=person).order_by('-starts_at')[:20]],
    })

def _forms(request, actor, action, ident):
    if actor['role'] != 'admin':
        return _private({'ok': False, 'error': 'admin_required'}, 403)
    forms = OfficeIntakeForm.objects.select_related('customer','record')
    if request.method == 'GET' and action == 'forms':
        query = request.GET.get('q','').strip()[:100]
        status = request.GET.get('status','')
        for term in query.split():
            forms = forms.filter(Q(payload__identity__first_name__icontains=term) |
                                 Q(payload__identity__last_name__icontains=term) |
                                 Q(payload__identity__email__icontains=term) |
                                 Q(payload__identity__phone__icontains=term))
        if status:
            if status not in {'linked','review'}: raise ValueError('Invalid status')
            forms = forms.filter(status=status)
        for field, lookup in [('from','submitted_at__date__gte'),('to','submitted_at__date__lte')]:
            if request.GET.get(field):
                day = parse_date(request.GET[field])
                if day is None: raise ValueError('Invalid date')
                forms = forms.filter(**{lookup:day})
        page = max(1,min(10000,int(request.GET.get('page','1'))))
        rows = list(forms.defer('signature_png').order_by('-submitted_at','-pk')[(page-1)*30:page*30+1])
        def item(f):
            identity=f.payload.get('identity') or {}
            return {'id':f.pk,'name':' '.join(str(identity.get(k,'')) for k in ('first_name','last_name')).strip(),
                    'email':identity.get('email',''),'created_at':f.submitted_at.isoformat(),'status':f.status}
        return _private({'ok':True,'items':[item(f) for f in rows[:30]],'has_more':len(rows)>30})
    if request.method == 'GET' and action in {'form','form-pdf'}:
        form = forms.filter(pk=ident).first()
        if not form: return _private({'ok':False,'error':'not_found'},404)
        if action == 'form-pdf':
            try:
                raw = build_intake_pdf(form)
            except (ValueError, OSError):
                return _private({'ok':False,'error':'form_pdf_unavailable'},422)
            result = HttpResponse(raw,content_type='application/pdf')
            result['Cache-Control']='private, no-store, max-age=0'
            result['Content-Disposition']='attachment; filename="aufnahmebogen.pdf"'
            return result
        return _private({'ok':True,'submission':{'id':form.pk,'identity':form.payload.get('identity',{}),
            'answers':form.payload.get('answers',{}),'consent_text':form.payload.get('consent_text',''),
            'signature_png':form.signature_png,'created_at':form.submitted_at.isoformat(),'status':form.status,
            'book_customer_id':form.customer_id,'book_record_id':str(form.record.public_id) if form.record_id else ''}})
    if request.method == 'POST' and action == 'form-link':
        if len(request.body)>8000: raise ValueError('Invalid form')
        data=json.loads(request.body)
        if not isinstance(data,dict) or data.get('confirmed_same_patient') is not True:
            return _private({'ok':False,'error':'identity_verification_required'},409)
        if not forms.filter(pk=ident).exists() or not Customer.objects.filter(pk=int(data.get('customer_id',0))).exists():
            return _private({'ok':False,'error':'not_found'},404)
        # Retain the verified external reviewer in the same private audit
        # identity used by Book SSO; never grant this shadow login privileges.
        reviewer,created=get_user_model().objects.get_or_create(username=f"aplus_app_admin_{int(actor['id'])}")
        if created:
            reviewer.set_unusable_password();reviewer.save(update_fields=['password'])
        try:
            form=confirm_form_link(ident,int(data['customer_id']),reviewer)
        except ValueError as exc:
            return _private({'ok':False,'error':'identity_review_conflict','message':str(exc)},409)
        return _private({'ok':True,'customer_id':form.customer_id,'status':form.status})
    return _private({'ok':False,'error':'method_not_allowed'},405)


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def workspace(request, action, ident=None, record_id=None):
    actor, status = _verify(request)
    if not actor:
        return _private({'ok': False, 'error': 'staff_access_unavailable' if status == 503 else 'staff_required'}, status)
    providers = _providers(actor)
    if actor['role'] == 'doctor' and providers.count() != 1:
        return _private({'ok': False, 'error': 'doctor_not_configured'}, 403)
    try:
        if action in {'forms','form','form-pdf','form-link'}:
            return _forms(request,actor,action,ident)
        if action == 'identity-review':
            if actor['role'] != 'admin':
                return _private({'ok': False, 'error': 'admin_required'}, 403)
            if request.method == 'GET':
                rows = possible_duplicate_pairs(limit=150)
                def identity(person):
                    return _person(person) | {
                        'email': person.email, 'phone': person.phone,
                        'first_name': person.first_name, 'last_name': person.last_name,
                        'date_of_birth': person.date_of_birth.isoformat() if person.date_of_birth else None,
                    }
                return _private({'ok': True, 'items': [{
                    'left': identity(pair['left']), 'right': identity(pair['right']),
                    'reason': pair['reason'], 'fingerprint': pair['fingerprint'],
                } for pair in rows]})
            if len(request.body) > 8000:
                raise ValueError('Invalid review')
            data = json.loads(request.body)
            if not isinstance(data, dict):
                raise ValueError('Invalid review')
            try:
                review = process_decision(data, aesthetic_actor_id=int(actor['id']))
            except ValueError as exc:
                return _private({'ok': False, 'error': 'identity_review_conflict', 'message': str(exc)}, 409)
            return _private({'ok': True, 'id': review.pk})
        if request.method == 'POST' and action == 'patient-contact':
            return _save_contact(request, actor, ident)
        if request.method == 'GET' and action in {'calendar', 'catalog', 'overview', 'appointments', 'patients', 'patient', 'patient-contact', 'record', 'visit'}:
            return _read(request, actor, providers, action, ident, record_id)
        if request.method == 'POST' and action == 'appointment-reminder':
            return _manual_reminder(request, actor, providers)
        if request.method == 'POST' and action in {'appointment', 'block', 'availability', 'service', 'record-note', 'record-upload','record-edit'}:
            return _mutate(request, actor, providers, action)
    except (ValidationError, KeyError, TypeError, ValueError, OverflowError) as exc:
        message = ' '.join(exc.messages) if isinstance(exc, ValidationError) else 'Die Eingaben sind ungültig.'
        return _private({'ok': False, 'error': 'invalid_request', 'message': message}, 400)
    return _private({'ok': False, 'error': 'method_not_allowed'}, 405)


class CommandConflict(ValueError):
    pass


def _manual_reminder(request, actor, providers):
    """Persist a delivery attempt before the external call. Uncertain delivery is
    quarantined, never retried automatically or with another command key."""
    if len(request.body) > 1024:
        raise ValidationError('Ungültiger Auftrag.')
    data = json.loads(request.body)
    if not isinstance(data, dict) or set(data) != {'id', 'key'}:
        raise ValidationError('Ungültiger Auftrag.')
    ident, key = int(data['id']), UUID(str(data['key']))
    fingerprint = hashlib.sha256(json.dumps(['appointment-reminder', ident]).encode()).hexdigest()
    pending = 'appointment-reminder-pending'
    complete = 'appointment-reminder'
    with transaction.atomic():
        staff_id = _appointments(providers).filter(pk=ident).values_list('staff_id', flat=True).first()
        if not staff_id or not providers.filter(pk=staff_id).select_for_update().exists():
            return _private({'ok': False, 'error': 'not_found'}, 404)
        item = _appointments(providers).select_for_update(of=('self',)).filter(pk=ident, staff_id=staff_id).first()
        if not item:
            return _private({'ok': False, 'error': 'not_found'}, 404)
        receipt = MobileStaffCommand.objects.filter(actor_id=actor['id'], key=key).first()
        if receipt:
            if receipt.fingerprint != fingerprint:
                return _private({'ok': False, 'error': 'command_conflict'}, 409)
            if receipt.action == complete:
                return _private({'ok': True, 'id': ident, 'replayed': True})
            return _private({'ok': False, 'error': 'reminder_delivery_review_required'}, 409)
        if item.status not in {'new', 'confirmed'} or item.starts_at <= timezone.now():
            return _private({'ok': False, 'error': 'appointment_not_eligible'}, 409)
        if MobileStaffCommand.objects.filter(action=pending, object_id=ident).exists():
            return _private({'ok': False, 'error': 'reminder_delivery_review_required'}, 409)
        receipt, created = MobileStaffCommand.objects.get_or_create(
            actor_id=actor['id'], key=key,
            defaults={'fingerprint': fingerprint, 'action': pending, 'object_id': ident},
        )
        if not created:
            return _private({'ok': False, 'error': 'command_conflict'}, 409)
    # The durable receipt is committed before the relay. Reacquire the booking
    # lock so an intervening cancellation or edit cannot send an old reminder.
    with transaction.atomic():
        if not providers.filter(pk=staff_id).select_for_update().exists():
            return _private({'ok': False, 'error': 'reminder_delivery_review_required'}, 409)
        current = _appointments(providers).select_for_update(of=('self',)).filter(pk=ident, staff_id=staff_id).first()
        if not current or current.updated_at != item.updated_at or current.status not in {'new', 'confirmed'} or current.starts_at <= timezone.now():
            return _private({'ok': False, 'error': 'reminder_delivery_review_required'}, 409)
        try:
            reply = notify_manual_app_reminder(current)
        except Exception:
            return _private({'ok': False, 'error': 'reminder_delivery_review_required'}, 409)
        if not isinstance(reply, dict) or not reply.get('ok') or not reply.get('notifications'):
            return _private({'ok': False, 'error': 'reminder_delivery_review_required'}, 409)
        MobileStaffCommand.objects.filter(pk=receipt.pk, action=pending).update(action=complete)
    return _private({'ok': True, 'id': ident})


def _notify(callback, *args):
    try:
        callback(*args)
    except Exception:
        logger.exception('Mobile staff appointment notification failed: appointment=%s', args[0].pk)


def _slot(date, clock):
    day = _date(date)
    value = _time(clock)
    if value is None:
        raise ValidationError('Bitte eine Uhrzeit im 15-Minuten-Raster eingeben.')
    aware = clinic_wall_time(datetime.combine(day, value))
    if aware is None:
        raise ValidationError('Diese Uhrzeit ist wegen der Zeitumstellung nicht eindeutig.')
    return aware


def _check_schedule(staff, start, end):
    day = start.date()
    tz = CLINIC_TZ
    ranges, _ = effective_working_ranges(staff, day)
    if not any(timezone.make_aware(datetime.combine(day, a), tz) <= start
               and end <= timezone.make_aware(datetime.combine(day, b), tz) for a, b in ranges):
        raise CommandConflict('Die gewählte Zeit liegt außerhalb der Arbeitszeit.')
    if BlockedPeriod.objects.filter(staff=staff, starts_at__lt=end, ends_at__gt=start).exclude(
        reason__startswith='[NOTE]',
    ).exists():
        raise CommandConflict('Die gewählte Zeit ist gesperrt.')


def _save_appointment(data, actor, providers, previous_item, *, key):
    operation = data.get('operation')
    item = previous_item
    if operation not in {'create', 'update', 'cancel'} or bool(item) == (operation == 'create'):
        raise ValidationError('Ungültige Terminaktion.')
    if item:
        if item.status == 'cancelled':
            if operation == 'cancel':
                return item.pk
            raise CommandConflict('Der Termin ist bereits abgesagt.')
        revision = parse_datetime(str(data.get('revision') or ''))
        if revision != item.updated_at:
            raise CommandConflict('Der Termin wurde zwischenzeitlich geändert. Bitte neu laden.')
        if independent_mode() and operation == 'cancel':
            if _managed_appointment(item) and (actor['role'] != 'admin' or not source_editable(item)):
                raise CommandConflict('Dieser Termin kann nicht mehr abgesagt werden.')
            if not cancel_locked(item):
                raise CommandConflict('Nur offene oder bestätigte Termine können abgesagt werden.')
            return item.pk
        if pending_review_cancellable(item):
            if actor['role'] != 'admin' or operation != 'cancel':
                raise CommandConflict('Diese Buchungsanfrage kann nur durch Administratoren abgesagt werden.')
            previous = appointment_snapshot(item)
            try:
                cancel_pending_review_locked(item)
            except SOURCE_AVAILABILITY_ERRORS as exc:
                raise CommandConflict('SimplyBook konnte die Absage noch nicht sicher bestätigen. Bitte erneut prüfen.') from exc
            MobileStaffCancellation.objects.get_or_create(
                booking_public_id=item.public_id, defaults={'appointment': item},
            )
            transaction.on_commit(lambda: _notify(notify_admin_source_changed, item, previous))
            return item.pk
        if not independent_mode() and _pending_local_cancellable(item):
            if actor['role'] != 'admin':
                raise CommandConflict('Nur Administratoren können diese Buchungsanfrage absagen.')
            if operation != 'cancel':
                raise CommandConflict('Diese Buchungsanfrage kann abgesagt, aber noch nicht verschoben werden.')
            # The appointment row is locked by _mutate. The outbound worker
            # must claim it as sending before any remote booking write.
            previous = appointment_snapshot(item)
            item.status = 'cancelled'
            item.simplybook_sync_state = 'cancelled'
            item.save(update_fields=['status', 'simplybook_sync_state', 'updated_at'])
            MobileStaffCancellation.objects.get_or_create(
                booking_public_id=item.public_id, defaults={'appointment': item},
            )
            transaction.on_commit(lambda: _notify(notify_admin_source_changed, item, previous))
            return item.pk
        if _managed_appointment(item) and not independent_mode():
            if actor['role'] != 'admin' or not source_editable(item):
                raise CommandConflict('Dieser SimplyBook-Termin ist schreibgeschützt.')
            if operation == 'update' and (
                    int(data['staff_id']) != item.staff_id or int(data['service_id']) != item.service_id
                    or int(data['customer_id']) != item.customer_id or data.get('status') != item.status):
                raise CommandConflict('Die SimplyBook-Buchungsdaten können hier nicht geändert werden.')
            previous = appointment_snapshot(item)
            try:
                changed = change_locked(item, cancel=operation == 'cancel',
                                        starts_at=parse_clinic_wall_time(data.get('date'), data.get('start')) if operation == 'update' else None)
            except SOURCE_AVAILABILITY_ERRORS as exc:
                raise CommandConflict('SimplyBook konnte diese Änderung nicht bestätigen.') from exc
            if changed and operation == 'cancel':
                MobileStaffCancellation.objects.get_or_create(
                    booking_public_id=item.public_id, defaults={'appointment': item},
                )
            if changed and appointment_snapshot(item) != previous:
                transaction.on_commit(lambda: _notify(notify_admin_source_changed, item, previous))
            return item.pk if changed else None
    if item and independent_mode() and _managed_appointment(item):
        if actor['role'] != 'admin' or not source_editable(item):
            raise CommandConflict('Dieser Termin kann nicht mehr geändert werden.')
    if operation == 'cancel':
        previous = appointment_snapshot(item)
        item.status = 'cancelled'
        item.save(update_fields=['status', 'updated_at'])
        MobileStaffCancellation.objects.get_or_create(
            booking_public_id=item.public_id, defaults={'appointment': item},
        )
        # Package reconciliation retains its existing customer notification.
        transaction.on_commit(lambda: _notify(notify_admin_source_changed, item, previous))
        return item.pk

    staff = providers.filter(pk=int(data['staff_id'])).first()
    customer = _people(actor, providers).filter(pk=int(data['customer_id'])).first()
    service = Service.objects.filter(pk=int(data['service_id']), staff_members=staff).first() if staff else None
    if not staff or not customer or not service:
        raise ValidationError('Patient, Behandlung oder Behandler ist nicht verfügbar.')
    if staff.display_name.startswith('A+ Esthetic (SimplyBook #') or service.slug.startswith('simplybook-event-'):
        raise CommandConflict('Dieser Behandler oder diese Behandlung stammt aus SimplyBook. Bitte Reservierungen dort verwalten.')
    start = parse_clinic_wall_time(_date(data.get('date')), data.get('start'))
    if not valid_appointment_start(staff, start, item):
        raise ValidationError('Ungültiger Terminbeginn.')
    previous = appointment_snapshot(item) if item else None
    schedule_changed = not item or item.starts_at != start or item.service_id != service.pk or item.staff_id != staff.pk
    duration = item.reservation_for(service) if item else service.reserved_duration
    end = add_elapsed(start, duration) if schedule_changed else item.ends_at
    if item and item.customer_id != customer.pk:
        raise CommandConflict('Der Patient eines bestehenden Termins kann hier nicht geändert werden.')
    defer_source = bool(not independent_mode() and not item and actor['role'] == 'admin' and integrated(service, staff)
                        and os.getenv('MOBILE_ADMIN_DEFER_SOURCE_CHECK') == '1')
    if schedule_changed or (item and item.status not in ('new', 'confirmed') and data.get('status') in ('new', 'confirmed')):
        if item and item.service_id != service.pk:
            raise CommandConflict('Eine Änderung der Behandlung erfordert die Prüfung des Behandlungspakets.')
        if not service.active or not service.bookable:
            raise CommandConflict('Die Behandlung ist derzeit nicht buchbar.')
        if independent_mode() or item or not integrated(service, staff) or defer_source:
            _check_schedule(staff, start, end)
        if defer_source and start <= timezone.now():
            raise ValidationError('Bitte eine zukünftige Uhrzeit auswählen.')

    if not item:
        item = Appointment(
            customer=customer, source='admin', marketing_opt_in=False,
            returning_customer=Appointment.objects.filter(customer=customer).exists(),
            treatment_minutes_at_booking=service.duration_minutes,
            status='new' if actor['role'] == 'doctor' and service.requires_confirmation else 'confirmed',
        )
    status = data.get('status') if previous else item.status
    if status not in {'new', 'confirmed', 'completed', 'no_show'}:
        raise ValidationError('Ungültiger Terminstatus.')
    item.staff = staff
    item.service = service
    item.starts_at = start
    item.ends_at = end
    item.status = status
    if 'notes' in data:
        item.notes_customer = str(data['notes']).strip()[:3000]
    if not previous:
        prepare_staff_booking(item, request_key=f'mobile-staff-{actor["id"]}-{key}', defer_source_check=defer_source)
    if schedule_changed:
        for field in ('reminder_24h_sent_at', 'reminder_1h_sent_at', 'reminder_1h_admin_email_sent_at',
                      'reminder_1h_admin_push_sent_at'):
            setattr(item, field, None)
    try:
        item.full_clean()
    except ValidationError as exc:
        raise CommandConflict(' '.join(exc.messages)) from exc
    item.save()
    if previous:
        transaction.on_commit(lambda: _notify(notify_admin_changed, item, previous))
    elif item.simplybook_sync_state == 'queued':
        if defer_source:
            StaffBookingAlert.objects.get_or_create(appointment=item)
        else:
            transaction.on_commit(lambda: _notify(notify_admin_pending_created, item))
    elif not item.simplybook_sync_state:
        if actor['role'] == 'admin':
            transaction.on_commit(lambda: _notify(send_customer_booking_email, item))
        transaction.on_commit(lambda: _notify(notify_admin_created, item))
    return item.pk


def _save_block(data, providers, *, admin):
    staff = providers.filter(pk=int(data['staff_id'])).first()
    if not staff:
        raise ValidationError('Ungültiger Behandler.')
    if staff.display_name.startswith('A+ Esthetic (SimplyBook #'):
        raise CommandConflict('Dieser Kalender wird aus SimplyBook synchronisiert. Bitte Sperrzeiten direkt dort verwalten.')
    operation = data.get('operation')
    if operation not in {'create', 'update', 'delete'}:
        raise ValidationError('Ungültige Kalenderaktion.')
    item = None
    if operation != 'create':
        item = BlockedPeriod.objects.select_for_update().filter(pk=int(data['id']), staff=staff).first()
        if item and data.get('revision') and data['revision'] != block_revision(item):
            raise CommandConflict('Die Sperrzeit wurde zwischenzeitlich geändert. Bitte den Kalender neu laden.')
        if item and item.simplybook_managed and (not independent_mode() or not admin):
            raise CommandConflict('Dieser Kalendereintrag wird über SimplyBook synchronisiert. Bitte direkt in SimplyBook ändern.')
        if (not item or '[ALL]' in item.reason or '[SERVICE:' in item.reason
                or (not admin and not MobileStaffCommand.objects.filter(action='block',object_id=item.pk).exists())):
            raise CommandConflict('Dieser Eintrag wird in der Book-Verwaltung verwaltet. Bitte dort ändern.')
        if operation == 'delete':
            ident = item.pk
            item.delete()
            return ident
    day = _date(data.get('date')).isoformat()
    start = parse_clinic_wall_time(day, data.get('start'))
    end = parse_clinic_wall_time(day, data.get('end'))
    if not valid_period_time(start) or not valid_period_time(end):
        raise ValidationError('Bitte Datum und Uhrzeit der Sperrzeit oder Notiz prüfen.')
    text = str(data.get('text') or '').strip()[:120]
    is_note = data.get('kind') == 'note'
    if start >= end or (is_note and not text):
        raise ValidationError('Bitte Zeitraum und Text prüfen.')
    if data.get('kind') not in ('block','note') or '\u2063' in text:
        raise ValidationError('Bitte Art und Text des Eintrags prüfen.')
    if not is_note:
        conflict = period_conflict([staff.pk], start, end)
        if conflict:
            raise CommandConflict(conflict)
    prefix = '[NOTE][STAFF]' if is_note else '[BLOCKNOTE][STAFF]'
    reason = f'{prefix} {text or "Gesperrt"}'
    if not item:
        # Provider lock serializes even old clients retrying with a new UUID.
        same = BlockedPeriod.objects.filter(staff=staff, starts_at=start, ends_at=end, reason=reason)
        if not admin:
            same = same.filter(pk__in=MobileStaffCommand.objects.filter(action='block').values('object_id'))
        existing = same.first()
        if existing:
            return existing.pk
        item = BlockedPeriod(staff=staff)
    elif item.simplybook_managed:
        marker = item.reason[item.reason.index('\u2063'):]
        reason = reason[:160-len(marker)] + marker
    item.starts_at, item.ends_at, item.reason = start, end, reason
    item.full_clean()
    item.save()
    return item.pk


def _save_source_block(data, actor, member, key, fingerprint):
    if actor['role'] != 'admin':
        return _private({'ok': False, 'error': 'admin_required'}, 403)

    def check_replay():
        receipt = MobileStaffCommand.objects.filter(actor_id=actor['id'], key=key).first()
        if receipt:
            if receipt.fingerprint != fingerprint or receipt.action != 'simplybook-block':
                raise CalendarSourceConflict('Dieser Auftrag wurde bereits mit anderen Eingaben verwendet.')
            return None, receipt.object_id
        return None

    def save_receipt(result):
        MobileStaffCommand.objects.create(actor_id=actor['id'], key=key, fingerprint=fingerprint,
                                          action='simplybook-block', object_id=result[1])

    operation = data.get('operation')
    start = end = None
    if operation in {'create', 'update'}:
        start = _slot(data.get('date'), data.get('start'))
        end = _slot(data.get('date'), data.get('end'))
        if data.get('kind') not in {'note', 'block'}:
            raise ValidationError('Ungültiger Kalendereintrag.')
    try:
        _block_id, result = mutate_note(
            member.pk, operation, revision_id=int(data.get('id') or 0) - ACTION_ID_BASE,
            start=start, end=end, text=str(data.get('text') or ''), blocked=data.get('kind') == 'block',
            check_replay=check_replay, save_receipt=save_receipt,
        )
    except CalendarSourceConflict as exc:
        return _private({'ok': False, 'error': 'source_calendar_conflict', 'message': str(exc)}, 409)
    return _private({'ok': True, 'id': result, 'source_confirmed': True})


def _save_hours(data, providers):
    staff = providers.filter(pk=int(data['staff_id'])).first()
    if not staff or data.get('operation') not in {'daily', 'weekly', 'reset'}:
        raise ValidationError('Ungültige Verfügbarkeit.')
    if source_staff(staff) or staff.display_name.startswith('A+ Esthetic (SimplyBook #'):
        raise CommandConflict('Diese Arbeitszeiten werden aus SimplyBook synchronisiert. Bitte direkt in SimplyBook ändern.')
    date = _date(data.get('date'))
    post = {**data, 'closed': 'on' if data.get('closed') is True else '', 'action': data['operation']}
    if data['operation'] == 'weekly':
        _save_weekly(staff, date.weekday(), post)
    else:
        _save_availability(staff, date, post)
    return staff.pk


def _save_service(data, actor):
    if actor['role'] != 'admin':
        raise PermissionError
    item = Service.objects.select_for_update().filter(pk=int(data['id'])).first()
    if not item:
        raise ValidationError('Behandlung nicht gefunden.')
    if item.slug.startswith('simplybook-event-'):
        raise CommandConflict('Diese Behandlung wird aus SimplyBook synchronisiert. Bitte direkt in SimplyBook ändern.')
    for field in ('name', 'description', 'price_label'):
        if field in data:
            setattr(item, field, str(data[field]).strip())
    for field in ('active', 'bookable', 'requires_confirmation'):
        if field in data and isinstance(data[field], bool):
            setattr(item, field, data[field])
    if 'duration_minutes' in data:
        item.duration_minutes = int(data['duration_minutes'])
    if not 1 <= item.duration_minutes <= 720:
        raise ValidationError('Ungültige Dauer.')
    item.full_clean()
    item.save()
    return item.pk


def _mutate(request, actor, providers, action):
    try:
        if len(request.body) > (8 * 1024 * 1024 + 24000 if action == 'record-upload' else 24000):
            raise ValueError
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError
        key = UUID(str(data.pop('key', '')))
        fingerprint = hashlib.sha256(json.dumps([action, data], sort_keys=True).encode()).hexdigest()
    except (TypeError, ValueError):
        raise ValidationError('Ungültiger Auftrag.')
    if action == 'block' and notes_enabled():
        member = providers.filter(pk=int(data.get('staff_id') or 0)).first()
        if member and source_staff(member) and (
                data.get('operation') == 'create' or int(data.get('id') or 0) >= ACTION_ID_BASE):
            return _save_source_block(data, actor, member, key, fingerprint)
    try:
        with transaction.atomic():
            # Take provider locks in a stable order before touching appointments. Public
            # booking also locks the provider before checking its slot.
            lock_ids = []
            if 'staff_id' in data:
                lock_ids.append(int(data['staff_id']))
            ident = data.get('id')
            if action == 'appointment' and ident:
                original_staff = _appointments(providers).filter(pk=int(ident)).values_list('staff_id', flat=True).first()
                if not original_staff:
                    return _private({'ok': False, 'error': 'not_found'}, 404)
                lock_ids.append(original_staff)
            if set(lock_ids) != set(providers.filter(pk__in=lock_ids).order_by('pk').select_for_update().values_list('pk', flat=True)):
                return _private({'ok': False, 'error': 'not_found'}, 404)
            receipt, created = MobileStaffCommand.objects.get_or_create(
                actor_id=actor['id'], key=key, defaults={'fingerprint': fingerprint, 'action': action},
            )
            if not created:
                if receipt.fingerprint != fingerprint:
                    raise CommandConflict('Dieser Auftrag wurde bereits mit anderen Eingaben verwendet.')
                result = {'ok': True, 'id': receipt.object_id, 'replayed': True}
                if action == 'appointment' and data.get('operation') == 'create':
                    current = Appointment.objects.filter(pk=receipt.object_id).first()
                    result['external_confirmation_pending'] = bool(
                        current and not independent_mode() and current.simplybook_sync_state in {'queued','sending','review','blocked'})
                return _private(result)
            if action == 'appointment':
                item = _appointments(providers).select_for_update(of=('self',)).filter(pk=int(ident)).first() if ident else None
                if ident and (not item or item.staff_id not in lock_ids):
                    raise CommandConflict('Der Termin wurde zwischenzeitlich geändert. Bitte neu laden.')
                result = _save_appointment(data, actor, providers, item, key=key)
                if result is None:
                    receipt.delete()
                    return _private({'ok': False, 'error': 'source_review_required',
                                     'message': 'SimplyBook-Status muss geprüft werden.'}, 409)
            elif action == 'block':
                result = _save_block(data, providers, admin=actor['role']=='admin')
            elif action == 'availability':
                result = _save_hours(data, providers)
            elif action == 'service':
                result = _save_service(data, actor)
            else:
                person = _people(actor, providers).filter(pk=int(data['customer_id'])).first()
                if not person:
                    raise PermissionError
                if action == 'record-upload':
                    # Only the explicitly selected patient's authorized timeline.
                    filename = str(data.get('filename') or '').strip()
                    if not filename.lower().endswith(('.pdf','.jpg','.jpeg','.png')) or len(filename) > 200 or '/' in filename or '\\' in filename:
                        raise ValidationError('Nur PDF-, JPEG- und PNG-Dateien sind zulässig.')
                    try:
                        content = base64.b64decode(str(data.get('base64') or ''), validate=True)
                    except (ValueError, binascii.Error):
                        raise ValidationError('Ungültige Datei.')
                    if not 0 < len(content) <= 6 * 1024 * 1024:
                        raise ValidationError('Datei darf maximal 6 MB groß sein.')
                    if filename.lower().endswith('.pdf'):
                        if not content.startswith(b'%PDF-'):raise ValidationError('Ungültige PDF-Datei.')
                        mime='application/pdf'
                    else:
                        from PIL import Image
                        try:
                            with Image.open(BytesIO(content)) as image:
                                expected='PNG' if filename.lower().endswith('.png') else 'JPEG'
                                if image.format!=expected or max(image.size)>6000:raise ValueError('Invalid photo')
                                image.verify()
                        except (ValueError,OSError,SyntaxError,Image.DecompressionBombError):
                            raise ValidationError('Ungültige Bilddatei.')
                        mime='image/png' if expected=='PNG' else 'image/jpeg'
                    appointment = _appointments(providers).filter(customer=person).order_by('-starts_at').first() if actor['role'] == 'doctor' else None
                    try:
                        uploaded = save_patient_upload(user=None, customer=person,
                            files=[SimpleUploadedFile(filename, content, content_type=mime)],
                            kind='document', appointment=appointment, shared=False, source='mobile_staff')[0]
                    except PatientUploadError:
                        raise ValidationError('Datei konnte nicht gespeichert werden.')
                    uploaded.metadata = {**uploaded.metadata, 'actor_id': actor['id']}
                    uploaded.save(update_fields=['metadata'])
                    receipt.object_id = uploaded.pk
                    receipt.save(update_fields=['object_id'])
                    return _private({'ok': True, 'id': uploaded.pk})
                if action=='record-edit':
                    # Doctor record scoping may join a nullable appointment;
                    # PostgreSQL can lock only the actual PatientRecord row.
                    item=_records(actor,person,providers).select_for_update(of=('self',)).filter(public_id=UUID(str(data['record_id']))).first()
                    if not item or not _record_editable(actor,item):raise PermissionError
                    if data.get('revision')!=_record_revision(item):
                        raise CommandConflict('Akteneintrag wurde zwischenzeitlich geändert.')
                    title=str(data.get('title') or '').strip();note=str(data.get('note') or '').strip()
                    if not title or not note or len(title)>180 or len(note)>6000:
                        raise ValidationError('Bitte Titel und Notiz prüfen.')
                    prior=list(item.metadata.get('native_revisions',[]))
                    if len(prior)>=100:raise CommandConflict('Bitte ergänzende Notiz statt weiterer Korrektur anlegen.')
                    prior.append({'title':item.title,'note':item.note,'actor_id':actor['id'],'changed_at':timezone.now().isoformat()})
                    item.title,item.note=title,note
                    item.metadata={**item.metadata,'native_revisions':prior}
                    item.save(update_fields=['title','note','metadata'])
                    receipt.object_id=item.pk;receipt.save(update_fields=['object_id'])
                    return _private({'ok':True,'id':item.pk})
                note = str(data.get('note') or '').strip()
                title = str(data.get('title') or '').strip()
                if not note or len(note) > 6000 or not title or len(title) > 180:
                    raise ValidationError('Bitte Titel und Notiz prüfen.')
                item = PatientRecord.objects.create(
                    customer=person, kind='note', title=title, note=note, source='mobile_staff',
                    metadata={'actor_id': actor['id'], 'shared_with_customer': False},
                    appointment=_appointments(providers).filter(customer=person).order_by('-starts_at').first()
                    if actor['role'] == 'doctor' else None,
                )
                result = item.pk
            receipt.object_id = result
            receipt.save(update_fields=['object_id'])
    except CommandConflict as exc:
        return _private({'ok': False, 'error': 'conflict', 'message': str(exc)}, 409)
    except PermissionError:
        return _private({'ok': False, 'error': 'admin_required'}, 403)
    except KeyError as exc:
        raise ValidationError('Erforderliche Eingaben fehlen.') from exc
    if action == 'appointment' and data.get('operation') == 'create':
        state = Appointment.objects.values_list('simplybook_sync_state', flat=True).get(pk=result)
        return _private({'ok': True, 'id': result, 'external_confirmation_pending': state == 'queued'})
    return _private({'ok': True, 'id': result})
