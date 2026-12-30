@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%LOCALAPPDATA%\sbw-node"
if errorlevel 1 exit /b 1
set "NODE="
if /i "%COMPUTERNAME%"=="ACER-PC" set "NODE=acer"
if not defined NODE exit /b 1
if not exist active.txt exit /b 1
set /p REL=<active.txt
set "ENTRY=releases\%REL%\deploy\trading\windows\autonomous.py"
set "PY=venv\Scripts\python.exe"
if /i "%~1"=="status" goto status
if /i "%~1"=="stop" goto stop
choice /c 1234Q /m "[1] Status  [2] STOP shadow  [3] Exit service  [4] Start service  [Q] Quit"
if errorlevel 5 exit /b 0
if errorlevel 4 goto start
if errorlevel 3 goto shutdown
if errorlevel 2 goto stop
:status
"%PY%" -IB "%ENTRY%" status --host %NODE%
goto done
:stop
"%PY%" -IB "%ENTRY%" stop --host %NODE%
goto done
:shutdown
"%PY%" -IB "%ENTRY%" shutdown --host %NODE%
goto done
:start
schtasks /Run /TN SBW-Autonomous-Node
:done
set RC=%ERRORLEVEL%
if "%~1"=="" pause
exit /b %RC%
