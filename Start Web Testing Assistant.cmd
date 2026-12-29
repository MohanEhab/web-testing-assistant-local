@echo off
setlocal EnableExtensions DisableDelayedExpansion
title Web Testing Assistant
set "GEMINI_API_KEY="
set "GOOGLE_API_KEY="
set "WTA_COMPATIBLE_API_KEY="
set "WTA_COMPATIBLE_KEY_BASE_URL="
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"
set "PYLAUNCHER_ALLOW_INSTALL="
set "PYLAUNCHER_ALWAYS_INSTALL="
set "PIP_NO_INPUT=1"
set "failure=Extract the entire ZIP to a short, writable folder. Double-click your chosen launcher inside the extracted folder."
pushd "%~dp0" || goto :failed
set "profile=offline"
if /I "%~1"=="live" set "profile=live"
if /I "%~1"=="practice" set "profile=practice"
if "%profile%"=="offline" echo Offline demo - real browser with simulated answers. No API key or model charges.
echo Keep this window open. Your browser will open automatically when the app is ready.
if not exist "scripts\windows_start.py" goto :failed
if not exist "requirements.txt" goto :failed
set "failure=Setup could not create the local Python environment. Check Python 3.13, free disk space and write access to the extracted folder, then double-click the launcher again."
if not exist ".venv\Scripts\python.exe" goto :setup
".venv\Scripts\python.exe" -I -c "import sys; sys.exit(sys.version_info[:2] != (3,13))" >nul 2>nul
if "%errorlevel%"=="0" goto :run
echo The existing environment needs Python 3.13. Setting it up again.

:setup
echo Setting up the Web Testing Assistant for this folder...
echo First use needs internet for Python, packages and Chromium. This may take a few minutes.
py -3.13 -I -c "import sys; sys.exit(sys.version_info[:2] != (3,13))" >nul 2>nul
if "%errorlevel%"=="0" goto :with_py
if exist "%LocalAppData%\Programs\Python\Python313\python.exe" goto :with_user_python
rem Skip Windows Store aliases, which can open a browser during a version check.
for /f "delims=" %%P in ('where.exe "$PATH:python.exe" 2^>nul ^| findstr.exe /I /V /L "WindowsApps"') do (
    "%%P" -I -c "import sys; sys.exit(sys.version_info[:2] != (3,13))" >nul 2>nul
    if not errorlevel 1 (
        "%%P" -I -m venv ".venv"
        goto :created
    )
)
where winget >nul 2>nul
if not "%errorlevel%"=="0" goto :installer
set "question=Python 3.13 is required. Install it for your Windows account with Windows Package Manager (winget)? You can also install Python 3.13 yourself and reopen the launcher."
call :ask
if not "%errorlevel%"=="0" goto :cancel
echo Installing Python 3.13 for this Windows account...
winget install --exact --id Python.Python.3.13 --scope user --source winget --disable-interactivity
if not "%errorlevel%"=="0" goto :installer
if not exist "%LocalAppData%\Programs\Python\Python313\python.exe" goto :retry
:with_user_python
"%LocalAppData%\Programs\Python\Python313\python.exe" -I -m venv ".venv"
goto :created

:with_py
py -3.13 -I -m venv ".venv"
:created
if not "%errorlevel%"=="0" goto :failed
:run
set "failure=Startup stopped. Check the message in the launcher window. For first use, connect to the internet and extract all files to a private, writable folder. Double-click the launcher to retry."
echo Checking packages, the browser and model settings...
".venv\Scripts\python.exe" -u -X utf8 -m scripts.windows_start %profile% --desktop
if not "%errorlevel%"=="0" goto :failed
:cancel
popd
exit /b 0

:installer
echo https://www.python.org/downloads/windows/
set "question=Python 3.13 needs manual installation. Open the official Python downloads page? Choose the Windows installer for Python 3.13, leave pip and Tcl/Tk selected, then double-click this launcher again."
call :ask
if "%errorlevel%"=="0" start "" "https://www.python.org/downloads/windows/"
popd
exit /b 1
:retry
set "failure=Windows finished installing Python. Double-click your launcher again to finish setup."
:failed
echo.
echo %failure%
powershell.exe -NoProfile -NonInteractive -Command "Add-Type -AssemblyName System.Windows.Forms; [void][Windows.Forms.MessageBox]::Show($env:failure, 'Web Testing Assistant')"
popd
exit /b 1

:ask
echo %question%
powershell.exe -NoProfile -NonInteractive -Command "Add-Type -AssemblyName System.Windows.Forms; if ([Windows.Forms.MessageBox]::Show($env:question, 'Web Testing Assistant', 'YesNo', 'Question', 'Button2') -eq 'Yes') { exit 0 }; exit 1"
exit /b %errorlevel%
