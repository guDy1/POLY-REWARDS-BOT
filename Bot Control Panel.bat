@echo off
rem Double-click this file to open the rewards bot control panel.
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" control_panel.py
    exit /b
)
where pyw >nul 2>nul && (
    start "" pyw control_panel.py
    exit /b
)
python control_panel.py
if errorlevel 1 pause
