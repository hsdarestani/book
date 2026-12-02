from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.conf import settings
e=MigrationExecutor(connection)
e.loader.check_consistent_history(connection)
assert ('booking','0039_staff_booking_alert') in e.loader.applied_migrations
plan=e.migration_plan(e.loader.graph.leaf_nodes())
assert [(m.app_label,m.name,back) for m,back in plan]==[('booking','0040_marketing_analytics',False)]
assert not settings.MARKETING_ANALYTICS_ENABLED
