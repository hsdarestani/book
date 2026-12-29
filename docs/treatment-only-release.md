# A+ Esthetic · Treatment-only release · 29 December 2026

**Live and accepted.** Book is running [8b1df52f30bb68f55e70d24d2b67303f7389a4ef](https://github.com/hsdarestani/book/commit/8b1df52f30bb68f55e70d24d2b67303f7389a4ef). The release ref is `release/book-treatment-only-20261229`. Use that revision for the next standalone release. This operations branch contains the final checkpoint and acceptance workflow only. Do not deploy the operations branch.

## Source and scope

[Server preflight](https://github.com/hsdarestani/book/actions/runs/52497527487) confirmed c6dfa53089d9750bb701e344b49c00f00e40aa71 in standalone mode. Implementation branch `fix/book-treatment-only-20261229` was created at that SHA. Main 64dcc556 differs from the original live tree in 103 files. Its only change after c3e804d is the standalone release workflow. The live branch already includes the corresponding calendar behavior plus reliability fixes. Preserved the standalone application and reconciled buffer changes there. No main deployment or merge. Check for divergence before any future main release.

Commits 1a3e3047, 1cd40495, ae29e68e, cd2a09cb and 8b1df52f cover the initial checkpoint, snapshot audit, scheduling and calendar changes, regression suite and legacy compatibility. No mobile repository changes, build or submission actions. No changes to BE DIFFERENT or A+ Solution.

## Data reconciliation

[Read-only audit](https://github.com/hsdarestani/book/actions/runs/52497887492) covered 1,228 appointments. Only local records with a consistent stored treatment snapshot were eligible. The change digest 61337fd55add28a71c079b2b308f80e7bf33542add4b07caf41c7a610838f690 matched on the restored copy and again under database locks.

| Classification | Count | Upcoming at cutover | Action |
|---|---:|---:|---|
| Local snapshot with excess time | 1 | 1 | End moved five minutes earlier, revision refreshed |
| Local exact duration | 1 | 1 | Unchanged |
| External or imported | 1,203 | 6 | Full stored interval retained |
| No treatment snapshot | 23 | 0 | Full stored interval retained |

Cleared 14 nonzero service settings. Final audit found two exact local appointments, no remaining eligible changes and no nonzero service settings. No schema changes. The private encrypted plan contains internal review IDs and categories. Do not copy patient data into GitHub. Any later shortening of a retained interval requires independent treatment evidence. Never infer it from today's catalog.

## Verification

- [Full Django and iPhone regression](https://github.com/hsdarestani/book/actions/runs/52498955215) ran 452 tests, 14 skipped, zero failures.
- [PostgreSQL and Chromium](https://github.com/hsdarestani/book/actions/runs/52498955329) passed 174 tests plus browser acceptance at 390, 1366 and 1920 pixels. Confirmed treatment geometry, free gap, light-yellow notes, overlap layout and absence of buffer controls.
- [Staff workspace](https://github.com/hsdarestani/book/actions/runs/52498955356) passed 44 PostgreSQL tests including concurrency. [Synchronization safety](https://github.com/hsdarestani/book/actions/runs/52498955237) passed 27 tests. Counts overlap. Tests use synthetic data, mocked HTTP and loopback-only sockets after the first local run was stopped for a legacy outbound request.
- [Production deployment](https://github.com/hsdarestani/book/actions/runs/52499296463) verified the encrypted dump round trip and isolated PostgreSQL restoration, rehearsed the cutover, compared protected fields, retained the three local website edits and confirmed standalone mode. The first restart probe returned 502. Retry and subsequent health checks succeeded. A rolled-back live transaction booked 14:30–15:00 and 15:00–15:30 and rejected 14:45 and a manually blocked 15:30. Production code and publicly served calendar assets matched.
- [Authenticated acceptance](https://github.com/hsdarestani/book/actions/runs/52499420613) confirmed the deployed SHA, empty buffers on the staff relay, direct Book and web calendar handler, zero catalog settings after a legacy attempt to set 60 minutes, overlap rejection, independent nested editing, deletion, replay and cleanup of synthetic records and actor. SimplyBook remains disconnected.
- Tested the shared calendarTimeline renderer from mobile a56b3394efe339018c556816c69767b9f12d3224 against synthetic Book app-admin responses under Android and iPhone user agents. No bands rendered. A positive control rendered a band. No physical devices used. The bundled Puffer input still displays zero and cannot enable buffers. The bundled editor retains its 15-minute input step. Book offers off-grid adjacent starts. Office Sync 1.0 receives the string zero on its private catalog to avoid its numeric-zero fallback.

## Recovery

1. Use the existing Book production release lock and pause booking writes before any reversal. Verify HEAD, preserve current edits and create a fresh verified backup. Find this release under the private calendar-releases directory using the deployment log, previous-revision and plan digest. Preserve postgres.dump.enc, duration-plan.json.enc, staticfiles.before and preserved-files.sha256.
2. Prefer a forward fix. If a rollback is necessary, restore the dump to a separate private PostgreSQL instance. Reconcile the single end time and 14 service values against the encrypted plan and intervening changes. Abort on changed appointments, start times, overlapping bookings, blocks or concurrent edits. Never overwrite the live database with an old dump.
3. For an authorized full reversal, restore only confirmed unchanged values transactionally under locks. Switch Book to the original verified SHA with the guarded calendar process, verify the three local checksums, restore matching static files and restart aesthetic-book. A full rollback restores prior buffer behavior. Verify standalone mode, health, authentication, conflicts and mobile readback before resuming writes.

No deployment tasks remain. The retained records need review only if additional reliable evidence becomes available. Hiding bundled controls is outside this backend-only release.
