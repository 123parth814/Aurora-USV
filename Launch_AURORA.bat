@echo off
setlocal EnableExtensions EnableDelayedExpansion
rem ============================================================
rem  TRINETRA FOUNDATION - AURORA launcher (double-click this file)
rem
rem  First run only (internet needed, 5-10 min):
rem    creates a private .venv, installs the CPU-only AI runtime,
rem    installs the Aurora libraries and fetches the YOLO11n model.
rem  Later runs: starts in seconds, fully offline.
rem
rem  What it does:
rem    1. checks Python 3.10 - 3.13 (offers winget if missing)
rem    2. checks / installs the dependencies in .venv
rem    3. starts the backend on 127.0.0.1 (config.json "port", default 8765)
rem    4. waits until /api/status actually answers
rem    5. opens the dashboard in the default browser
rem ============================================================
cd /d "%~dp0"
set "APP=%~dp0"
set "VENV=%APP%.venv"
set "VPY=%VENV%\Scripts\python.exe"
set "READY=%VENV%\aurora_ready.flag"
set "PYTHONUTF8=1"
set "PIP_DISABLE_PIP_VERSION_CHECK=1"
title AURORA - TRINETRA FOUNDATION

if exist "%READY%" if exist "%VPY%" goto :run

echo.
echo  ===================================================
echo   AURORA - first-time setup (about 5-10 minutes)
echo   Needs an internet connection ONCE. Please wait...
echo  ===================================================
echo.

call :findpython
if not defined PYTHON goto :nopython
echo [1/4] Using Python: %PYTHON%

if exist "%VENV%" rmdir /s /q "%VENV%" >nul 2>&1
"%PYTHON%" -m venv "%VENV%"
if errorlevel 1 goto :fail
echo [2/4] Installing AI runtime (CPU-only PyTorch, no CUDA download)...
"%VPY%" -m pip install --upgrade pip
"%VPY%" -m pip install -r "%APP%requirements-torch.txt"
if errorlevel 1 (
  echo CPU wheel index failed - retrying with the default package index...
  "%VPY%" -m pip install "torch>=2.2,<3" "torchvision>=0.17,<1"
  if errorlevel 1 goto :fail
)
echo [3/4] Installing AURORA libraries...
"%VPY%" -m pip install -r "%APP%requirements.txt"
if errorlevel 1 goto :fail
echo [4/4] Fetching the YOLO11n person model...
"%VPY%" "%APP%tools\fetch_model.py"
echo ready> "%READY%"
echo.
echo  Setup complete.

:run
if not exist "%VPY%" goto :fail

set "PORT=8765"
for /f "delims=" %%P in ('powershell -NoProfile -Command "try{(Get-Content -Raw -LiteralPath '%APP%config.json' ^| ConvertFrom-Json).port}catch{''}"') do set "PORT=%%P"
if not defined PORT set "PORT=8765"
set "URL=http://127.0.0.1:%PORT%/"

echo.
echo  Starting AURORA backend on %URL%
echo  A separate "AURORA backend" window stays open - keep it running.
start "AURORA backend" "%VPY%" "%APP%aurora.py" --no-browser

echo  Waiting for the backend to answer...
set /a TRIES=0
:wait
set /a TRIES+=1
powershell -NoProfile -Command "try{$r=Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:%PORT%/api/status' -TimeoutSec 2; if($r.StatusCode -eq 200){exit 0}}catch{}; exit 1"
if not errorlevel 1 goto :ready
if %TRIES% GEQ 45 goto :notready
timeout /t 2 /nobreak >nul
goto :wait

:ready
start "" "%URL%"
echo.
echo  AURORA is running: %URL%
echo  Dashboard: Console / Devices / Network / Evidence
echo  Stop it with the Exit button in the dashboard or by closing the backend window.
timeout /t 4 /nobreak >nul
exit /b 0

:notready
echo.
echo  ***** BACKEND DID NOT START *****
echo  The dashboard did not answer at %URL% within 90 seconds.
echo  Common causes: another program uses port %PORT% (change "port" in config.json),
echo  a model or library is missing, or the .venv is damaged - see logs\aurora.log.
echo  Errors also appear in the "AURORA backend" window.
pause
exit /b 1

:findpython
set "PYTHON="
for %%V in (3.12 3.11 3.10 3.13) do (
  if not defined PYTHON (
    for /f "delims=" %%P in ('py -%%V -c "import sys;print(sys.executable)" 2^>nul') do set "PYTHON=%%P"
  )
)
if not defined PYTHON (
  for /f "delims=" %%P in ('python -c "import sys;assert (3,10)<=sys.version_info[:2]<=(3,13);print(sys.executable)" 2^>nul') do set "PYTHON=%%P"
)
exit /b 0

:nopython
echo.
echo  Python 3.10 - 3.13 was not found on this computer.
where winget >nul 2>&1
if not errorlevel 1 (
  echo  Installing Python 3.12 with winget...
  winget install -e --id Python.Python.3.12 --silent --accept-package-agreements --accept-source-agreements
  echo.
  echo  Python installed. CLOSE this window and double-click Launch_AURORA.bat again.
) else (
  echo  Install Python 3.12 from https://www.python.org/downloads/  (tick "Add python.exe to PATH"),
  echo  then double-click Launch_AURORA.bat again.
)
pause
exit /b 1

:fail
echo.
echo  ***** SETUP FAILED *****
echo  Scroll up for the error. Common causes: no internet, antivirus blocking pip,
echo  or an unsupported Python version. See README.md - Troubleshooting.
echo  To retry from scratch, delete the ".venv" folder and run this file again.
pause
exit /b 1
