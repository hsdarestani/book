"""Consent-gated web analytics. No third-party pixels, raw URLs, IPs or patient fields."""
import csv
import io
import json
import logging
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Q, Sum, Avg, F, Max
from django.http import HttpResponseForbidden, JsonResponse, HttpResponseRedirect, Http404
from django.shortcuts import render, redirect
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .admin_dashboard_views import _is_view_only
from .models import MarketingVisit, MarketingAdDaily, MarketingBookingClickDaily, MarketingSiteDaily

CAMPAIGNS = {'ae_dec26_c01': 'Faltenbehandlung', 'ae_dec26_c02': 'Infusionstherapie'}
CREATIVES = {'a01', 'a02', 'a03', 'a04'}
ORIGINS = {'https://a-esthetic.de', 'https://www.a-esthetic.de', 'https://book.a-esthetic.de'}
LANDINGS = {'https://a-esthetic.de', 'https://www.a-esthetic.de'}
RETENTION = timedelta(days=30)
SESSION_AGE = timedelta(hours=24)
log = logging.getLogger(__name__)


# Static opaque route codes, identical for everyone, no cookies or URL identifiers.
CLICK_ROUTES = {'c01':'ae_dec26_c01','c02':'ae_dec26_c02'}


@never_cache
@require_http_methods(['GET','HEAD'])
def booking_redirect(request, code):
    campaign = CLICK_ROUTES.get(code)
    if not campaign:
        raise Http404()
    # Ignore query parameters, prefetch and non-navigation requests; never access
    # cookies, IP, user agent, referrer, session, patient or appointment records.
    purpose = ' '.join((request.headers.get('Purpose',''),request.headers.get('Sec-Purpose',''))).lower()
    mode = request.headers.get('Sec-Fetch-Mode','')
    user = request.headers.get('Sec-Fetch-User','')
    if request.method == 'GET' and 'prefetch' not in purpose and 'prerender' not in purpose and mode in ('','navigate') and user in ('','?1'):
        try:
            with transaction.atomic():
                row,_ = MarketingBookingClickDaily.objects.get_or_create(day=timezone.localdate(),campaign=campaign)
                MarketingBookingClickDaily.objects.filter(pk=row.pk).update(count=F('count')+1)
        except Exception:
            log.warning('Aggregate booking counter unavailable; redirect preserved')
    response = HttpResponseRedirect('https://book.a-esthetic.de/')
    response['Referrer-Policy']='no-referrer'
    response['X-Robots-Tag']='noindex, nofollow'
    return response


