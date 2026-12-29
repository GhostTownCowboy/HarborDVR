# HarborDVR

**Your TV, your rules.** HarborDVR is a self-hosted IPTV DVR for Windows with live TV, an electronic program guide, scheduled recordings, and a recording library. No subscription to HarborDVR is required; bring your own authorized IPTV sources and FFmpeg.

**Current version:** 0.15.2 (Stability & Dashboard). Live system overview, recording scheduler recovery, source-removal safety and protected maintenance actions. Includes the opt-in Windows updater.

## Features

- Multiple M3U playlists and XMLTV guide feeds; only active sources appear in the guide.
- Grid Guide, Deep Dive, search, live TV, collections and viewing profiles.
- Manual, scheduled, series and team recordings; custom start/end times, padding, extensions and conservative recording retries.
- MKV recording, storage reporting, conflict warnings and history cleanup.
- Browser control on your trusted LAN or a private network.
- Home dashboard with recording, guide, source, storage and scheduler health.
- On-demand SQLite backup and sanitized diagnostic export.
- Windows installer and [in-app updater](docs/UPDATES.md) for future stable releases.

## Install on Windows

1. On the [GitHub Releases page](https://github.com/GhostTownCowboy/HarborDVR/releases), download the Windows setup executable **when a release has been built and published**. Source ZIPs are not compiled installers.
2. If upgrading, wait for active recordings to finish, stop the previous server, and back up the data directory (see [Windows guide](docs/WINDOWS.md)).
3. Run the setup executable as the same Windows user who ran the original DVR. It includes the Python runtime; no separate Python installation is required. FFmpeg is still required for recording and live playback; your existing installation can be reused.
4. Choose whether to start automatically when you sign in. Open **HarborDVR → Start HarborDVR** if it is not already running.
5. Visit [http://localhost:8090](http://localhost:8090). On a new installation, create a password. In **Sources**, set your FFmpeg executable and recording folder, then add your own playlist and guide sources.

The installer leaves existing user data where it is. By default application files are installed in `%LOCALAPPDATA%\Programs\HarborDVR`; the database remains at `%USERPROFILE%\HarborDVR\dvr.sqlite3`. The existing `HARBORDVR_DATA` environment variable takes precedence. Do not use the application install folder as a persistent data folder.

## Source installation / development

Install Python 3.12 and FFmpeg. Extract the source to a directory separate from your data. Run `run_windows.bat` to create a virtual environment, install dependencies on first run, and start HarborDVR.

For development on another platform:

```sh
python -m venv .venv
# Activate the virtual environment first.
python -m pip install -r requirements.txt
python launcher.py --host 127.0.0.1
```

`python launcher.py --check` prints the effective data folder and FFmpeg detection without initializing the DVR or changing the database. `--version` prints the release version.

## Build and publish

See [Windows build and release instructions](docs/WINDOWS.md). GitHub Actions builds and smoke-tests the Windows executable and installer on Windows; a manual workflow run makes downloadable artifacts, while a `v0.15.2` tag publishes an installer and SHA-256 checksum after tests pass. No release has been published by this source archive itself.

## Security and data

HarborDVR is intended for a trusted private network. Do not expose TCP 8090 directly to the Internet. The app does not include full public-hosting hardening, built-in TLS or multi-user security isolation. Remote access should use a private VPN such as Tailscale. Provider URLs, recordings, SQLite databases and logs may contain private information: never commit them to Git.

The startup option runs at Windows sign-in under your user account, not as a pre-login service. Leave the server running; avoid sleep while recordings are scheduled. FFmpeg and mapped network shares must be available to that account. The web player relies on HLS.js from a CDN.

## Roadmap

- 0.16.0: Docker and Compose packaging.
- Future: unattended Windows service mode with explicit service-account and UNC share configuration.

The installer is unsigned in this preview. Windows may show a publisher warning. Verify the origin and release checksum before running it.

[Historical release notes](docs/RELEASE_HISTORY.md) · [Windows guide](docs/WINDOWS.md) · [License status](docs/LICENSE_STATUS.md)
