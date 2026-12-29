@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
echo Live practice uses your own Gemini key. Only use fictional data.
echo The supplied profile allows ALL paths on https://automationexercise.com and
echo https://practicesoftwaretesting.com plus HTTP localhost and 127.0.0.1 on any port.
echo The setup window shows the model and eligible sites. Never paste a key here.
if not exist "Start Web Testing Assistant.cmd" goto :extract
call "Start Web Testing Assistant.cmd" practice
set "result=%errorlevel%"
popd
exit /b %result%

:extract
echo Extract the entire ZIP first, then double-click Start Practice Demo.cmd.
powershell.exe -NoProfile -NonInteractive -Command "Add-Type -AssemblyName System.Windows.Forms; [void][Windows.Forms.MessageBox]::Show('Extract the entire ZIP first, then double-click Start Practice Demo.cmd.', 'Web Testing Assistant')"
popd
exit /b 1
