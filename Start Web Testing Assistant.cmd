@echo off
setlocal
title Web Testing Assistant
pushd "%~dp0" || goto :failed
set "profile=offline"
if /I "%~1"=="live" set "profile=live"
if /I "%~1"=="practice" set "profile=practice"
if "%profile%"=="offline" echo Offline practice - simulated model, real browser. No API key needed.
echo Keep this window open. The app and practice website addresses will appear here.
if not exist "scripts\windows_start.py" goto :extract
if not exist ".venv\Scripts\python.exe" goto :setup
".venv\Scripts\python.exe" -I -c "import sys; sys.exit(sys.version_info[:2] != (3,13))" >nul 2>nul
if "%errorlevel%"=="0" goto :run
echo Your Python environment is from another folder or version. Rebuilding it locally.

:setup
echo Setting up the Web Testing Assistant for this folder...
echo First use needs internet for Python, packages and the Chromium browser.
py -3.13 -c "import sys" >nul 2>nul
if "%errorlevel%"=="0" goto :with_py
python -c "import sys; sys.exit(sys.version_info[:2] != (3,13))" >nul 2>nul
if "%errorlevel%"=="0" goto :with_python
where winget >nul 2>nul
if not "%errorlevel%"=="0" goto :installer
echo Windows Package Manager can install Python 3.13 for your Windows account.
choice /C YN /N /M "Install Python 3.13 with winget now? [Y/N] "
if not "%errorlevel%"=="1" goto :installer
winget install --exact --id Python.Python.3.13 --scope user --source winget
if not "%errorlevel%"=="0" goto :installer
if not exist "%LocalAppData%\Programs\Python\Python313\python.exe" goto :retry
"%LocalAppData%\Programs\Python\Python313\python.exe" -m venv ".venv"
goto :created

:with_py
py -3.13 -m venv ".venv"
goto :created
:with_python
python -m venv ".venv"
:created
if not "%errorlevel%"=="0" goto :failed
:run
echo Checking dependencies and model settings...
".venv\Scripts\python.exe" -u -m scripts.windows_start %profile%
if not "%errorlevel%"=="0" goto :failed
popd
exit /b 0

:extract
echo Extract the entire project first. Keep this file next to the scripts folder.
goto :failed
:installer
echo Install Python 3.13 for Windows using the official installer.
echo https://www.python.org/downloads/windows/
:retry
echo After installation, double-click your chosen launcher again.
pause
popd
exit /b 1
:failed
echo.
echo Startup stopped. Read the message above, then double-click this file to retry.
pause
exit /b 1
