"""Run Book regression tests with synthetic HTTP failures and loopback-only sockets."""
import runpy
import socket
import sys
import urllib.error
import urllib.request


def offline_http(*args, **kwargs):
    raise urllib.error.URLError('No HTTP relay in synthetic tests')


def loopback_only(event, args):
    if event not in ('socket.connect', 'socket.getaddrinfo'):
        return
    host = args[1][0] if event == 'socket.connect' else args[0]
    if host not in ('127.0.0.1', 'localhost', '::1'):
        raise socket.gaierror('External resolution and connections disabled in synthetic tests')


if __name__ == '__main__':
    urllib.request.urlopen = offline_http
    urllib.request.OpenerDirector.open = offline_http
    sys.addaudithook(loopback_only)
    if 'booking.test_populated_calendar_browser' not in sys.argv:
        sys.modules['playwright'] = None
    sys.argv = ['manage.py', 'test', '--noinput', *sys.argv[1:]]
    runpy.run_path('manage.py', run_name='__main__')
