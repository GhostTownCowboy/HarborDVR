# HarborDVR v0.14.4 — complete reset and clean install (Windows)

This is a **source ZIP**, not a compiled Windows installer. Stop HarborDVR before deleting anything. Do not remove your existing FFmpeg installation.

## 1. Stop the old app
Close the HarborDVR command window. In Task Manager, check for an instance of Python or HarborDVR running the server and stop **only that instance**. Do not kill unrelated Python processes.

## 2. Find the actual data directory before deleting it
The default data directory is `%USERPROFILE%\HarborDVR`, and normally contains `dvr.sqlite3`, `streams`, and `recordings`. If the environment variable `HARBORDVR_DATA` is set, **that overrides the default**.

In PowerShell, run:

```powershell
$env:HARBORDVR_DATA
Join-Path $env:USERPROFILE 'HarborDVR'
```

If the first command prints a path, that is the data directory; otherwise use the second path. Check for `dvr.sqlite3` at that location. Be especially careful if your application's installation files are in the same directory as the data.

## 3. Delete the old application and DB
If you are sure you want a full reset, delete the old **application directory** and the **actual data directory** identified in step 2 (these may be the same directory). This deletes your configuration, users, channel catalog, guide, source definitions, schedules, passes, and recording history. If the old data directory has a `recordings` subfolder, deleting it **also deletes any video files in it**. Move those recordings out first if you want to retain them.

Do **not** delete your separately configured recording folder (for example `Z:\media\Recorded TV`) unless you intentionally want to erase the video files. This folder is not automatically removed by deleting the app's database.

If you created a custom Windows service, scheduled task, or Startup shortcut, remove that separately; the standard `run_windows.bat` prototype doesn't create one by default.

## 4. Install clean
Extract the new ZIP to a **new empty directory** such as `C:\Apps\HarborDVR`. Run `run_windows.bat`, create a new password and visit `http://localhost:8090` (or the Windows host's LAN address).

Under **Sources**, set `ffmpeg.exe` and the recording directory and save. Add **only** the M3U URLs you choose, then manually refresh them. No preloaded M3U or XMLTV feed is enabled or bundled in this build. Check Live TV and Guide counts against the active sources.

## 5. Verification
1. Add a small source; refresh; confirm its channels appear.
2. Disable it; verify Live TV and Guide no longer list its channels.
3. Re-enable and refresh; verify channels return.
4. Remove it; verify the channels disappear and don't return after restarting.
5. Schedule a test recording, cancel it, restart the app, and verify that it remains cancelled.
6. Create and delete a test Team Pass, then verify it doesn't schedule more matching jobs.

## Notes
This build includes explicit source disable/clear-cache controls, source-level counts, pass-job suppression, and an inactive-history purge. Video stream and recording behavior still need real-world Windows/provider testing. Back up any recordings you want to keep before resetting the data directory.
