## v0.14.5 — Seven-day Dispatcharr Guide

- Guide API accepts up to 168 hours per request (formerly 48).
- Deep Dive loads up to seven days of programs (formerly 24 hours).
- Grid retains its responsive three-hour layout and gains a date picker and next-day navigation.
- **Check imported EPG range** in the Grid Guide reports the earliest and latest stored programs for **active** channels. This helps diagnose when Dispatcharr's exported XMLTV only contains one day, or channels have no TVG-ID match.
- Managed source refresh API now returns the earliest/latest guide timestamps for its channels.
- Does not modify FFmpeg, scheduled recordings, stream playback, channel source settings, or existing database schema.
- Existing guide entries are not automatically expanded: refresh the active managed Dispatcharr source if the range remains short. Be aware that a source refresh replaces its associated guide listings, so make a data backup before refreshing.

# Current release: v0.14.4 clean reset / source reconciliation fixes

Start with **CLEAN_INSTALL.md** for the complete Windows uninstall and clean installation. Built-in M3U and EPG sources are removed. Canceling a pass cancels its scheduled and matching active captures; canceling a job records suppression so a pass does not recreate it. Sources can be disabled, audited, and cache-cleared. All old version notes below are historical and may no longer describe current behavior.

# HarborDVR — Windows IPTV DVR, early prototype (v0.3)

This is a **source-code prototype**, not a finished/production-grade DVR. It has no 700-channel application limit. The HTTP API paginates channels 100 at a time and searches XMLTV programming in SQLite FTS5. It includes M3U import, XMLTV import, browser live viewing with FFmpeg HLS, scheduled recordings, a recordings page, and password login.

## Quick start on Windows

1. Install **Python 3.11 or 3.12** and **FFmpeg**. FFmpeg does not have to be on PATH: set its executable location in the web UI.
2. Extract the ZIP to a normal local folder.
3. Double-click `run_windows.bat`. On first launch it creates a virtual environment, downloads Python dependencies, and starts the server.
4. Open `http://localhost:8090`, choose an administrator password (minimum 12 characters), and sign in.
5. Under **Sources**, add one or more named HTTP(S) M3U URLs with optional XMLTV URLs, then click Refresh for each. XMLTV `channel` values must match the playlist's `tvg-id` to populate guide results.
6. Choose **Discover** to search, **Live TV** to play, or **Guide** to schedule a recording. By default recordings go in `%USERPROFILE%\HarborDVR\recordings`, but you can change the location under **Sources → Server settings**. Set the full path to `ffmpeg.exe` there too. The destination folder must already exist and be writable; UNC network shares are supported when the Windows account running HarborDVR can write to them. Changing the location affects newly started recordings only; existing recording paths are retained.

The Windows terminal must remain open while using this prototype. The app binds to port 8090 on all network interfaces for LAN access; Windows Firewall can block remote access by default. For a test limited to localhost, change `--host 0.0.0.0` to `--host 127.0.0.1` in `run_windows.bat`.

## Windows installer (build on Windows)

