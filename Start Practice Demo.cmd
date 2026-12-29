@echo off
setlocal
pushd "%~dp0" || exit /b 1
echo Live practice with fictional data only.
echo The supplied profile allows ALL paths on https://automationexercise.com and
echo https://practicesoftwaretesting.com plus HTTP localhost and 127.0.0.1 on any port.
echo Review the active origins and destination before enabling the model.
call "Start Web Testing Assistant.cmd" practice
set "result=%errorlevel%"
popd
exit /b %result%
