# HarborDVR 0.15.1 — Windows installation and GitHub releases

## Preserve your current installation

1. While HarborDVR is running, check **Sources > Server settings** and note the FFmpeg and recording paths. Verify no active or imminent recording.
2. Stop the existing server normally (Ctrl+C in the original terminal). Close any other scheduled task or service used to run the old version. Wait for FFmpeg recordings to finish before stopping. Do not terminate unrelated FFmpeg processes.
3. Find your existing data folder. Unless HARBORDVR_DATA is set, this is the HarborDVR folder under the profile of the account that ran the server. For example, in PowerShell:

   ```powershell
   $data = if ($env:HARBORDVR_DATA) { $env:HARBORDVR_DATA } else { Join-Path $env:USERPROFILE 'HarborDVR' }
   $data
   Test-Path (Join-Path $data 'dvr.sqlite3')
   ```

   If the test returns False for an existing installation, locate the correct database before continuing. If the old server used a custom HARBORDVR_DATA set only in a terminal, persist it as a user environment variable before opening Setup from a new session. Do not point a new installation at an empty data directory by mistake.

4. Back up the stopped database and SQLite sidecars to a new folder outside the data and application folders. This command does not copy or delete recorded media.

   ```powershell
   $db = Join-Path $data 'dvr.sqlite3'
   if (-not (Test-Path -LiteralPath $db -PathType Leaf)) { throw 'Existing DVR database not found; stop and locate it.' }
   $backup = Join-Path $env:USERPROFILE ('HarborDVR-DB-Backup-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
   New-Item -ItemType Directory -Path $backup -ErrorAction Stop | Out-Null
   foreach ($name in 'dvr.sqlite3','dvr.sqlite3-wal','dvr.sqlite3-shm') {
     $file = Join-Path $data $name
     if (Test-Path -LiteralPath $file) { Copy-Item -LiteralPath $file -Destination $backup -ErrorAction Stop }
   }
   Write-Host "Database backup: $backup"
   ```

   Preserve your old source folder until the new release works. Keep media on the existing recording share. Never restore just one SQLite file over a live database.

5. Run the new installer as the same user (do not switch accounts). Install to the offered application directory, separate from the existing data. Start HarborDVR and sign in with your existing password. Check your active sources, guide, passes, job history, and FFmpeg / recordings path. The same database is used in place; no migration of recorded media is performed.

## Installed server

- Start menu: HarborDVR > Start HarborDVR, then HarborDVR Web Portal.
- The server runs in a minimized console; keep it open while recordings are scheduled. To stop, restore the console and press Ctrl+C after recordings finish.
- The optional Startup shortcut starts the server when this user signs in to Windows. It does not run before login, after sign-out, or when the computer is sleeping. A Windows service is a separate future milestone.
- A local named mutex blocks a second installed launcher in the same Windows session and blocks Setup/uninstall while it is running. The launcher also reserves the listening port before it imports the DVR, protecting against a duplicate server on that port. Old source versions do not use the mutex; stop those manually.
- Port 8090 remains bound to the LAN by default, as in prior builds. No firewall rule is opened by Setup. To run locally only, start the executable from PowerShell with `--host 127.0.0.1`.
- External FFmpeg is checked on startup. Use Sources > Server settings to choose the full path if not found. Your FFmpeg installation (e.g. D:\FFMPEG\bin\ffmpeg.exe) and mapped Z: drive are not altered. If a drive mapping is unavailable at sign-in, reconnect it before recordings begin or use a UNC path accessible to the same user.
- Diagnostic without starting the DVR:

   ```powershell
   & "$env:LOCALAPPDATA\Programs\HarborDVR\HarborDVR.exe" --check
   ```

## Uninstall / rollback

Wait for recordings to finish, stop the server, and uninstall from Windows Installed Apps. The uninstaller removes installed files and shortcuts (including its startup shortcut). It does not delete existing data, settings, or media. A manual clean reset is a separate destructive operation; see CLEAN_INSTALL_WINDOWS.md and confirm the actual data folder before removing anything.

To roll back the program, stop/uninstall the new package, then run the previous source folder against the original data directory. This release does not change the DVR schema compared with 0.14.7e. Keep the backup in case you need it; restoring a database would discard changes made after it was taken. Do not run two servers against the same database.

## Put the release on GitHub (GitHub Desktop)

1. Open the HarborDVR repository in GitHub Desktop and choose Repository > Show in Explorer.
2. Extract this archive elsewhere. Copy the **contents** inside its HarborDVR folder into the repository root, not the folder itself. Do not overwrite the hidden .git directory.
3. Review the Changes tab. You should see README.md, VERSION, launcher.py, app/, installer/, docs/, tests/, .github/ and .gitignore. Do not commit a database, virtual environment, recording, log, credentials or playlist containing credentials.
4. Commit to main with summary `v0.15.1 - Windows distribution` and Push origin.
5. On GitHub, open Actions > Windows distribution > Run workflow > main. A successful run artifacts section contains the built installer, checksum, and portable executable ZIP. First validate locally from this artifact before creating a public release.
6. When ready to publish, use GitHub Desktop: open **History**, right-click the successful build commit, select **Create Tag**, enter `v0.15.1`, then return to Changes and **Push origin**. Alternatively, create and push the tag from a shell in the repository root.

   ```powershell
   git tag v0.15.1
   git push origin v0.15.1
   ```

   The Windows workflow builds, tests, and creates a GitHub Release with the installer and checksum if successful. The release version must match VERSION. If the tag already exists, do not force-update it; choose a new release version after reviewing changes.

## Build on your Windows machine (alternative to Actions)

Install Python 3.12, and Inno Setup 6. Run installer\build_exe.bat from the source folder. Compile installer\HarborDVR.iss with Inno Setup. Output is installer\output\HarborDVR-Setup-v0.15.1.exe. This builds an unsigned setup executable, so Windows may warn about an unknown publisher. FFmpeg is not bundled.

Check the release hash using `Get-FileHash .\HarborDVR-Setup-v0.15.1.exe -Algorithm SHA256` against the published checksum.

## Validation status

Source regression tests and launcher smoke tests are included. The Windows workflow also tests installation, starting the frozen executable, authenticated API access, and data preservation after reinstall and uninstall, using synthetic data. The source package was prepared on Linux; its Windows installer has not yet been compiled or exercised against your actual Windows host. Run the workflow and validate using a separate test folder before replacing a working server.
