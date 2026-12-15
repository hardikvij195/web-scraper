@echo off
REM Supervisor: keeps the CRM Lead Finder agent alive forever.
REM If the agent crashes (network drop, Playwright hiccup) it restarts after 15s.
REM Logs to data\agent.log. Started automatically by the "HVT Lead Finder Agent"
REM scheduled task at logon; also safe to double-click.
setlocal
cd /d "%~dp0"

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

if not exist "data" mkdir "data"

REM Starting by hand (or via the task) clears a previous CRM "Stop agent" —
REM otherwise the sentinel would keep the machine stopped for ever with no local
REM way back, since a stopped agent polls nothing and cannot be told to start.
if exist "data\agent.stop" (
  echo [%date% %time%] clearing stop sentinel - starting again >> "data\agent.log"
  del /q "data\agent.stop"
)

:loop
REM W50: the CRM's "Stop agent" drops data\agent.stop. Without this check the loop
REM restarted the agent 15s later and the folder stayed locked, which is why an old
REM folder could not be deleted after a move ("folder is still in use").
if exist "data\agent.stop" (
  echo [%date% %time%] stop sentinel present - supervisor exiting >> "data\agent.log"
  goto :eof
)
REM Self-update before every start (2026-08-26) - fast-forward only, never blocks;
REM offline just runs what is on disk. A restart is therefore also an upgrade.
REM W182 (T1078, DELL 2026-10-08): a half-dead network left `git pull` waiting for ever (no
REM timeout, and a credential prompt with no console blocks too) and the autostart guard saw
REM this cmd.exe and never relaunched. Never prompt; give up when the transfer stalls.
set "GIT_TERMINAL_PROMPT=0"
git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=60 pull --ff-only -q >> "data\agent.log" 2>&1 && "%PY%" -m pip install -q --timeout 30 --retries 2 -r requirements.txt >> "data\agent.log" 2>&1
REM T1826: floating stop/start button - once per supervisor start, AFTER the pull so the exe is current.
REM Kept below the pull line on purpose: a supervisor already running the old file reads on from here.
if not defined FC_DONE (
  set "FC_DONE=1"
  call :floating
)
echo [%date% %time%] loop: git/pip step done >> "data\agent.log"
echo [%date% %time%] starting agent >> "data\agent.log"
"%PY%" -m webscraper agent --crm --poll 5 >> "data\agent.log" 2>&1
echo [%date% %time%] agent exited (code %errorlevel%) - restarting in 15s >> "data\agent.log"
REM `timeout` blocks forever when there is no console (scheduled task) - 27 zombie
REM loops were found parked on it (2026-08-26). ping is a sleep that never needs stdin.
ping -n 16 127.0.0.1 >nul
goto loop

:floating
REM T1826: runs a COPY in data\ (gitignored) - a running exe inside the checkout would block `git pull`
REM the day the exe changes. A newer exe in the repo replaces the running copy; otherwise an already
REM running (or "hidden until next login") widget is left alone.
if not exist "scripts\floating-control\FloatingControl.exe" goto :eof
fc /b "scripts\floating-control\FloatingControl.exe" "data\FloatingControl.exe" >nul 2>&1
if not errorlevel 1 goto floating_run
taskkill /f /im FloatingControl.exe >nul 2>&1
ping -n 2 127.0.0.1 >nul
copy /y "scripts\floating-control\FloatingControl.exe" "data\FloatingControl.exe" >nul 2>&1
:floating_run
if not exist "data\FloatingControl.exe" goto :eof
tasklist /fi "imagename eq FloatingControl.exe" 2>nul | find /i "FloatingControl.exe" >nul
if errorlevel 1 start "" "data\FloatingControl.exe"
goto :eof
