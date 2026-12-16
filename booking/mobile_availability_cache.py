"""Short-lived, cross-worker coalescing for availability reads only.

Never use this cache for booking, rescheduling, or identity checks.
The provider grid contains only start times and blocked intervals; local
appointment conflicts are evaluated afresh for every response.
"""
import os
import stat
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from django.core.cache.backends.filebased import FileBasedCache

from .simplybook_outbound import SOURCE_AVAILABILITY_ERRORS

try:
    import fcntl
except ImportError:  # local Windows development only
    fcntl = None

GRID_TTL = 45
RATE_LIMIT_COOLDOWN = 300
OTHER_ERROR_COOLDOWN = 15
LOCK_WAIT = 10
COOLDOWN_KEY = 'simplybook-read-cooldown-v2'
_local_lock = threading.Lock()
_missing = object()


class AvailabilityReadBusy(ValueError):
    pass


def _cache_root():
    uid = os.getuid() if hasattr(os, 'getuid') else 'local'
    path = Path(tempfile.gettempdir()) / f'aesthetic-book-availability-v1-{uid}'
    path.mkdir(mode=0o700, exist_ok=True)
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode):
        raise AvailabilityReadBusy('availability_cache_unsafe')
    if hasattr(os, 'getuid') and (
        metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) & 0o077
    ):
        raise AvailabilityReadBusy('availability_cache_unsafe')
    return path


@contextmanager
def _provider_lock(root):
    if fcntl is None:
        if not _local_lock.acquire(timeout=LOCK_WAIT):
            raise AvailabilityReadBusy('source_availability_busy')
        try:
            yield
        finally:
            _local_lock.release()
        return
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(root / 'provider.lock', flags, 0o600)
    acquired = False
    try:
        until = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise AvailabilityReadBusy('source_availability_busy')
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def cached_source_window(service, staff, start, finish, *, fetch):
    """Reuse a canonical date window across old day-by-day and new clients."""
    root = _cache_root()
    cache = FileBasedCache(str(root), {
        'TIMEOUT': GRID_TTL,
        'OPTIONS': {'MAX_ENTRIES': 256, 'CULL_FREQUENCY': 3},
    })
    key = f'grid-v2:{service.pk}:{service.slug}:{staff.pk}:{start}:{finish}'
    found = cache.get(key, _missing)
    if found is not _missing:
        return found
    if cache.get(COOLDOWN_KEY):
        raise AvailabilityReadBusy('source_availability_cooldown')
    with _provider_lock(root):
        found = cache.get(key, _missing)
        if found is not _missing:
            return found
        if cache.get(COOLDOWN_KEY):
            raise AvailabilityReadBusy('source_availability_cooldown')
        try:
            result = fetch(service, staff, start, finish, read_only=True)
        except SOURCE_AVAILABILITY_ERRORS as error:
            message = str(error).casefold()
            limited = any(marker in message for marker in ('too many', 'rate limit', 'http 429'))
            cache.set(COOLDOWN_KEY, True, RATE_LIMIT_COOLDOWN if limited else OTHER_ERROR_COOLDOWN)
            raise
        if result is None:
            # This path is only for integrated services; never synthesize local slots.
            raise AvailabilityReadBusy('source_availability_missing')
        cache.set(key, result, GRID_TTL)
        return result


def source_read_cooling_down():
    cache = FileBasedCache(str(_cache_root()), {'TIMEOUT': GRID_TTL})
    return bool(cache.get(COOLDOWN_KEY))


def note_source_read_failure(error):
    # Booking submissions do fresh reads, but their failures also protect all
    # subsequent public and mobile reads. Never cache or log vendor payloads.
    try:
        cache = FileBasedCache(str(_cache_root()), {'TIMEOUT': GRID_TTL})
        limited = any(marker in str(error).casefold() for marker in ('too many', 'rate limit', 'http 429'))
        cache.set(COOLDOWN_KEY, True, RATE_LIMIT_COOLDOWN if limited else OTHER_ERROR_COOLDOWN)
    except (OSError, ValueError):
        pass