1. Install Python, FFmpeg, PyInstaller, and [Inno Setup 6](https://jrsoftware.org/isinfo.php).
2. Run `installer\build_exe.bat` from the extracted source directory.
3. Open `installer\HarborDVR.iss` in Inno Setup and compile. The installer appears under `installer\output\HarborDVR-Setup.exe`.

**Note:** The installer packages the Python app only. FFmpeg still needs to be installed separately. This is a runnable desktop executable and installer *recipe*, not a tested compiled Windows installer. The program runs in a visible window rather than being registered as a Windows service.

## Remote viewing / security

**Recommended:** Install Tailscale on your Windows DVR machine and your remote viewer. Reach the DVR at `http://<tailscale-ip>:8090` **over the private Tailscale network**. This avoids port-forwarding and public access while allowing remote streaming, subject to your provider's rights and connection limits. Keep the DVR's password enabled. Limit Windows Firewall scope to trusted LAN/Tailscale IPs.

**Do not forward port 8090 to the open internet.** The current login implementation is an MVP: no login rate limiting, no multi-user permissions, no CSRF controls, and no built-in HTTPS. Do not put it behind a public domain without adding production-grade security and HTTPS reverse-proxy hardening. Playlist URLs may contain provider credentials; don't share logs or database files casually.

## Important limitations / planned work

- **Sources:** Multiple named M3U playlists with source-specific XMLTV over HTTP(S); manual refresh and removal. Existing legacy-imported channels remain under their earlier source until replaced. **Xtream Codes API not yet implemented**; many providers offer M3U URLs.
- **Manual refresh:** No automatic daily resync yet.
- **Channel identity:** Channel identities are hashed from tvg-id, channel name and URL; reordering is safe, but rotating stream URLs can still change IDs. Better identity reconciliation is planned.
- **Large XMLTV:** Import currently loads the XMLTV document into memory, so very large guide feeds could exhaust RAM; streaming XML parsing and incremental atomic rebuild are next steps.
- **Guide quality:** EPG matching requires matching `tvg-id`; poor provider data reduces search usefulness. Intelligent sports aliases / Team Pass are not in this first build.
- **Playback:** HLS uses copy for video and AAC audio. It cannot fix browser-incompatible video codecs; advanced transcode and adaptive streams are future work. HLS.js is loaded from CDN and needs internet connectivity in the viewer.
- **Recordings:** FFmpeg performs a basic single capture. There are no automatic reconnection/retries, start/end padding, conflict detection, postprocessing, download cleanup, crash recovery, or series rules yet. Interrupted recordings could be partial.
- **Scheduler:** Runs inside the server process, so Windows sleep, app closure and unplanned reboot disrupt recordings. Auto-start as a background Windows service is a later milestone.
- **Remote:** Private-network access through Tailscale is the initial supported plan; public remote exposure is intentionally not provided.
- **Testing:** Linux compilation/import smoke checks only. Windows, TrueNAS shares, and provider streams have not been tested.

## Developer run

`python -m pip install -r requirements.txt`

`python -m uvicorn app.main:app --host 127.0.0.1 --port 8090`

Environment: `HARBORDVR_DATA` changes the data directory; `HARBORDVR_FFMPEG` changes the FFmpeg executable path. Back up the data directory including the SQLite database. The initial app currently trusts supplied M3U/XMLTV URLs; use it only with your own sources on a trusted machine.

## v0.2 changes

Named M3U sources are independent and can each have their own XMLTV EPG. One source refresh no longer deletes other source channels or guide entries. HLS startup diagnostics now include FFmpeg errors when a manifest cannot be created, but do not guarantee playback for incompatible provider streams. Playback uses server-side FFmpeg HLS as before; more robust transcoding and upstream retries remain future work.


### v0.6.1 guide hotfix
Every Grid Guide channel row has its own Watch button, regardless of XMLTV coverage. Empty guide timelines also offer Watch live. This change affects only the web UI.

## v0.7 — Guide polish + recording passes

- Grid: channel logos, per-channel favorite stars (favorites at top), Favorites filter, current-time marker, and EPG-based color accents for sports/movies/news/kids when the guide exposes categories. Existing 25-channel paging remains for performance; fully continuous scrolling is not implemented yet.
- Deep Dive: a Watch selected channel control works even without guide data, and upcoming program rows have Watch/Record options.
- Recording page: Series Pass and Team Pass with a 14-day match preview, and explicit Add/Remove. Match logic currently requires all entered name words to be in the program title, so some EPG name variations will not match. Series/team identity metadata integration is future work.
- The pass sync runs every five minutes while the app runs and upon adding a new pass. Pass deletion leaves already scheduled jobs in place. Matching programs on different channels are scheduled separately. Check recording conflicts manually.
- No changes were made to live FFmpeg launching, the configured recording directory, or M3U source management.

**Upgrade:** Back up the working v0.6.1 folder, extract these application files while preserving the data directory (default `%USERPROFILE%\HarborDVR`), and restart the app. This is a source ZIP, not a compiled Windows installer. Remote connectivity should still use a private network such as Tailscale.


## v0.8 changes
- Recordings: searchable grouped library, status filters, inline MPEG-TS playback (browser-dependent), per-browser resume position, safe database-entry removal (keeps recorded file), existing download/cancel functions remain.
- Persistent player: same live HLS video element moves into a mini-player while navigating tabs; Expand returns it to Live TV and Close stops it. Switching streams replaces existing session.
- Series/Team Pass preview now uses a compact scrollable results list instead of one long line. Pass scheduling behavior unchanged.
- No automatic storage cleanup or transcoding in this version; those need separate testing and controls.


## v0.9 — Sports finder and explicit alternate stream

* Discover → Sports finder: searches upcoming EPG text with aliases for Rays/Lightning and common league names. This is not an external sports schedule service, so missing EPG programs cannot be discovered.
* Live TV → Alternate stream: select a primary channel and manually choose its backup by searching the catalog. The Fallback button switches a playing channel to its configured backup. No automatic matching or silent switching is performed.
* Player Expand opens a theater overlay without navigating to the bottom of Live TV.
* Deep Dive Record/Watch buttons sit together at the right side.
* Keep your existing HarborDVR data directory. Back up before updating.

This release is source code, not a compiled installer, and has not been run against your real IPTV source on Windows.


## v0.10: health monitoring and source refresh

- Under Recordings, Recording Health reports active FFmpeg process state, bytes written, and last observed growth. Warning is diagnostic only: it does **not** terminate or restart a recording.
- Under Sources, select automatic refresh intervals for each managed source (Off, 1, 3, 6, 12, 24 hours). Refreshes run in background; failed refreshes retain error details and retry after the interval.
- Automatic source updates are only available for sources registered under Manage M3U sources, not legacy one-off imports.
- Back up the existing data directory before updating. Database columns are migrated on startup. The Windows DVR must remain running for scheduled source refresh.


## v0.11 additions

- **Organize** tab: create/delete channel collections; search the channel catalog and add/remove memberships; hide unwanted channels. The guide and Live TV filters include custom collections.
- **Possible duplicates**: non-destructive suggestions grouped by identical XMLTV ID, otherwise normalized channel names. Manually hide channels after reviewing them; no merging, deletion, or EPG reassignments.
- **Fallback usability**: Set Fallback popup directly beside Live TV channels; the existing alternate-stream controls and manual switching remain.
- Existing recording jobs are never removed by hiding a channel; hidden channels continue to exist for stream and job resolution.
- Changes to matching and source imports were deliberately avoided.


## v0.11.3 regression hotfix

Fixes v0.11 JavaScript integration regression: Organize functions were incorrectly embedded within a script tag that has an external src, so browsers never executed them. This broke collections and caused the Guide to fail when loading collection filters. No backend, database, recording, playback, or stream logic changes. Preserves the v0.11 data directory. Do not install v0.11.1/v0.11.2 experimental layouts over this patch.


## v0.12 — Conflicts and private remote viewing

- Live TV list stays 100 channels/page, scrolls within approximately 20 visible rows. A per-source Refresh button is available below it.
- Recordings > Recording conflicts: read-only overlap report. Set a reference connection limit to flag overlaps; **no recording will be cancelled or skipped**. A provider may have separate limits for each playlist or account; this is not yet source-aware enforcement.
- Remote access: install Tailscale on Windows host and remote devices, connect both to your private tailnet, and visit `http://<host-tailscale-ip>:8090`. Sign in with HarborDVR password. Do not forward port 8090 on your router or publish it via Funnel.
- This is private-tailnet access, **not** an internet-exposed HTTPS service; security hardening and remote transcoding require later work.
- Back up your existing v0.11.3 application and persistent data before updating. Do not overwrite the user's data directory.

## v0.13 — Profiles, storage, sources, quick recording

- **Profiles:** Use the profile selector in the header. Create additional household viewing profiles in Organize. Each has its own favorite channels and browser-specific recording resume positions. The login, scheduled recordings, and channel collections remain shared. Profiles do *not* provide separate passwords or security isolation.
- **Storage dashboard:** Recordings shows capacity and free space for the configured recording directory plus sizes of files tracked by the recording database. It is not a full filesystem catalog.
- **Manual source refresh:** Playlist Source reload controls are on Sources; Live TV retains its scrollable 100-channel page.
- **Quick Record:** The Grid Guide offers Record beside Watch, including channels without EPG. The mini-player and expanded theater player have a Record button. The popup offers recording the current program where EPG data exists, otherwise a timed recording. The original FFmpeg worker handles every new job, and overlapping active/scheduled jobs for the *same channel* are blocked to avoid duplicates.
- **Public built-in feeds (off by default):** IPTV-org `https://iptv-org.github.io/iptv/index.m3u` and EPGTalk `https://raw.githubusercontent.com/acidjesuz/EPGTalk/master/guide.xml` are separately switchable and independently refreshed every 12 hours while enabled. Their source definitions are shipped, not the large downloaded files. Enable them on Sources. The standalone EPG imports only matching, exact `tvg-id` channel IDs and does not clear existing programs. It does **not** do fuzzy matching yet. Disabling stops future refreshes and does not delete previous imported channels or schedules.

**Upgrade:** Back up your working v0.12 app and your separate HarborDVR data directory before replacing application files. Preserve the data directory containing `dvr.sqlite3` and your existing FFmpeg and recordings settings. This source release is not a Windows installer. Browser-based playback/recording on Windows must still be validated on your hardware.


## v0.13.1 — Plex-friendly recording container

- Newly started scheduled and manual recordings save as `.mkv` (Matroska) instead of `.ts`. FFmpeg copies the existing audio/video streams without re-encoding; quality and CPU cost remain essentially unchanged.
- Existing `.ts` recordings are **not** renamed, converted, or deleted. Their stored database paths and downloads continue to work.
- Download/stream responses now use the correct media type based on each recorded file's extension. Browser playback of `.mkv` still depends on browser codec/container support; Plex generally handles MKV more reliably.
- Plex must point to the HarborDVR recording folder as a library folder and may need a library scan. Proper TV-season/movie matching additionally depends on Plex-compatible title and episode naming; this patch does not change recording classification or metadata.
- For recordings over an SMB share, ensure the recording directory is included in a Plex library and Plex has permission to read it.
- Back up the previous application and data. Preserve your existing data directory when upgrading.

### v0.14.1 hotfix
- Recording history purge now also includes **failed** jobs. The preview, confirmation, and removal are limited to failed/missed/skipped/cancelled/canceled statuses. Completed, scheduled, active recordings, and media files remain untouched.


## v0.14.6: recording padding

Program **Record** opens scheduling options. By default, sports titles suggest 15 minutes early and 120 minutes late; other programs suggest 5 minutes early and 15 minutes late. Each program's choices can be changed before saving. Series Pass receives a conservative default of 5 minutes early and 15 minutes late; Team Pass 15 minutes early and 120 minutes late. The chosen actual start/stop timestamps are written to the existing jobs table. Jobs already recording cannot be extended live: FFmpeg is launched with a fixed `-t`. An in-progress program begins recording at the current time; previous footage cannot be recovered. Existing scheduled jobs are not retroactively changed. Always confirm extra time and storage before scheduling important live events.

## v0.14.7 – Recording extensions and conservative capture retries

* Under Recordings, **Extend** adds 1–360 minutes to an active or scheduled job. New
  FFmpeg recordings no longer use a fixed `-t` value; the monitor consults the
  job's current stop time and gracefully finalizes the MKV at the stop time.
* If a capture exits prematurely or its output stops growing for more than
  120 seconds, the recording monitor retries the *same source* up to three
  times. Each retry writes a **separate** `.recoveryNN.mkv` file beside the
  original. Earlier video is never overwritten. This is not seamless playback:
  recoveries can have gaps, and the individual pieces are not yet merged into
  one file. The extra files can be opened independently in Plex or VLC.
* No automatic alternate-channel failover in this release. Manual fallback and
  playback routing remain unchanged.
* The process monitor runs only while HarborDVR is running. A Windows service
  or machine reboot interrupts active recordings; durable restart recovery is
  still a future feature.
* On an existing installation, already-running FFmpeg jobs cannot acquire the
  new extend behavior retroactively. New recording jobs started after updating
  use it.
* BACK UP your database and working v0.14.6 first. Preserve your data folder,
  recordings, and configured FFmpeg paths when upgrading.


## v0.14.7e — Custom recording times

When selecting a program in Grid Guide, Deep Dive, Discover, or Sports Finder, choose **Custom start/end** in the Record dialog. Set a recording name and exact start/end dates and times in the browser's local timezone. HarborDVR sends exact timestamps to the existing scheduler, without padding or reliance on the upstream EPG block. **Use guide times + padding** remains the default, unchanged. If your device is in a different timezone than the DVR server, use the times shown on your device; they are converted to absolute timestamps by the browser. Recordings selected after their start time begin immediately and cannot recover earlier footage. Conflicting channel recordings are still blocked.

The Grid Guide timeline header now labels full hours only; half-hour program timing remains exact.
