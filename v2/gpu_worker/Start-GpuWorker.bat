@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "PY_EXE=C:\AccountingAutomationHub\InvoiceVisionChild\Runtime\venv\Scripts\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"
echo Starting InvoiceVision-Child Single-Slot GPU Worker on port 8081...
"%PY_EXE%" -u "%SCRIPT_DIR%gpu_worker_server.py" --host 0.0.0.0 --port 8081 --idle-unload-sec 180
pause
