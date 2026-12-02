import uuid
import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('booking', '0036_simplybook_remote_end')]
    operations = [
        migrations.CreateModel(
            name='MarketingVisit',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('token', models.UUIDField(default=uuid.uuid4, editable=False, unique=True)),
                ('campaign', models.CharField(max_length=32)),
                ('creative', models.CharField(blank=True, max_length=8)),
                ('source', models.CharField(max_length=16)),
                ('device', models.CharField(max_length=12)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('last_seen', models.DateTimeField(default=django.utils.timezone.now)),
                ('scroll', models.PositiveSmallIntegerField(default=0)),
                ('engaged_seconds', models.PositiveIntegerField(default=0)),
                ('price_view', models.BooleanField(default=False)),
                ('review_click', models.BooleanField(default=False)),
                ('booking_click', models.BooleanField(default=False)),
                ('booking_start', models.BooleanField(default=False)),
                ('booking_step', models.PositiveSmallIntegerField(default=0)),
                ('appointment', models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='booking.appointment')),
            ],
            options={'indexes': [models.Index(fields=['campaign', 'created_at'], name='marketing_campaign_date_idx')]},
        ),
        migrations.CreateModel(
            name='MarketingAdDaily',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('day', models.DateField()),
                ('campaign', models.CharField(max_length=32)),
                ('creative', models.CharField(max_length=8)),
                ('spend', models.DecimalField(decimal_places=2, max_digits=12)),
                ('impressions', models.PositiveBigIntegerField()),
                ('clicks', models.PositiveBigIntegerField()),
            ],
            options={'constraints': [models.UniqueConstraint(fields=('day', 'campaign', 'creative'), name='marketing_daily_unique')]},
        ),
    ]
