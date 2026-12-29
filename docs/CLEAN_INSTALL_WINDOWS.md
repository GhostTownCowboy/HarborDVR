# HarborDVR clean reinstall — Windows

This historical guide is for manual source installs. For installed version 0.15.0, first stop and uninstall via Windows Installed Apps; the uninstaller preserves data.

This is a **destructive reset of application state**. It deletes the database of sources, guide listings, passes, jobs, favorites, and accounts. **Back up first**, and do not delete your actual DVR media share.

1. Stop HarborDVR in its command/terminal window. If you configured a scheduled task or service yourself, stop/disable it too. In Task Manager confirm there is no HarborDVR process or FFmpeg process actively recording; stopping FFmpeg interrupts any current recording.
2. Locate the existing application directory (the directory containing `run_windows.bat`, `launcher.py` and the `app` folder). Rename it to `HarborDVR-OLD` temporarily, or remove it once the fresh installation is working.
3. Find the **actual data directory**, not the application directory. The default is `%USERPROFILE%\HarborDVR` for the **Windows account that runs the app**. If the `HARBORDVR_DATA` environment variable is set, that value takes precedence. In PowerShell check: `[Environment]::GetEnvironmentVariable('HARBORDVR_DATA','Process')` and `echo $env:USERPROFILE`. Services or tasks under another account may use a different profile.
4. While HarborDVR is stopped, **rename** the entire data directory to `HarborDVR-OLD-DATA` first (safer than immediate deletion). It contains `dvr.sqlite3` plus possible `dvr.sqlite3-wal` and `dvr.sqlite3-shm`, stream cache, local default recordings, and login credentials. If you want to keep any media inside this folder, copy it elsewhere before deleting it. After you confirm the new app works, you can delete the renamed folder.
5. **Do not delete** your separately configured recording share (for example `Z:\media\Recorded TV`) or any existing `.mkv` or `.ts` media. The clean reset does not need them removed.
6. Unzip this package into a NEW empty application folder, separate from your renamed data directory. Open a Windows terminal in that folder; run `run_windows.bat` (or follow README prerequisites). A fresh empty data directory and database are created.
7. Sign in using the initial setup, then set FFmpeg (`D:\FFMPEG\bin\ffmpeg.exe` if unchanged) and your real recording directory under Sources/Server settings. Add only the M3U/EPG sources you want. **There are no enabled bundled channel or EPG feeds**; nothing is imported until you add and refresh a source.
8. Verify Sources lists only what you added; Live TV/Guide counts should be zero before first import. Add one small playlist and confirm the correct count. Test that canceling a scheduled job and removing a pass do not recreate new recording jobs after several scheduler checks. Test recording with a short duration.
9. Once the clean installation is confirmed and actual recordings are safe, remove the renamed backup folders when you choose.

**Caution:** The app is still a Windows source build, not a compiled setup executable. Keep port 8090 private/LAN or behind Tailscale—do not expose it on the public internet.
