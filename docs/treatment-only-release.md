# A+ Esthetic treatment-only release · 2026-12-29

Production preflight [52497527487](https://github.com/hsdarestani/book/actions/runs/52497527487) confirmed c6dfa53089d9750bb701e344b49c00f00e40aa71 active and standalone. Branch fix/book-treatment-only-20261229 starts at that SHA. Preserve server edits to static/booking/app.js, static/booking/meta-pageview.js and templates/booking/index.html by checksum. Main 64dcc556 differs in 103 files. Its calendar commit c3e804d has no subsequent application changes on main. Keep the more complete standalone implementation and its guards, including nested periods and notes. Do not deploy main.

Mobile a56b3394 reads data.buffers. Its bundled service editor always displays Puffer. Ignore writes and return zero. No mobile changes or jobs.

Pending implementation, private duration audit, exact-revision regression and browser runs, guarded release with encrypted PostgreSQL backup and isolated restore, authenticated acceptance. Production is unchanged. Record run links and outcome here.

Rollback before data changes uses the existing locked calendar release trap to return to the baseline, restore staticfiles and restart Book. After shortening a reservation never restore blindly over newer bookings. Stop writes and compare the private audit with the backup and intervening bookings before any selective restoration.

## Candidate checkpoint

Implementation complete. The [read-only audit](https://github.com/hsdarestani/book/actions/runs/52497887492) found 1,228 appointments. Release one verified 5-minute tail, retain 1 exact interval, 1,203 imported or external spans (6 upcoming) and 23 missing snapshots (none upcoming). Clear 14 service defaults. The apply operation must match digest 61337fd55add28a71c079b2b308f80e7bf33542add4b07caf41c7a610838f690 under lock. Keep per-record review data private. No schema changes.

First candidate cd2a09cb passed local offline regression (451 tests, 14 skipped), PostgreSQL, Chromium at 390/1366/1920 and the iPhone, staff and sync checks. The mobile timeline function from a56b3394 rendered zero buffer elements using synthetic Android and iPhone client responses. A control response with a buffer rendered a band. No physical device testing. The legacy appointment editor uses a fixed 15-minute control. Book accepts adjacent off-grid starts and returns them in availability. The private Office Sync 1.0 catalog uses string zero because that consumer substitutes ten for numeric zero.

Recheck all four workflows on the final revision including the no-provider response and Office Sync regression. Use the existing standalone release pattern from 50e979c and authenticated fixture from e065dd5. Checkpoint updates after pinning the candidate go on ops/book-treatment-only-20261229. No main merge or mobile release.
