@echo off
setlocal
cd /d "%~dp0\.."
if not exist ".venv-build\Scripts\python.exe" (
    py -3.12 -m venv .venv-build
    if errorlevel 1 exit /b 1
)
".venv-build\Scripts\python.exe" -m pip install -r requirements.txt -r installer\requirements-build.txt
if errorlevel 1 exit /b 1
".venv-build\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onedir --name HarborDVR --add-data "app\static;app\static" --add-data "VERSION;." --collect-all uvicorn --collect-all fastapi launcher.py
if errorlevel 1 exit /b 1
dist\HarborDVR\HarborDVR.exe --version
if errorlevel 1 exit /b 1
echo Build complete: dist\HarborDVR
