# A+ Esthetic treatment-only release · 2026-12-29

Production preflight [52497527487](https://github.com/hsdarestani/book/actions/runs/52497527487) confirmed c6dfa53089d9750bb701e344b49c00f00e40aa71 active and standalone. Branch fix/book-treatment-only-20261229 starts at that SHA. Preserve server edits to static/booking/app.js, static/booking/meta-pageview.js and templates/booking/index.html by checksum. Main 64dcc556 differs in 103 files. Its calendar commit c3e804d has no subsequent application changes on main. Keep the more complete standalone implementation and its guards, including nested periods and notes. Do not deploy main.

Mobile a56b3394 reads data.buffers. Its bundled service editor always displays Puffer. Ignore writes and return zero. No mobile changes or jobs.

Pending implementation, private duration audit, exact-revision regression and browser runs, guarded release with encrypted PostgreSQL backup and isolated restore, authenticated acceptance. Production is unchanged. Record run links and outcome here.

Rollback before data changes uses the existing locked calendar release trap to return to the baseline, restore staticfiles and restart Book. After shortening a reservation never restore blindly over newer bookings. Stop writes and compare the private audit with the backup and intervening bookings before any selective restoration.
