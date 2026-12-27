# Standalone booking cutover

This procedure keeps the existing SimplyBook data and credentials available for audit and rollback. It must run during an owner-approved release window.

## Preconditions

- The reconciliation report has no unresolved future appointment, customer, service, owner, status, or calendar discrepancy.
- The production database backup and encrypted SimplyBook export have been verified by restoring them to an isolated environment.
- The standalone acceptance suite passes with SimplyBook unavailable.
- The release checkout has passed the guarded deployment workflow and the live health check.

## Cutover

1. Acquire the production release lock and record the current checkout and environment file checksums in the private rollback directory.
2. Run the final read-only reconciliation and process every `blocked`, `queued`, `sending`, and `review` appointment. Do not retry an uncertain outbound write.
3. Prevent new public bookings in SimplyBook while retaining read access for the final audit.
4. Set `BOOKING_OPERATING_MODE=standalone` in `/etc/aesthetic-book.env` and restart `aesthetic-book.service`.
5. Disable and stop every SimplyBook timer and service, including `aesthetic-simplybook-sync.timer` and any legacy migration timer. Mask them for the release window so a stale timer cannot restart.
6. Confirm the local web, app, admin, email cancellation, reminder, and calendar flows with synthetic records only. Confirm Sunday direct API requests return no available slot and cannot create an appointment.
7. Record appointment and customer counts, error rates, response times, and the disabled timer states in the release log.

## Rollback

Rollback is allowed only after preserving the post-cutover database and listing appointments created or changed after the cutover timestamp.

1. Stop the booking service and restore the previous environment file and checkout from the private rollback snapshot.
2. Restore the post-cutover appointment delta into the legacy calendar by reviewed, stable external ID only. Never replace the local database with the pre-cutover dump because that would erase new local bookings.
3. Restart the booking service, re-enable the SimplyBook timer only after the delta reconciliation is complete, and verify health, appointment counts, and conflict checks.
4. Keep the SimplyBook export, database backups, and release logs private and encrypted. Do not delete the SimplyBook account or revoke credentials as part of rollback.
