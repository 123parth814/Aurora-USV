@echo off
setlocal EnableExtensions
rem EXPERIMENTAL: builds dist\Aurora\Aurora.exe with PyInstaller (large, ~1 GB because of PyTorch).
rem "Launch Aurora.bat" is the supported way to run Aurora. Run it once first so .venv exists.
cd /d "%~dp0"
set "VPY=%~dp0.venv\Scripts\python.exe"
if not exist "%VPY%" (
  echo Run "Launch Aurora.bat" once first so the environment exists, then run this again.
  pause & exit /b 1
)
"%VPY%" -m pip install "pyinstaller>=6.10"
if errorlevel 1 goto :fail
"%VPY%" -m PyInstaller --noconfirm --clean --onedir --name Aurora --console ^
  --add-data "aurora\static;aurora\static" ^
  --collect-all ultralytics --collect-submodules torch --hidden-import cv2 ^
  aurora.py
if errorlevel 1 goto :fail
if not exist "dist\Aurora\models" mkdir "dist\Aurora\models"
copy /y "models\yolo11n.pt" "dist\Aurora\models\" >nul
if not exist "dist\Aurora\videos" mkdir "dist\Aurora\videos"
if not exist "dist\Aurora\logs" mkdir "dist\Aurora\logs"
echo.
if exist "dist\Aurora\Aurora.exe" (
  echo Built: dist\Aurora\Aurora.exe   ^(test it by double-clicking^)
) else (
  echo Build finished but Aurora.exe was not found.
)
pause & exit /b 0
:fail
echo BUILD FAILED - keep using "Launch Aurora.bat".
pause & exit /b 1
