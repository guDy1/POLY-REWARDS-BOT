@echo off
REM Starts the 3-day paper trade. Logs go to state\. Close this window or press Ctrl+C to stop.
cd /d "%~dp0"
set MODE=paper
set DRY_RUN=true
set BANKROLL=100
set RESERVE=15
set MAX_LOSS=10
set MAX_MARKET_USD=50
set LOOP_S=20
if not exist .venv ( py -3 -m venv .venv || python -m venv .venv )
call .venv\Scripts\activate.bat
pip install -q -r requirements.txt
python -m rewards_bot.bot run >> state_console.log 2>&1
