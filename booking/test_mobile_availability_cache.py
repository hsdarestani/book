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
        fetch.assert_called_once_with(self.service, self.staff, self.day, self.end, read_only=True)

    def test_provider_error_cooldown_does_not_repeat_remote_calls(self):
        fetch = Mock(side_effect=ValueError('too many requests'))
        with self.assertRaises(ValueError):
            cached_source_window(self.service, self.staff, self.day, self.end, fetch=fetch)
        with self.assertRaises(AvailabilityReadBusy):
            cached_source_window(self.service, self.staff, self.end, self.end, fetch=fetch)
        fetch.assert_called_once()

    def test_integrated_cache_never_returns_unverified_local_fallback(self):
        fetch = Mock(return_value=None)
        with self.assertRaises(AvailabilityReadBusy):
            cached_source_window(self.service, self.staff, self.day, self.end, fetch=fetch)


class AvailabilityReadSessionTests(SimpleTestCase):
    def setUp(self):
        self.entry = patch('booking.simplybook_outbound._read_session_entry', None)
        self.entry.start()
        self.addCleanup(self.entry.stop)

    @patch('booking.simplybook_outbound.session')
    def test_read_session_reuses_login_and_does_not_retry_rate_limit(self, login):
        from .simplybook_outbound import availability_read_session, RpcError
        call = Mock(return_value={})
        login.return_value = call
        first = availability_read_session()
        second = availability_read_session()
        first('getStartTimeMatrix', [])
        second('getReservedTimeIntervals', [])
        login.assert_called_once_with(read_only=True)
        call.side_effect = RpcError('RPC getStartTimeMatrix failed: -32600 too many requests')
        with self.assertRaises(RpcError):
            second('getStartTimeMatrix', [])
        login.assert_called_once_with(read_only=True)

    @patch('booking.simplybook_outbound.session')
    def test_expired_read_token_refreshes_at_most_once(self, login):
        from .simplybook_outbound import availability_read_session, RpcError
        old = Mock(side_effect=RpcError('invalid user token'))
        new = Mock(return_value={})
        login.side_effect = [old, new]
        read = availability_read_session()
        self.assertEqual(read('getStartTimeMatrix', []), {})
        self.assertEqual(read('getReservedTimeIntervals', []), {})
        self.assertEqual(login.call_count, 2)
