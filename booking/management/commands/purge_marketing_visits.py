from django.core.management.base import BaseCommand
from django.utils import timezone
from datetime import timedelta
from booking.models import MarketingVisit


class Command(BaseCommand):
    help = 'Delete consented marketing visit records and booking attribution after 30 days.'

    def handle(self, *args, **options):
        deleted, _ = MarketingVisit.objects.filter(created_at__lt=timezone.now()-timedelta(days=30)).delete()
        self.stdout.write(f'Deleted {deleted} expired records.')
