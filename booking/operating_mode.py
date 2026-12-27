"""Runtime switch for the local booking authority."""
import os

from django.conf import settings


def independent_mode():
    """Return true when local Book data is authoritative for operations."""
    return os.getenv(
        'BOOKING_OPERATING_MODE',
        getattr(settings, 'BOOKING_OPERATING_MODE', 'legacy'),
    ).strip().lower() == 'standalone'