def _token(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _reply(data, status=200, origin=''):
    response = JsonResponse(data, status=status)
    response['Cache-Control'] = 'no-store'
    if origin in ORIGINS:
        response['Access-Control-Allow-Origin'] = origin
        response['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response['Access-Control-Allow-Headers'] = 'Content-Type'
        response['Vary'] = 'Origin'
    return response


@csrf_exempt
@require_http_methods(['POST', 'OPTIONS'])
def collect(request):
    origin = request.headers.get('Origin', '')
    if origin not in ORIGINS:
        return _reply({'ok': False}, 403)
    if request.method == 'OPTIONS':
        return _reply({'ok': True}, origin=origin)
    if request.headers.get('Content-Length', '').isdigit() and int(request.headers['Content-Length']) > 1024:
        return _reply({'ok': False}, 413, origin)
    if len(request.body) > 1024:
        return _reply({'ok': False}, 413, origin)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError()
    except (ValueError, UnicodeError):
        return _reply({'ok': False}, 400, origin)
    action = data.get('event')
    if action != 'revoke' and not getattr(settings, 'MARKETING_ANALYTICS_ENABLED', False):
        return _reply({'ok': False}, 503, origin)
    if action == 'consent':
        if origin not in LANDINGS or data.get('consent') is not True:
            return _reply({'ok': False}, 403, origin)
        campaign = data.get('campaign')
        if not isinstance(campaign, str) or campaign not in CAMPAIGNS:
            return _reply({'ok': False}, 400, origin)
        # Bound unauthenticated writes without persisting an IP address.
        key = 'marketing-consent:' + timezone.now().strftime('%Y%m%d%H%M')
        cache.add(key, 0, timeout=120)
        try:
            if cache.incr(key) > 300:
                return _reply({'ok': False}, 429, origin)
        except ValueError:
            return _reply({'ok': False}, 503, origin)
        creative = data.get('creative')
        source = data.get('source')
        device = data.get('device')
        visit = MarketingVisit.objects.create(
            campaign=campaign,
            creative=creative if isinstance(creative, str) and creative in CREATIVES and source == 'meta' else '',
            source='meta' if source == 'meta' else 'direct_other',
            device=device if isinstance(device, str) and device in ('mobile', 'desktop', 'tablet') else 'unknown',
        )
        return _reply({'ok': True, 'token': str(visit.token)}, origin=origin)
    token = _token(data.get('token'))
    if token is None:
        return _reply({'ok': False}, 400, origin)
    with transaction.atomic():
        visit = MarketingVisit.objects.select_for_update().filter(token=token).first()
        if not visit:
            return _reply({'ok': True} if action == 'revoke' else {'ok': False}, 200 if action == 'revoke' else 404, origin)
        if action == 'revoke':
            visit.delete()
            return _reply({'ok': True}, origin=origin)
        if visit.created_at < timezone.now() - SESSION_AGE:
            return _reply({'ok': False}, 410, origin)
        if origin in LANDINGS:
            if action == 'validate':
                return _reply({'ok': True}, origin=origin)
            if action == 'scroll':
                value = data.get('value')
                if type(value) is not int or value not in (25, 50, 75, 100):
                    return _reply({'ok': False}, 400, origin)
                visit.scroll = max(visit.scroll, value)
            elif action == 'engaged':
                value = data.get('value')
                if type(value) is not int or not 0 <= value <= 3600:
                    return _reply({'ok': False}, 400, origin)
                visit.engaged_seconds = max(visit.engaged_seconds, min(value, int((timezone.now() - visit.created_at).total_seconds()) + 15))
            elif action in ('price_view', 'review_click', 'booking_click'):
                setattr(visit, action, True)
            else:
                return _reply({'ok': False}, 400, origin)
        else:
            if action == 'booking_start':
                visit.booking_start = True
                visit.booking_click = True
            elif action == 'booking_step' and type(data.get('value')) is int and 1 <= data['value'] <= 4:
                visit.booking_step = max(visit.booking_step, data['value'])
            else:
                return _reply({'ok': False}, 400, origin)
        visit.last_seen = timezone.now()
        visit.save(update_fields=['scroll', 'engaged_seconds', 'price_view', 'review_click', 'booking_click', 'booking_start', 'booking_step', 'last_seen'])
    return _reply({'ok': True}, origin=origin)


def attribute_booking(token_value, appointment_id):
    """Called after the actual web appointment transaction commits. Fail open for booking."""
    token = _token(token_value)
    if token is None or not getattr(settings, 'MARKETING_ANALYTICS_ENABLED', False):
        return
    try:
        MarketingVisit.objects.filter(token=token, created_at__gte=timezone.now() - SESSION_AGE,
                                      booking_start=True, appointment__isnull=True).update(appointment_id=appointment_id)
    except Exception:
        log.warning('Marketing attribution unavailable; booking preserved')


def _can_access(request):
    return not _is_view_only(request.user) and (request.user.is_superuser or request.session.get('aplus_app_admin') is True)


def _stats(qs):
    return qs.aggregate(
        visits=Count('id'), prices=Count('id', filter=Q(price_view=True)),
        reviews=Count('id', filter=Q(review_click=True)),
        clicks=Count('id', filter=Q(booking_click=True)),
        starts=Count('id', filter=Q(booking_start=True)),
        requests=Count('id', filter=Q(appointment__isnull=False)),
        confirmed=Count('id', filter=Q(appointment__status__in=['confirmed', 'completed'])),
        cancelled=Count('id', filter=Q(appointment__status='cancelled')),
        pending=Count('id', filter=Q(appointment__status='new')),
        no_show=Count('id', filter=Q(appointment__status='no_show')),
        abandoned=Count('id', filter=Q(booking_start=True, appointment__isnull=True, last_seen__lt=timezone.now()-timedelta(minutes=30))),
        scroll25=Count('id', filter=Q(scroll__gte=25)),
        scroll50=Count('id', filter=Q(scroll__gte=50)),
        scroll75=Count('id', filter=Q(scroll__gte=75)),
        scroll100=Count('id', filter=Q(scroll__gte=100)),
        step2=Count('id', filter=Q(booking_step__gte=2)),
        step3=Count('id', filter=Q(booking_step__gte=3)),
        step4=Count('id', filter=Q(booking_step__gte=4)),
        engaged=Avg('engaged_seconds'),
    )


def _metrics(qs, spend_qs):
    stats = _stats(qs)
    ads = spend_qs.aggregate(spend=Sum('spend'), impressions=Sum('impressions'), ad_clicks=Sum('clicks'))
    stats.update(ads)
    stats['engaged'] = round(stats['engaged'] or 0)
    stats['rate'] = round(100 * stats['confirmed'] / stats['visits'], 2) if stats['visits'] else None
    stats['cpa'] = round(stats['spend'] / stats['confirmed'], 2) if stats['spend'] is not None and stats['confirmed'] else None
    stats['ctr'] = round(100 * stats['ad_clicks'] / stats['impressions'], 2) if stats['impressions'] else None
    stats['cpc'] = round(stats['spend'] / stats['ad_clicks'], 2) if stats['spend'] is not None and stats['ad_clicks'] else None
    return stats


def _import_csv(upload):
    if upload is None or upload.size > 200000:
        raise ValueError('CSV-Datei fehlt oder ist zu groß.')
    reader = csv.DictReader(io.StringIO(upload.read().decode('utf-8-sig')))
    if set(reader.fieldnames or []) != {'day', 'campaign', 'creative', 'spend', 'impressions', 'clicks'}:
        raise ValueError('CSV-Spalten: day,campaign,creative,spend,impressions,clicks')
    rows = []
    for row in reader:
        day = parse_date(row['day'])
        spend = Decimal(row['spend'])
        imp, clicks = int(row['impressions']), int(row['clicks'])
        if (not day or day > timezone.localdate() or row['campaign'] not in CAMPAIGNS or
                row['creative'] not in CREATIVES or not spend.is_finite() or not 0 <= spend < 10000000 or
                spend != spend.quantize(Decimal('.01')) or not 0 <= clicks <= imp <= 1000000000):
            raise ValueError('Ungültige CSV-Zeile.')
        rows.append((day, row['campaign'], row['creative'], spend, imp, clicks))
    with transaction.atomic():
        for day, campaign, creative, spend, imp, clicks in rows:
            MarketingAdDaily.objects.update_or_create(day=day, campaign=campaign, creative=creative,
                defaults={'spend': spend, 'impressions': imp, 'clicks': clicks, 'fetched_at':timezone.now()})


@never_cache
@staff_member_required(login_url='/verwaltung/login/')
@require_http_methods(['GET', 'POST'])
def dashboard(request):
    if not _can_access(request):
        return HttpResponseForbidden('Zugriff nur für berechtigte Verwaltung.')
    error = ''
    if request.method == 'POST':
        try:
            _import_csv(request.FILES.get('metrics'))
            return redirect('/verwaltung/marketing/?imported=1')
        except (ValueError, TypeError, UnicodeError, InvalidOperation, OverflowError):
            error = 'Import fehlgeschlagen. Bitte CSV-Format und Werte prüfen.'
    days = {'1': 1, '7': 7, '14': 14, '30': 30}.get(request.GET.get('days'), 1)
    campaign = request.GET.get('campaign', '')
    source = request.GET.get('source', '')
    device = request.GET.get('device', '')
    start = timezone.localdate() - timedelta(days=days-1)
    qs = MarketingVisit.objects.filter(created_at__date__gte=start, created_at__gte=timezone.now()-RETENTION)
    ads = MarketingAdDaily.objects.filter(day__gte=start, day__lte=timezone.localdate())
    if campaign in CAMPAIGNS:
        qs, ads = qs.filter(campaign=campaign), ads.filter(campaign=campaign)
    if source in ('meta', 'direct_other'):
        qs = qs.filter(source=source)
        if source != 'meta':
            ads = ads.none()
    if device in ('desktop', 'mobile', 'tablet', 'unknown'):
        qs = qs.filter(device=device)
        ads = ads.none()  # No device-level spend in this import.
    stats = _metrics(qs, ads)
    # Paid advertising cost must not be divided by organic bookings.
    paid = qs.filter(source='meta', creative__in=CREATIVES)
    paid_stats = _metrics(paid, ads)
    stats['cpa'] = paid_stats['cpa']
    # Display cost-per-booking only when each expected ad/day has imported metrics.
    expected_ads = 4 if campaign in CAMPAIGNS else 8
    if ads.count() != expected_ads * days:
        stats['cpa'] = None
    rows = []
    for code, label in CAMPAIGNS.items():
        if campaign in CAMPAIGNS and campaign != code:
            continue
        for ad in sorted(CREATIVES) + ['']:
            s = _metrics(qs.filter(campaign=code, creative=ad),
                         ads.filter(campaign=code, creative=ad))
            if ad and ads.filter(campaign=code, creative=ad).count() != days:
                s['cpa'] = None
            if s['visits'] or s['impressions'] is not None:
                rows.append({'label': label, 'creative': ad or 'Ohne Zuordnung', **s})
    # Website and anonymous redirect totals are independent of consent-based visits.
    # No device/source attribution is possible for these aggregate counters.
    totals = MarketingBookingClickDaily.objects.filter(day__gte=start,day__lte=timezone.localdate())
    if campaign in CAMPAIGNS:
        totals=totals.filter(campaign=campaign)
    grouped={x['campaign']:x['total'] for x in totals.values('campaign').annotate(total=Sum('count'))}
    click_rows=[{'label':label,'count':grouped.get(code,0)} for code,label in CAMPAIGNS.items() if not campaign or campaign==code]
    site_rows=[]
    for src,label in [('ga4','Google Analytics 4'),('jetpack','WordPress / Jetpack')]:
        site=MarketingSiteDaily.objects.filter(source=src,day__gte=start,day__lte=timezone.localdate())
        today=site.filter(day=timezone.localdate()).first()
        a=site.aggregate(views=Sum('views'),events=Sum('events'),sessions=Sum('sessions'),updated=Max('fetched_at'))
        site_rows.append({'label':label,**a,'today_users':today.users if today else None,'today_views':today.views if today else None})
    return render(request, 'booking/marketing_dashboard.html', {
        'stats': stats, 'rows': rows, 'campaigns': CAMPAIGNS.items(),
        'days': days, 'campaign': campaign, 'source': source, 'device': device,
        'error': error, 'imported': request.GET.get('imported') == '1', 'view_only': False,
        'section_title': 'Marketing & Analytics',
        'collection_enabled': getattr(settings, 'MARKETING_ANALYTICS_ENABLED', False),
        'aggregate_clicks': sum(r['count'] for r in click_rows), 'click_rows':click_rows,
        'site_rows':site_rows, 'meta_updated': ads.aggregate(updated=Max('fetched_at'))['updated'],
    })
