#!/usr/bin/env bash
source "$(dirname "$0")/book_phase_a_release.sh"
release_id=marketing-aggregate
verify_release_scope() {
  printf '%s\n' "$1" | cmp -s "$tools_dir/aggregate_scope.txt" - || fail_release 'Unexpected scope.'
}
prepare_candidate() {
  django_at "$stage" check || return 1
  django_at "$stage" shell < "$tools_dir/check_aggregate_schema.py" || return 1
  # A verified PostgreSQL backup is mandatory before the additive migration.
  (
    umask 077
    # Match the service's OS identity and use Django's exact connection settings.
    django_at "$stage" shell --no-imports < "$tools_dir/backup_marketing_db.py" > "$snapshot/booking-db.dump" || exit 1
    test -s "$snapshot/booking-db.dump" || exit 1
    pg_restore --list "$snapshot/booking-db.dump" > "$snapshot/booking-db.catalog" || exit 1
    grep -q 'TABLE DATA' "$snapshot/booking-db.catalog" || exit 1
  ) || return 1
  django_at "$stage" migrate booking 0041_marketing_aggregate_clicks --noinput || return 1
  django_at "$stage" shell < "$tools_dir/aggregate_smoke.py"
}
check_live_calendar_asset() {
  curl --compressed --silent --fail --max-time 10 "https://book.a-esthetic.de/static/booking/marketing-booking.js?release=$target" | cmp -s "$app/static/booking/marketing-booking.js" - || return 1
  [[ "$(curl --silent --output /dev/null --write-out '%{http_code}' --max-time 10 https://book.a-esthetic.de/verwaltung/marketing/)" == 302 ]]
}
release_book /opt/aesthetic-book/app /etc/aesthetic-book.env /opt/aesthetic-book/remediation-rollbacks "$(dirname "$0")" "$@"
