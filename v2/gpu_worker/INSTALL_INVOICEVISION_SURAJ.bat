@echo off
setlocal
pushd "%~dp0"
echo ============================================================
echo InvoiceVision-Child v2.9.4 + Silent RTX GPU Service Installer
echo ============================================================
echo.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\Install-InvoiceVision-Suraj.ps1"
set RC=%ERRORLEVEL%
echo.
if "%RC%"=="0" (
  echo Installation completed successfully!
) else (
  echo Installation failed with exit code %RC%.
)
popd
pause
exit /b %RC%
