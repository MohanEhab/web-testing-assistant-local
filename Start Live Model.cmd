@echo off
setlocal
pushd "%~dp0" || exit /b 1
echo Live model setup. Use your own provider. Review the destination before enabling it.
call "Start Web Testing Assistant.cmd" live
set "result=%errorlevel%"
popd
exit /b %result%
