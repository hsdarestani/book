from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [('booking','0040_marketing_analytics')]
    operations = [
        migrations.AddField(model_name='marketingaddaily',name='fetched_at',field=models.DateTimeField(null=True,blank=True)),
        migrations.CreateModel(name='MarketingBookingClickDaily',fields=[
            ('id',models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name='ID')),
            ('day',models.DateField()),('campaign',models.CharField(max_length=32)),('count',models.PositiveBigIntegerField(default=0)),
        ], options={'constraints':[models.UniqueConstraint(fields=('day','campaign'),name='marketing_booking_click_day_unique')]}),
        migrations.CreateModel(name='MarketingSiteDaily',fields=[
            ('id',models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name='ID')),
            ('day',models.DateField()),('source',models.CharField(max_length=12)),('views',models.PositiveBigIntegerField()),('users',models.PositiveBigIntegerField()),
            ('events',models.PositiveBigIntegerField(null=True,blank=True)),('sessions',models.PositiveBigIntegerField(null=True,blank=True)),('fetched_at',models.DateTimeField()),
        ], options={'constraints':[models.UniqueConstraint(fields=('day','source'),name='marketing_site_day_source_unique')]}),
    ]
