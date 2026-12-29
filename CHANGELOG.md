# Changelog

## 0.15.2 — Stability & Dashboard
- Home dashboard with live health, guide horizon, next recordings, storage and source status.
- Reconcile stale recording jobs after server shutdown (retain any partial files; no automatic capture restart); recover scheduler loop after exceptions.
- Cancel stranded scheduled jobs before source archival; protect missing-media purge against unavailable folders.
- On-demand SQLite backup and allowlisted diagnostic export.
- No database schema changes or recording/guide UI redesign.

## 0.15.1 — Built-in updater preview
- Stable GitHub release checking and an Updates tab.
- Local Windows-only user-approved installation; SHA-256 verified new and previous installers.
- Scheduler interlock, live-view protection and 30-minute recording safety window.
- SQLite online backup; offline isolated health probe; previous installer rollback if setup or probe fails.
- No schema changes. First release with updater must be installed manually.

## 0.15.0 — Windows distribution preview
- Git-ready source tree, dedicated documentation, .gitignore, version file.
- Windows launcher checks FFmpeg and reserves the selected port before database initialization; single-instance mutex on Windows.
- Per-user Inno Setup recipe with optional sign-in startup, Start menu links, and non-destructive uninstall. Frozen runtime includes Python; FFmpeg remains external.
- GitHub Windows build, installer smoke tests, and tag-triggered release workflow.
- No changes to the 0.14.7e DVR engine or web UI; no new database schema or feeds.
- Built-in updater, pre-login Windows service, Docker: deferred.

Earlier releases: docs/RELEASE_HISTORY.md.
