import json
import logging
from datetime import UTC
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings
from django.utils import timezone

from .clinical_time import clinic_localtime
from .emails import send_appointment_event_emails, send_admin_appointment_event_email


logger = logging.getLogger(__name__)
DEFAULT_RELAY_URL = "https://esthetic.smarbiz.sbs/api/mobile/internal/booking-notifications/"
DEFAULT_REFERRAL_URL = "https://esthetic.smarbiz.sbs/api/mobile/internal/referral-booking/"


def _sync_token():
    direct = str(getattr(settings, "PATIENT_SYNC_TOKEN", "") or "").strip()
    if direct:
        return direct
    token_file = Path(getattr(settings, "PATIENT_SYNC_TOKEN_FILE", "/etc/aesthetic-patient-sync.token"))
    try:
        return token_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def _post_internal(url, payload):
    token = _sync_token()
    if not token:
        return {"ok": False, "error": "sync_token_missing"}
    request = Request(
        url,
        method="POST",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "X-Aesthetic-Patient-Sync": token,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Aesthetic-Booking-Bridge/1.0",
        },
    )
    try:
        with urlopen(request, timeout=8) as response:
            result = json.loads(response.read().decode("utf-8"))
            return result if isinstance(result, dict) else {"ok": False}
    except HTTPError as exc:
        try:
            result = json.loads(exc.read().decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            result = {}
        logger.warning("A+ internal relay HTTP %s: %s", exc.code, result or exc.reason)
        return result if isinstance(result, dict) and result else {"ok": False, "error": f"http_{exc.code}"}
    except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        logger.warning("A+ internal relay unavailable: %s", exc)
        return {"ok": False, "error": "relay_unavailable"}


def appointment_snapshot(appointment):
    return {
        "status": appointment.status,
        "starts_at": appointment.starts_at.astimezone(UTC).isoformat() if appointment.starts_at else "",
        "service_id": appointment.service_id,
        "staff_id": appointment.staff_id,
        "customer_id": appointment.customer_id,
    }


def _local_start(appointment):
    return clinic_localtime(appointment.starts_at)


def _push(appointment, *, target, event, title, body):
    url = str(getattr(settings, "AESTHETIC_BOOKING_NOTIFICATION_URL", DEFAULT_RELAY_URL) or DEFAULT_RELAY_URL)
    return _post_internal(url, {
        "target": target,
        "staff_name": appointment.staff.display_name if target == "doctor" else "",
        "event": event,
        "title": title,
        "body": body,
        "customer_email": appointment.customer.email,
        "booking_public_id": str(appointment.public_id),
        "status": appointment.status,
        "starts_at": appointment.starts_at.isoformat(),
        "source": appointment.source,
    })


def _referral_booking(appointment):
    url = str(getattr(settings, "AESTHETIC_REFERRAL_BOOKING_URL", DEFAULT_REFERRAL_URL) or DEFAULT_REFERRAL_URL)
    return _post_internal(url, {
        "customer_email": appointment.customer.email,
        "booking_public_id": str(appointment.public_id),
    })


def _notify_doctor(appointment, *, event, title, body):
    """Only the clinician assigned to this booking can receive its notification."""
    if appointment.staff.display_name.strip().casefold() != 'qamar hameed':
        return {"ok": True, "skipped": "different_doctor"}
    return _push(appointment, target="doctor", event=event, title=title, body=body)


def notify_booking_created(appointment):
    local = _local_start(appointment)
    customer = _push(
        appointment, target="customer", event="booking_created", title="Termin gebucht",
        body=f"Ihr Termin für {appointment.service.name} am {local:%d.%m.%Y} um {local:%H:%M} wurde gespeichert.",
    )
    admin = _push(
        appointment, target="admin", event="booking_created", title="Neue Buchung",
        body=f"{appointment.customer.full_name} · {appointment.service.name} · {local:%d.%m.%Y %H:%M} · {appointment.staff.display_name}",
    )
    doctor = _notify_doctor(
        appointment, event="booking_created", title="Neuer Termin",
        body=f"{appointment.customer.full_name} · {appointment.service.name} · {local:%d.%m.%Y %H:%M}",
    )
    return {"customer": customer, "admin": admin, "doctor": doctor, "referral": _referral_booking(appointment)}


def notify_customer_cancelled(appointment):
    local = _local_start(appointment)
    customer = _push(
        appointment, target="customer", event="customer_cancelled", title="Termin storniert",
        body=f"Ihr Termin für {appointment.service.name} am {local:%d.%m.%Y} um {local:%H:%M} wurde storniert.",
    )
    admin = _push(
        appointment, target="admin", event="customer_cancelled", title="Termin storniert",
        body=f"{appointment.customer.full_name} hat den Termin {appointment.service.name} am {local:%d.%m.%Y um %H:%M} storniert.",
    )
    send_appointment_event_emails(appointment, "cancelled", include_admin=True)
    doctor = _notify_doctor(
        appointment, event="booking_cancelled", title="Termin storniert",
        body=f"{appointment.customer.full_name} · {local:%d.%m.%Y %H:%M}",
    )
    return {"customer": customer, "admin": admin, "doctor": doctor}


def notify_customer_rescheduled(appointment):
    local = _local_start(appointment)
    customer = _push(
        appointment, target="customer", event="customer_rescheduled", title="Termin geändert",
        body=f"Ihr Termin ist jetzt am {local:%d.%m.%Y} um {local:%H:%M}.",
    )
    admin = _push(
        appointment, target="admin", event="customer_rescheduled", title="Termin geändert",
        body=f"{appointment.customer.full_name} · {appointment.service.name} · neu {local:%d.%m.%Y um %H:%M}.",
    )
    send_appointment_event_emails(appointment, "changed", include_admin=True)
    doctor = _notify_doctor(
        appointment, event="booking_rescheduled", title="Termin verschoben",
        body=f"{appointment.customer.full_name} · {local:%d.%m.%Y %H:%M}",
    )
    return {"customer": customer, "admin": admin, "doctor": doctor}


def _notify_admin_action(appointment, *, event, title, email_event):
    # Keep the system lock-screen alert free of patient names and treatments.
    local = _local_start(appointment)
    result = _push(
        appointment, target="admin", event=event, title=title,
        body=f"Termin am {local:%d.%m.%Y} um {local:%H:%M}. Details in der App.",
    )
    try:
        send_admin_appointment_event_email(appointment, email_event)
    except Exception:
        logger.exception("Admin-Termin-E-Mail konnte nicht versendet werden: %s", email_event)
    return result


def notify_admin_source_changed(appointment, previous):
    """Confirmed remote write: alert administrators without duplicating vendor customer mail."""
    if appointment_snapshot(appointment) == previous:
        return {"ok": True, "skipped": "unchanged"}
    cancelled = appointment.status == "cancelled"
    return _notify_admin_action(
        appointment,
        event="admin_status_changed" if cancelled else "admin_rescheduled",
        title="Termin abgesagt" if cancelled else "Termin geändert",
        email_event="cancelled" if cancelled else "changed",
    )


def notify_admin_pending_created(appointment):
    return _notify_admin_action(appointment, event='admin_created', title='Neue Terminanfrage', email_event='created')


def notify_admin_sync_review(appointment):
    return _notify_admin_action(appointment, event='admin_status_changed', title='SimplyBook-Abgleich prüfen', email_event='status_changed')


def notify_admin_confirmed(appointment):
    return _notify_admin_action(appointment, event='admin_status_changed', title='Termin bestätigt', email_event='status_changed')


def notify_admin_created(appointment, *, include_admin=True):
    local = _local_start(appointment)
    result = _push(
        appointment, target="customer", event="admin_created", title="Neuer Termin",
        body=f"Für Sie wurde ein Termin für {appointment.service.name} am {local:%d.%m.%Y} um {local:%H:%M} eingetragen.",
    )
    if include_admin:
        _notify_admin_action(appointment, event="admin_created", title="Neuer Termin", email_event="created")
    _referral_booking(appointment)
    _notify_doctor(
        appointment, event="booking_created", title="Neuer Termin",
        body=f"{appointment.customer.full_name} · {local:%d.%m.%Y %H:%M}",
    )
    return result


def notify_admin_changed(appointment, previous, *, include_admin=True):
    current = appointment_snapshot(appointment)
    if current == previous:
        return {"ok": True, "skipped": "unchanged"}
    local = _local_start(appointment)
    status_changed = previous.get("status") != appointment.status
    event = "admin_status_changed" if status_changed else "admin_rescheduled"
    title = {
        "new": "Termin aktualisiert", "confirmed": "Termin bestätigt",
        "cancelled": "Termin abgesagt", "completed": "Termin abgeschlossen",
        "no_show": "Terminstatus aktualisiert",
    }.get(appointment.status, "Termin aktualisiert")
    if not status_changed:
        title = "Termin geändert"
    result = _push(
        appointment, target="customer", event=event, title=title,
        body=f"{appointment.service.name} · {local:%d.%m.%Y} um {local:%H:%M} · Status: {appointment.get_status_display()}.",
    )
    if appointment.status == "cancelled":
        send_appointment_event_emails(appointment, "cancelled", include_admin=False)
    elif (
        previous.get("starts_at") != current.get("starts_at")
        or previous.get("staff_id") != current.get("staff_id")
        or previous.get("service_id") != current.get("service_id")
    ):
        send_appointment_event_emails(appointment, "changed", include_admin=False)
    if include_admin:
        _notify_admin_action(
            appointment, event=event, title=title,
            email_event="cancelled" if appointment.status == "cancelled" else
            ("status_changed" if status_changed else "changed"),
        )
    _notify_doctor(
        appointment, event=event, title="Termin aktualisiert",
        body=f"{appointment.customer.full_name} · {local:%d.%m.%Y %H:%M}",
    )
    return result


def notify_admin_deleted(appointment):
    local = _local_start(appointment)
    result = _push(
        appointment, target="customer", event="admin_deleted", title="Termin abgesagt",
        body=f"Ihr Termin für {appointment.service.name} am {local:%d.%m.%Y} um {local:%H:%M} wurde abgesagt.",
    )
    send_appointment_event_emails(appointment, "cancelled", include_admin=False)
    _notify_admin_action(appointment, event="admin_deleted", title="Termin gelöscht", email_event="cancelled")
    _notify_doctor(
        appointment, event="booking_cancelled", title="Termin abgesagt",
        body=f"{appointment.customer.full_name} · {local:%d.%m.%Y %H:%M}",
    )
    return result


def notify_manual_app_reminder(appointment):
    local = _local_start(appointment)
    return _push(appointment, target="customer", event="staff_manual_reminder",
                 title="Terminerinnerung",
                 body=f"Wir möchten Sie an Ihren Termin am {local:%d.%m.%Y} um {local:%H:%M} bei A+ Esthetic erinnern.")


def notify_1h_reminder(appointment):
    local = _local_start(appointment)
    result = _push(
        appointment, target="customer", event="reminder_1h", title="Terminerinnerung",
        body=f"Ihr Termin für {appointment.service.name} beginnt um {local:%H:%M}. Wir freuen uns auf Sie.",
    )
    send_appointment_event_emails(appointment, "reminder_1h", include_admin=False)
    return result


def notify_admin_1h_reminder(appointment):
    """Send the one-hour reminder to every registered admin account."""
    local = _local_start(appointment)
    return _push(
        appointment, target="admin", event="reminder_1h",
        title="Terminerinnerung",
        body=(
            f"{appointment.customer.full_name} · {appointment.service.name} · "
            f"{local:%H:%M} · {appointment.staff.display_name}"
        ),
    )


def notify_admin_botoxbogen_received(record):
    """Notify admins once when a signed Botoxbogen is first added to the Akte.

    Only non-medical text and opaque record/customer ids go to the push relay.
    Repeated delivery of the same external_id never reaches this function.
    """
    url = str(getattr(settings, "AESTHETIC_BOOKING_NOTIFICATION_URL", DEFAULT_RELAY_URL) or DEFAULT_RELAY_URL)
    return _post_internal(url, {
        "target": "admin",
        "event": "botoxbogen_submitted",
        "title": "Neuer Patientenbogen eingegangen",
        "body": "Ein Patientenbogen wurde ausgefüllt. Patientenakte öffnen.",
        "patient_customer_id": record.customer_id,
        "patient_record_id": str(record.public_id),
    })
