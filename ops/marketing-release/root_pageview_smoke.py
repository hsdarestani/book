from django.test import Client
from django.test.utils import override_settings
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
e=MigrationExecutor(connection)
assert not e.migration_plan(e.loader.graph.leaf_nodes())
with override_settings(ALLOWED_HOSTS=['book.a-esthetic.de'], BOOKING_META_PAGEVIEW_ENABLED=False):
    r=Client(HTTP_HOST='book.a-esthetic.de').get('/',secure=True)
    assert r.status_code==200
    assert b'id="details-form"' in r.content and b'marketing-booking.js' in r.content
    assert b'meta-pageview.js' not in r.content
with override_settings(ALLOWED_HOSTS=['book.a-esthetic.de'], BOOKING_META_PAGEVIEW_ENABLED=True):
    r=Client(HTTP_HOST='book.a-esthetic.de').get('/',secure=True)
    assert r.status_code==200
    assert b'id="details-form"' in r.content and b'marketing-booking.js' in r.content
    assert b'id="booking-meta-consent"' in r.content and b'data-meta-allow' in r.content
    assert b'connect.facebook.net' not in r.content and b'facebook.com/tr' not in r.content
print('ROOT_BOOKING_CONSENT_RENDER_AND_MARKETING_ASSETS_OK')
