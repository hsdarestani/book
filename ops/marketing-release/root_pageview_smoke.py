from django.test import Client
from django.test.utils import override_settings
from django.templatetags.static import static
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

e=MigrationExecutor(connection)
assert not e.migration_plan(e.loader.graph.leaf_nodes()), 'Pending migrations'
marketing_asset=static('booking/marketing-booking.js').encode()
meta_asset=static('booking/meta-pageview.js').encode()
with override_settings(ALLOWED_HOSTS=['book.a-esthetic.de'], BOOKING_META_PAGEVIEW_ENABLED=False):
    r=Client(HTTP_HOST='book.a-esthetic.de').get('/',secure=True)
    assert r.status_code==200, 'Disabled root HTTP status'
    assert b'id="details-form"' in r.content, 'Booking form missing'
    assert marketing_asset in r.content, 'Existing marketing asset missing'
    assert meta_asset not in r.content, 'Meta asset loaded while disabled'
    assert b'id="booking-meta-consent"' not in r.content, 'Consent control visible while disabled'
with override_settings(ALLOWED_HOSTS=['book.a-esthetic.de'], BOOKING_META_PAGEVIEW_ENABLED=True):
    r=Client(HTTP_HOST='book.a-esthetic.de').get('/',secure=True)
    assert r.status_code==200, 'Enabled root HTTP status'
    assert b'id="details-form"' in r.content, 'Booking form missing when enabled'
    assert marketing_asset in r.content, 'Existing marketing asset missing when enabled'
    assert meta_asset in r.content, 'Meta asset missing when enabled'
    assert b'id="booking-meta-consent"' in r.content and b'data-meta-allow' in r.content, 'Consent controls missing'
    assert b'connect.facebook.net' not in r.content and b'facebook.com/tr' not in r.content, 'Unexpected direct Meta resource'
print('ROOT_BOOKING_CONSENT_RENDER_AND_MARKETING_ASSETS_OK')
