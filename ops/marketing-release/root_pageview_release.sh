#!/usr/bin/env bash
set -euo pipefail
baseline="$1"
candidate="$2"
source "$(dirname "$0")/book_phase_a_release.sh"
release_id=root-pageview
verify_release_scope() {
  printf '%s\n' "$1" | cmp -s <(printf '%s\n' booking/views.py config/settings.py static/booking/meta-pageview.js templates/booking/index.html) -
}
prepare_candidate() {
  django_at "$stage" check
}
check_live_calendar_asset() {
  curl --compressed --silent --fail --max-time 10 \
    "https://book.a-esthetic.de/static/booking/meta-pageview.js?release=$target" |
    cmp -s "$app/static/booking/meta-pageview.js" - || return 1
  [[ "$(curl --silent --output /dev/null --write-out '%{http_code}' --max-time 10 https://book.a-esthetic.de/verwaltung/marketing/)" == 302 ]]
}
app=/opt/aesthetic-book/app
env_file=/etc/aesthetic-book.env
backups=/opt/aesthetic-book/remediation-rollbacks
[[ "$baseline" =~ ^[0-9a-f]{40}$ && "$candidate" =~ ^[0-9a-f]{40}$ ]]
if grep -Eq '^[[:space:]]*(export[[:space:]]+)?BOOKING_META_PAGEVIEW_ENABLED=' "$env_file"; then
  fail_release 'Conflicting feature setting; no change applied.'
  exit 1
fi
# Existing guarded release checks pinned baseline, preserves static assets,
# and rolls back automatically on errors. No migration or database writes.
release_book "$app" "$env_file" "$backups" "$(dirname "$0")" "$baseline" "$candidate"
exec 9>"$backups/release.lock"
flock -n 9
[[ "$(git -C "$app" rev-parse HEAD)" == "$candidate" ]]
dropdir=/etc/systemd/system/aesthetic-book.service.d
dropin="$dropdir/71-booking-meta-pageview.conf"
[[ ! -L "$dropdir" && ! -L "$dropin" && ! -e "$dropin" ]]
install -d -m 0755 "$dropdir"
snapshot="$(mktemp -d "$backups/root-pageview-activation.XXXXXXXX")"
rollback_activation() {
  result=$?
  if (( result != 0 )); then
    rm -f -- "$dropin"
    systemctl daemon-reload
    systemctl restart aesthetic-book
    printf '%s\n' 'PAGEVIEW_ACTIVATION_ROLLED_BACK' >&2
  fi
}
trap rollback_activation EXIT
printf '[Service]\nEnvironment=BOOKING_META_PAGEVIEW_ENABLED=1\n' > "$snapshot/desired.conf"
install -m 0644 "$snapshot/desired.conf" "$dropin"
systemctl daemon-reload
systemctl restart aesthetic-book
healthy=0
for attempt in {1..12}; do
  if systemctl is-active --quiet aesthetic-book &&
     curl --silent --fail --max-time 8 https://book.a-esthetic.de/api/health/ >/dev/null; then
    healthy=1
    break
  fi
  sleep 2
done
[[ "$healthy" == 1 ]]
curl --silent --fail --max-time 10 -H 'Cache-Control: no-cache' https://book.a-esthetic.de/ > "$snapshot/root.html"
grep -q 'id="booking-meta-consent"' "$snapshot/root.html"
grep -q 'data-meta-allow' "$snapshot/root.html"
grep -q 'id="details-form"' "$snapshot/root.html"
grep -Eq 'marketing-booking(\.[0-9a-f]{12})?\.js' "$snapshot/root.html"
grep -Eq 'meta-pageview(\.[0-9a-f]{12})?\.js' "$snapshot/root.html"
curl --compressed --silent --fail --max-time 10 \
  "https://book.a-esthetic.de/static/booking/meta-pageview.js?release=$candidate" |
  cmp -s "$app/static/booking/meta-pageview.js" -
trap - EXIT
printf 'BOOKING_META_PAGEVIEW_ENABLED=1\nBOOK_RELEASE=%s\n' "$candidate"
