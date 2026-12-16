from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from .mobile_availability_cache import AvailabilityReadBusy, cached_source_window


class AvailabilityCacheTests(SimpleTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = patch('booking.mobile_availability_cache._cache_root', return_value=Path(self.temp.name))
        self.root.start()
        self.addCleanup(self.root.stop)
        self.service = SimpleNamespace(pk=11, slug='beratung')
        self.staff = SimpleNamespace(pk=7)
        self.day = date(2026, 12, 17)
        self.end = self.day + timedelta(days=29)

    def test_same_window_reads_provider_only_once(self):
        fetch = Mock(return_value=({'2026-12-17': []}, []))
        for _ in range(5):
            self.assertEqual(cached_source_window(self.service, self.staff, self.day, self.end, fetch=fetch),
                             ({'2026-12-17': []}, []))
        fetch.assert_called_once_with(self.service, self.staff, self.day, self.end)

    def test_provider_error_cooldown_does_not_repeat_remote_calls(self):
        fetch = Mock(side_effect=ValueError('too many requests'))
        with self.assertRaises(ValueError):
            cached_source_window(self.service, self.staff, self.day, self.end, fetch=fetch)
        with self.assertRaises(AvailabilityReadBusy):
            cached_source_window(self.service, self.staff, self.end, self.end, fetch=fetch)
        fetch.assert_called_once()
