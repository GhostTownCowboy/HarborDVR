@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    py -3 -m venv .venv
    if errorlevel 1 goto failed
)
if not exist ".venv\harbordvr-dependencies-0.15.0" (
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto failed
    type nul > ".venv\harbordvr-dependencies-0.15.0"
)
".venv\Scripts\python.exe" launcher.py %*
if errorlevel 1 goto failed
exit /b 0
:failed
echo HarborDVR failed. Review the messages above.
pause
exit /b 1
