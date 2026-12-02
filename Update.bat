@echo off
rem Double-click to update this folder to the latest code on GitHub.
rem .env, state\ and logs are never touched; replaced files are backed up in update_backup\.
cd /d "%~dp0"
set UPDATER_FROM_BAT=1
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" updater.py
    goto done
)
where py >nul 2>nul
if not errorlevel 1 (
    py -3 updater.py
) else (
    python updater.py
)
:done
pause
