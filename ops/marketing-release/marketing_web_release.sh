#!/usr/bin/env bash
source "$(dirname "$0")/book_phase_a_release.sh"
release_id=marketing-web
verify_release_scope() {
  printf '%s\n' "$1" | cmp -s "$tools_dir/marketing_scope.txt" - || fail_release 'Unexpected scope.'
}
prepare_candidate() {
  django_at "$stage" check || return 1
  django_at "$stage" shell < "$tools_dir/check_marketing_schema.py" || return 1
  # A verified PostgreSQL backup is mandatory before the additive migration.
  (
    umask 077
    set -ae
    source "$env_file"
    [[ "${DB_ENGINE:-}" == postgresql ]]
    export PGDATABASE="${DB_NAME:-aestheticbook}" PGUSER="${DB_USER:-aestheticbook}" PGPASSWORD="${DB_PASSWORD:-}"
    export PGHOST="${DB_HOST:-}" PGPORT="${DB_PORT:-}"
    pg_dump --format=custom --no-owner --no-acl > "$snapshot/booking-db.dump"
    test -s "$snapshot/booking-db.dump"
    pg_restore --list "$snapshot/booking-db.dump" > "$snapshot/booking-db.catalog"
    grep -q 'TABLE DATA' "$snapshot/booking-db.catalog"
  ) || return 1
  django_at "$stage" migrate booking 0040_marketing_analytics --noinput || return 1
  django_at "$stage" shell < "$tools_dir/book_phase_a_smoke.py"
}
check_live_calendar_asset() {
  curl --compressed --silent --fail --max-time 10 "https://book.a-esthetic.de/static/booking/marketing-booking.js?release=$target" | cmp -s "$app/static/booking/marketing-booking.js" - || return 1
  [[ "$(curl --silent --output /dev/null --write-out '%{http_code}' --max-time 10 https://book.a-esthetic.de/verwaltung/marketing/)" == 302 ]]
}
release_book /opt/aesthetic-book/app /etc/aesthetic-book.env /opt/aesthetic-book/remediation-rollbacks "$(dirname "$0")" "$@"
