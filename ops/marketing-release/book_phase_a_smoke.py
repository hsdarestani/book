from django.contrib.auth import get_user_model
from django.db import transaction, connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, override_settings
from django.conf import settings
from booking.models import MarketingVisit
from uuid import uuid4
e=MigrationExecutor(connection)
assert not e.migration_plan(e.loader.graph.leaf_nodes())
assert not settings.MARKETING_ANALYTICS_ENABLED
with transaction.atomic():
    try:
        user=get_user_model().objects.create(username='analytics-release-'+uuid4().hex,is_staff=True,is_superuser=True)
        client=Client(HTTP_HOST='localhost')
        assert client.get('/verwaltung/marketing/',secure=True).status_code==302
        client.force_login(user)
        assert client.get('/verwaltung/marketing/',secure=True).status_code==200
        origin='https://a-esthetic.de'
        payload={'event':'consent','consent':True,'campaign':'ae_dec26_c01','creative':'a01','source':'meta'}
        assert client.post('/api/marketing/event/',payload,content_type='application/json',HTTP_ORIGIN=origin,secure=True).status_code==503
        with override_settings(MARKETING_ANALYTICS_ENABLED=True):
            r=client.post('/api/marketing/event/',payload,content_type='application/json',HTTP_ORIGIN=origin,secure=True)
            assert r.status_code==200
            token=r.json()['token']
            assert client.post('/api/marketing/event/',{'event':'booking_click','token':token},content_type='application/json',HTTP_ORIGIN=origin,secure=True).status_code==200
            assert MarketingVisit.objects.get(token=token).booking_click
            assert client.post('/api/marketing/event/',{'event':'revoke','token':token},content_type='application/json',HTTP_ORIGIN=origin,secure=True).status_code==200
            assert not MarketingVisit.objects.filter(token=token).exists()
    finally:
        transaction.set_rollback(True)
print('MARKETING_AUTH_AND_SYNTHETIC_EVENTS_OK')
