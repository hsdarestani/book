from django.core.files.uploadedfile import SimpleUploadedFile
from booking.marketing_views import _import_csv
from booking.models import MarketingAdDaily
from django.db.models import Sum
_import_csv(SimpleUploadedFile('meta_daily.csv', "day,campaign,creative,spend,impressions,clicks\n2026-12-02,ae_dec26_c01,a01,2.17,352,29\n2026-12-02,ae_dec26_c01,a02,0.05,7,0\n2026-12-02,ae_dec26_c01,a03,0,2,0\n2026-12-02,ae_dec26_c01,a04,1.13,219,7\n2026-12-02,ae_dec26_c02,a01,2.63,337,45\n2026-12-02,ae_dec26_c02,a02,1.01,117,14\n2026-12-02,ae_dec26_c02,a04,0.08,16,1\n".encode('utf-8'), content_type='text/csv'))
q=MarketingAdDaily.objects.filter(day='2026-12-02')
assert q.count()==7
print('META_AGGREGATE_IMPORT_OK',q.count(),q.aggregate(spend=Sum('spend'),impressions=Sum('impressions'),clicks=Sum('clicks')))
