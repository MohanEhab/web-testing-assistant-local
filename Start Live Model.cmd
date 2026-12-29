@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
echo Live model setup - use your own key in the masked entry field, never in this window.
echo The setup window lets you get a Gemini key or choose a key-free offline demo.
if not exist "Start Web Testing Assistant.cmd" goto :extract
call "Start Web Testing Assistant.cmd" live
set "result=%errorlevel%"
popd
exit /b %result%

:extract
echo Extract the entire ZIP first, then double-click Start Live Model.cmd.
powershell.exe -NoProfile -NonInteractive -Command "Add-Type -AssemblyName System.Windows.Forms; [void][Windows.Forms.MessageBox]::Show('Extract the entire ZIP first, then double-click Start Live Model.cmd.', 'Web Testing Assistant')"
popd
exit /b 1
