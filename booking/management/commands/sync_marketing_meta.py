"""Optional read-only Meta Ads daily import. Credentials must be provisioned on server."""
import json
import os
import re
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from booking.models import MarketingAdDaily

ADS = {
    '120252816971360356': ('ae_dec26_c01', 'a01'),
    '120252817729290356': ('ae_dec26_c01', 'a02'),
    '120252817729280356': ('ae_dec26_c01', 'a03'),
    '120252817729270356': ('ae_dec26_c01', 'a04'),
    '120252817951810356': ('ae_dec26_c02', 'a01'),
    '120252817951770356': ('ae_dec26_c02', 'a02'),
    '120252817951780356': ('ae_dec26_c02', 'a03'),
    '120252817951790356': ('ae_dec26_c02', 'a04'),
}


class Command(BaseCommand):
    help = 'Import Meta ad insights, read-only, without patient data.'
    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=7)

    def handle(self, *args, **options):
        token = os.environ.get('MARKETING_META_READ_TOKEN', '')
        version = os.environ.get('MARKETING_META_GRAPH_VERSION', '')
        if not token or not re.fullmatch(r'v\d+\.\d+', version):
            raise CommandError('Configure read-only Meta token and supported Graph API version.')
        days = options['days']
        if not 1 <= days <= 30:
            raise CommandError('days must be 1–30')
        today = timezone.localdate()
        start = today - timedelta(days=days-1)
        # Exact ad IDs prevent collecting other campaigns. No write permission required.
        rows = []
        try:
            for ad_id, (campaign, creative) in ADS.items():
                params = {'fields':'date_start,spend,impressions,clicks,account_currency',
                          'time_range':json.dumps({'since':str(start),'until':str(today)}),
                          'time_increment':1,'limit':100}
                url = f'https://graph.facebook.com/{version}/{ad_id}/insights?' + urlencode(params)
                req = Request(url, headers={'Authorization':'Bearer '+token})
                with urlopen(req, timeout=15) as response:
                    payload = json.load(response)
                if payload.get('error') or payload.get('paging',{}).get('next'):
                    raise ValueError('Incomplete Meta response')
                for item in payload['data']:
                    from datetime import date
                    day = date.fromisoformat(item['date_start'])
                    spend = Decimal(item['spend'])
                    impressions, clicks = int(item['impressions']), int(item['clicks'])
                    if item.get('account_currency') != 'EUR' or not start <= day <= today or not spend.is_finite() or not 0 <= spend < 10000000 or not 0 <= clicks <= impressions <= 1000000000:
                        raise ValueError('Invalid data')
                    rows.append((day, campaign, creative, spend, impressions, clicks))
        except Exception:
            # Do not log request URL, token or upstream response.
            raise CommandError('Meta import failed; existing reports unchanged.') from None
        with transaction.atomic():
            for day, campaign, creative, spend, impressions, clicks in rows:
                MarketingAdDaily.objects.update_or_create(day=day, campaign=campaign, creative=creative,
                    defaults={'spend':spend,'impressions':impressions,'clicks':clicks})
        self.stdout.write(f'Imported {len(rows)} daily ad rows.')
