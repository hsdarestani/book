from django.contrib.auth import get_user_model
from django.db import transaction, connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.conf import settings
from booking.models import MarketingBookingClickDaily,MarketingVisit
from django.utils import timezone
from uuid import uuid4
e=MigrationExecutor(connection)
assert not e.migration_plan(e.loader.graph.leaf_nodes())
assert not settings.MARKETING_ANALYTICS_ENABLED
with transaction.atomic():
    try:
        c=Client(HTTP_HOST='localhost')
        assert c.get('/verwaltung/marketing/',secure=True).status_code==302
        q=MarketingBookingClickDaily.objects.filter(day=timezone.localdate(),campaign='ae_dec26_c01')
        before=q.first().count if q.exists() else 0
        r=c.get('/r/c01/',secure=True,HTTP_SEC_FETCH_MODE='navigate',HTTP_SEC_FETCH_USER='?1')
        assert r.status_code==302 and r['Location']=='https://book.a-esthetic.de/'
        assert q.get().count==before+1
        c.head('/r/c01/',secure=True)
        assert q.get().count==before+1
        user=get_user_model().objects.create(username='analytics-release-'+uuid4().hex,is_staff=True,is_superuser=True)
        c.force_login(user)
        assert c.get('/verwaltung/marketing/',secure=True).status_code==200
    finally:
        transaction.set_rollback(True)
print('AGGREGATE_COUNTER_AUTH_REDIRECT_OK')
