#!/usr/bin/env bash
set -euo pipefail
baseline="$1"
candidate="$2"
[[ "$baseline" =~ ^[0-9a-f]{40}$ && "$candidate" =~ ^[0-9a-f]{40}$ ]]
source "$(dirname "$0")/book_phase_a_release.sh"
release_id=public-pixel
verify_release_scope() {
  local path
  while IFS= read -r path; do
    case "$path" in
      booking/public_marketing.py|booking/urls.py|booking/test_public_information_pixel.py|\
      config/settings.py|templates/booking/public_information.html|\
      static/booking/public-information-pixel.js|\
      .github/workflows/activate-public-meta-pixel.yml|scripts/activate_public_meta_pixel.sh) ;;
      *) fail_release "Unexpected release file: $path"; return 1 ;;
    esac
  done <<< "$1"
}
prepare_candidate() {
  django_at "$stage" check
}
check_live_calendar_asset() {
  curl --compressed --silent --fail --max-time 10 \
    "https://book.a-esthetic.de/static/booking/public-information-pixel.js?release=$target" |
    cmp -s "$app/static/booking/public-information-pixel.js" -
}
app=/opt/aesthetic-book/app
env_file=/etc/aesthetic-book.env
backups=/opt/aesthetic-book/remediation-rollbacks
[[ -f "$env_file" && ! -L "$env_file" ]]
if grep -Eq '^[[:space:]]*(export[[:space:]]+)?PUBLIC_INFORMATION_PIXEL_ENABLED=' "$env_file"; then
  fail_release 'Conflicting feature setting in existing environment file; no deployment attempted.'
  exit 1
fi
if [[ "$(git -C "$app" rev-parse HEAD)" != "$candidate" ]]; then
  release_book "$app" "$env_file" "$backups" "$(dirname "$0")" "$baseline" "$candidate"
fi
# Activate only the tested public page. Do not write to the booking database,
# change the existing environment file or send any synthetic Meta events.
exec 9>"$backups/release.lock"
flock -n 9
[[ "$(git -C "$app" rev-parse HEAD)" == "$candidate" ]]
[[ -z "$(git -C "$app" status --porcelain --untracked-files=no)" ]]
dropdir=/etc/systemd/system/aesthetic-book.service.d
dropin="$dropdir/70-public-meta-pixel.conf"
[[ ! -L "$dropdir" && ! -L "$dropin" ]]
install -d -m 0755 "$dropdir"
snapshot="$(mktemp -d "$backups/public-pixel-activation.XXXXXXXX")"
printf '[Service]\nEnvironment=PUBLIC_INFORMATION_PIXEL_ENABLED=1\n' > "$snapshot/desired.conf"
had_previous=0
if [[ -f "$dropin" ]]; then
  cmp -s "$dropin" "$snapshot/desired.conf" || fail_release 'Existing activation override differs; not overwritten.'
  cp -a "$dropin" "$snapshot/previous.conf"
  had_previous=1
fi
rollback_activation() {
  result=$?
  if (( result != 0 )); then
    if (( had_previous )); then
      cp -a "$snapshot/previous.conf" "$dropin"
    else
      rm -f -- "$dropin"
    fi
    systemctl daemon-reload
    systemctl restart aesthetic-book
    printf '%s\n' 'Activation failed; previous feature setting restored.' >&2
  fi
}
trap rollback_activation EXIT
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
curl --silent --fail --max-time 10 -H 'Cache-Control: no-cache' https://book.a-esthetic.de/ > "$snapshot/public.html"
grep -q 'id="allow-public-pixel"' "$snapshot/public.html"
grep -q 'public-information-pixel.js' "$snapshot/public.html"
! grep -q 'id="details-form"' "$snapshot/public.html"
curl --silent --fail --max-time 10 https://book.a-esthetic.de/termin-buchen/ > "$snapshot/booking.html"
grep -q 'id="details-form"' "$snapshot/booking.html"
! grep -q 'public-information-pixel.js' "$snapshot/booking.html"
curl --compressed --silent --fail --max-time 10 \
  "https://book.a-esthetic.de/static/booking/public-information-pixel.js?release=$candidate" |
  cmp -s "$app/static/booking/public-information-pixel.js" -
trap - EXIT
printf 'PUBLIC_PIXEL_ENABLED=1\nBOOK_RELEASE=%s\n' "$candidate"
