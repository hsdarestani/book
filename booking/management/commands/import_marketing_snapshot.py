"""Import validated daily aggregates from an authenticated deployment channel."""
import json,sys
from datetime import date,timedelta
from decimal import Decimal
from django.core.management.base import BaseCommand,CommandError
from django.db import transaction
from django.utils import timezone
from booking.models import MarketingAdDaily,MarketingSiteDaily

ADS={
 '120252816971360356':('ae_dec26_c01','a01'),'120252817729290356':('ae_dec26_c01','a02'),
 '120252817729280356':('ae_dec26_c01','a03'),'120252817729270356':('ae_dec26_c01','a04'),
 '120252817951810356':('ae_dec26_c02','a01'),'120252817951770356':('ae_dec26_c02','a02'),
 '120252817951780356':('ae_dec26_c02','a03'),'120252817951790356':('ae_dec26_c02','a04'),
}
def integer(x):
    if type(x) is not int or not 0<=x<=1000000000: raise ValueError()
    return x
class Command(BaseCommand):
    def handle(self,*args,**kwargs):
        try:
            raw=sys.stdin.read(100001)
            if len(raw)>100000: raise ValueError()
            d=json.loads(raw)
            if set(d)!= {'meta','ga4','jetpack'}: raise ValueError()
            today=timezone.localdate(); now=timezone.now()
            def day(x):
                value=date.fromisoformat(x)
                if not today-timedelta(days=30)<=value<=today: raise ValueError()
                return value
            rows=[]; sites=[]
            for item in d['meta']:
                if set(item)!= {'date','ad_id','spend','impressions','clicks'}: raise ValueError()
                camp,ad=ADS[item['ad_id']]
                spend=Decimal(str(item['spend']))
                imp,clicks=integer(item['impressions']),integer(item['clicks'])
                if not spend.is_finite() or not 0<=spend<10000000 or spend!=spend.quantize(Decimal('.01')) or clicks>imp: raise ValueError()
                rows.append((day(item['date']),camp,ad,spend,imp,clicks))
            for source in ('ga4','jetpack'):
                for item in d[source]:
                    if set(item)!= {'date','views','users','events','sessions'}: raise ValueError()
                    values=[integer(item[k]) if item[k] is not None else None for k in ('events','sessions')]
                    sites.append((day(item['date']),source,integer(item['views']),integer(item['users']),*values))
            if len(rows)>248 or len(sites)>62 or not rows or not sites: raise ValueError()
            if len(set(x[:3] for x in rows))!=len(rows) or len(set(x[:2] for x in sites))!=len(sites): raise ValueError()
        except Exception:
            raise CommandError('Invalid marketing aggregate snapshot; no changes made.') from None
        with transaction.atomic():
            for day,camp,ad,spend,imp,clicks in rows:
                MarketingAdDaily.objects.update_or_create(day=day,campaign=camp,creative=ad,defaults={'spend':spend,'impressions':imp,'clicks':clicks,'fetched_at':now})
            for day,source,views,users,events,sessions in sites:
                MarketingSiteDaily.objects.update_or_create(day=day,source=source,defaults={'views':views,'users':users,'events':events,'sessions':sessions,'fetched_at':now})
        self.stdout.write('Aggregate marketing snapshot imported successfully.')
