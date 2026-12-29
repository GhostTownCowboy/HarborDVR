# Changelog

## 0.15.0 — Windows distribution preview
- Git-ready source tree, dedicated documentation, .gitignore, version file.
- Windows launcher checks FFmpeg and reserves the selected port before database initialization; single-instance mutex on Windows.
- Per-user Inno Setup recipe with optional sign-in startup, Start menu links, and non-destructive uninstall. Frozen runtime includes Python; FFmpeg remains external.
- GitHub Windows build, installer smoke tests, and tag-triggered release workflow.
- No changes to the 0.14.7e DVR engine or web UI; no new database schema or feeds.
- Built-in updater, pre-login Windows service, Docker: deferred.

Earlier releases: docs/RELEASE_HISTORY.md.
