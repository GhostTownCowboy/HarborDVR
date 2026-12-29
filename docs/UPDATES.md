# HarborDVR Windows updates (0.15.1+)

Install 0.15.1 manually from the release installer; 0.15.0 has no updater. Stop the old server after active recordings finish. Use the same Windows account and install folder. Once installed, open http://localhost:8090 and sign in.

## Using the updater

- Open Updates. Stable release information is checked on sign-in and every six hours while the portal remains open. Check for updates refreshes the cached result (at most once per minute). Only GhostTownCowboy/HarborDVR official stable releases with a Windows setup executable and SHA256SUMS.txt can be offered.
- The current version and a link to the release notes are shown. Source and portable versions may check but cannot auto-install.
- On the Windows DVR machine, use localhost, not a remote IP or reverse proxy. Confirm Download and install.
- The updater stages both the selected newer setup and the current version's setup while the DVR continues running. Both must match the published SHA-256 checksums. If either release asset is unavailable, installation stops. The checksum detects corruption or mismatch; it is not cryptographic publisher authentication beyond HTTPS and the trusted GitHub repository. Releases remain unsigned.
- HarborDVR checks active captures, recording recovery, live TV and upcoming recordings within 30 minutes before staging, again immediately before shutdown, and checks the database again after shutdown. Stop playback and wait up to two minutes for the idle HLS process if necessary. A stale recording status also blocks an update. Do not start a recording or schedule new imminent work during an update. The 30-minute window is a conservative allowance, not a guarantee of how long a stalled Windows installer may take.
- A copied updater runtime runs outside the installed application directory and waits for the old process to exit. It creates a consistent SQLite backup (including committed WAL data), runs Windows Setup in place, then checks the new executable and web endpoint with a disposable copy of the database, without any DVR worker. The actual database and recorded media are not replaced. Startup shortcut preference and launch port are preserved.
- If Setup or the offline health check fails, the updater tries to reinstall the verified previous setup before restarting. A subsequent failure starting the actual production server is reported if detected; do not automatically overwrite the real database, as changes may have occurred.

## Recovery

The data directory (default %USERPROFILE%\HarborDVR, or HARBORDVR_DATA) contains updates\status.json, per-attempt folders with the backup dvr.sqlite3, previous and new installers, Setup logs, probe logs, and copied runtime. These files may include private source credentials and must not be shared or committed to Git. Retain backups until the new version is working, then remove old completed attempt folders manually when no updater is running.

If the server is offline after the update, wait for Setup to finish first. Review updates\status.json and install/rollback logs. If an installer is still running, do not interrupt or start another. If the updater has crashed and no HarborDVR updater or Windows Setup process remains, remove only updates\in-progress.json, and start HarborDVR from Start. If needed reinstall the previous verified setup from the attempt folder. Never delete the real database or media to roll back the application. Restore a database snapshot only after stopping the server and making a separate backup of the current database, and only when explicitly needed.

This preview preserves the existing database schema; future release migrations require separate compatibility testing. The tested Windows pipeline covers the installer and updater probe capability; an end-to-end update between two public releases requires a later release and remains to be validated.
