[CmdletBinding()]
param(
    [int]$Port = 8081,
    [string]$InstallRoot = "C:\AccountingAutomationHub\InvoiceVisionChild"
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$SourceRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$RuntimeRoot = Join-Path $InstallRoot "Runtime"
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

Write-Host "=== InvoiceVision-Child v2.9.4 + Silent RTX GPU Service Installer ===" -ForegroundColor Cyan
Write-Host "Source : $SourceRoot"
Write-Host "Target : $InstallRoot"

function Copy-Tree([string]$From, [string]$To, [string[]]$ExcludeDirs = @()) {
    if (-not (Test-Path $From)) {
        throw "Source directory missing: $From"
    }
    New-Item -ItemType Directory -Force -Path $To | Out-Null
    $argsList = @($From, $To, "/E", "/IS", "/IT", "/R:2", "/W:1", "/NFL", "/NDL", "/NJH", "/NJS")
    if ($ExcludeDirs.Count -gt 0) {
        $argsList += "/XD"
        $argsList += $ExcludeDirs
    }
    & robocopy.exe @argsList | Out-Null
    $rc = $LASTEXITCODE
    if ($rc -ge 8) {
        throw "robocopy failed ($rc) copying '$From' -> '$To'"
    }
}

function New-AppShortcut([string]$ShortcutPath, [string]$TargetPath, [string]$Arguments, [string]$WorkingDir, [string]$Description) {
    $parent = Split-Path -Parent $ShortcutPath
    if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
    $wsh = New-Object -ComObject WScript.Shell
    $sc = $wsh.CreateShortcut($ShortcutPath)
    $sc.TargetPath = $TargetPath
    if (-not [string]::IsNullOrWhiteSpace($Arguments)) { $sc.Arguments = $Arguments }
    $sc.WorkingDirectory = $WorkingDir
    $sc.Description = $Description
    $sc.Save()
}

# 1. Stop running InvoiceVision / GPU worker processes cleanly without affecting unrelated Python scripts
Write-Host "Stopping existing InvoiceVision / GPU worker processes if running..." -ForegroundColor Yellow
Get-Process -Name "InvoiceVisionChild" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
$MatchingProcs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    ($_.Name -in @("python.exe", "pythonw.exe", "llama-server.exe", "cmd.exe")) -and
    ($_.CommandLine -and ($_.CommandLine -match "gpu_worker_server\.py|InvoiceVisionChild|Start-GpuWorker\.bat"))
}
foreach ($pr in $MatchingProcs) {
    try { Stop-Process -Id $pr.ProcessId -Force -ErrorAction SilentlyContinue } catch { }
}
Start-Sleep -Seconds 2

# 2. Copy InvoiceVisionChild App (preserving existing Runtime/llama_bin and Runtime/models)
Write-Host "Installing InvoiceVisionChild application..." -ForegroundColor Cyan
Copy-Tree (Join-Path $SourceRoot "App") $InstallRoot @("Runtime", "gpu_worker")

# 3. Copy relocated Python 3.11 + venv + PaddleX caches
Write-Host "Installing Python 3.11 runtime and virtual environment..." -ForegroundColor Cyan
Copy-Tree (Join-Path $SourceRoot "Runtime\python311") (Join-Path $RuntimeRoot "python311")
Copy-Tree (Join-Path $SourceRoot "Runtime\venv") (Join-Path $RuntimeRoot "venv")

$PythonHome = Join-Path $RuntimeRoot "python311"
$PyvenvCfg = @(
    "home = $PythonHome"
    "implementation = CPython"
    "version_info = 3.11"
    "include-system-site-packages = false"
) -join "`r`n"
[System.IO.File]::WriteAllText((Join-Path $RuntimeRoot "venv\pyvenv.cfg"), $PyvenvCfg + "`r`n", $Utf8NoBom)

# Replace uv trampoline stubs (which hardcode the original build machine's user profile) with stdlib venv launchers
$StdVenvNt = Join-Path $PythonHome "Lib\venv\scripts\nt"
foreach ($exeName in @("python.exe", "pythonw.exe")) {
    $stdLauncher = Join-Path $StdVenvNt $exeName
    if (Test-Path $stdLauncher) {
        Copy-Item -Path $stdLauncher -Destination (Join-Path $RuntimeRoot "venv\Scripts\$exeName") -Force
    }
}

foreach ($sub in @("paddlex", "paddlex_cache", "official_models")) {
    $srcSub = Join-Path $SourceRoot "Runtime\$sub"
    if (Test-Path $srcSub) {
        Copy-Tree $srcSub (Join-Path $RuntimeRoot $sub)
    }
}

# 4. Copy GPU worker scripts
Write-Host "Installing silent GPU worker scripts..." -ForegroundColor Cyan
Copy-Tree (Join-Path $SourceRoot "gpu_worker") (Join-Path $InstallRoot "gpu_worker")

# 5. Verify CUDA llama-server.exe and 4 GGUF models
$LlamaExe = Join-Path $RuntimeRoot "llama_bin\llama-server.exe"
if (Test-Path $LlamaExe) {
    Write-Host "CUDA llama-server.exe verified: $LlamaExe" -ForegroundColor Green
} else {
    Write-Warning "CUDA llama-server.exe not found at $LlamaExe (run Setup-SurajGpuWorker.ps1 if missing)."
}

$ModelsRoot = Join-Path $RuntimeRoot "models"
foreach ($rel in @(
    "lightonocr-2-1b\LightOnOCR-2-1B-Q8_0.gguf",
    "lightonocr-2-1b\mmproj-LightOnOCR-2-1B-f16.gguf",
    "qwen3-vl-4b\Qwen3VL-4B-Instruct-Q4_K_M.gguf",
    "qwen3-vl-4b\mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf",
    "glm-ocr\GLM-OCR-Q8_0.gguf",
    "glm-ocr\mmproj-GLM-OCR-Q8_0.gguf"
)) {
    $mp = Join-Path $ModelsRoot $rel
    if (Test-Path $mp) {
        Write-Host "Model verified: $rel" -ForegroundColor Green
    } else {
        Write-Warning "Missing model: $mp"
    }
}

# 6. Configure local InvoiceVisionChild -> local GPU service on 127.0.0.1:$Port
$IvcLocalAppData = Join-Path $env:LOCALAPPDATA "InvoiceVisionChild"
New-Item -ItemType Directory -Force -Path $IvcLocalAppData | Out-Null
$RemoteGpuCfg = [ordered]@{
    enabled = $true
    url = "http://127.0.0.1:$Port"
    healthTimeoutSec = 1.5
    fallbackToLocalCpu = $true
}
[System.IO.File]::WriteAllText((Join-Path $IvcLocalAppData "remote_gpu.json"), ($RemoteGpuCfg | ConvertTo-Json) + "`r`n", $Utf8NoBom)

# 7. Attempt Windows Firewall rule for TCP port $Port (non-fatal if non-admin)
try {
    $RuleName = "InvoiceVisionChild-GPU-Worker-$Port"
    $ExistingRule = Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
    if ($ExistingRule) { Remove-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue }
    New-NetFirewallRule -DisplayName $RuleName -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow -Profile Private,Domain | Out-Null
    Write-Host "Windows Firewall inbound rule configured for TCP port $Port (Private/Domain)." -ForegroundColor Green
} catch {
    Write-Warning "Could not configure Windows Firewall rule automatically (run as Admin once only if LAN access is blocked): $_"
}

# 8. Clean old CMD shortcut & create Desktop App + Silent Startup shortcuts
foreach ($deskDir in @(
    ([Environment]::GetFolderPath("Desktop")),
    (Join-Path $env:USERPROFILE "Desktop"),
    (Join-Path $env:USERPROFILE "OneDrive\Desktop")
) | Select-Object -Unique) {
    $oldLnk = Join-Path $deskDir "InvoiceVision GPU Worker.lnk"
    if (Test-Path $oldLnk) {
        Remove-Item $oldLnk -Force -ErrorAction SilentlyContinue
        Write-Host "Removed old CMD shortcut: $oldLnk" -ForegroundColor Yellow
    }
}

$AppExe = Join-Path $InstallRoot "InvoiceVisionChild.exe"
$DesktopLnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "InvoiceVision.lnk"
New-AppShortcut $DesktopLnk $AppExe "" $InstallRoot "InvoiceVisionChild v2.9.4"
Write-Host "Desktop shortcut created: $DesktopLnk" -ForegroundColor Green

$VenvPython = Join-Path $RuntimeRoot "venv\Scripts\python.exe"
$VenvPythonW = Join-Path $RuntimeRoot "venv\Scripts\pythonw.exe"
$WorkerPy = Join-Path $InstallRoot "gpu_worker\gpu_worker_server.py"
$WorkerDir = Join-Path $InstallRoot "gpu_worker"
$WorkerArgs = "-u `"$WorkerPy`" --host 0.0.0.0 --port $Port --idle-unload-sec 180"

$StartupLnk = Join-Path ([Environment]::GetFolderPath("Startup")) "InvoiceVision GPU Service.lnk"
New-AppShortcut $StartupLnk $VenvPythonW $WorkerArgs $WorkerDir "InvoiceVision-Child Silent RTX GPU Worker"
Write-Host "Silent Startup shortcut created: $StartupLnk" -ForegroundColor Green

# 9. Verify relocated Python venv imports before starting service
Write-Host "Verifying relocated Python venv imports..." -ForegroundColor Cyan
& $VenvPython -c "import PIL, cv2, bs4, pypdfium2, requests; print('VENV_IMPORTS_OK')"
if ($LASTEXITCODE -ne 0) {
    throw "Relocated venv import check failed with exit code $LASTEXITCODE."
}

# 10. Start silent GPU worker via pythonw.exe and verify /health
Write-Host "Starting silent GPU background service on port $Port..." -ForegroundColor Cyan
Start-Process -FilePath $VenvPythonW -ArgumentList $WorkerArgs -WorkingDirectory $WorkerDir -WindowStyle Hidden

$Healthy = $false
$HealthResp = $null
for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Milliseconds 500
    try {
        $HealthResp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 2
        if ($HealthResp -and $HealthResp.ok) {
            $Healthy = $true
            break
        }
    } catch { }
}
if (-not $Healthy) {
    throw "Silent GPU service did not become healthy at http://127.0.0.1:$Port/health within 10s. Check $env:LOCALAPPDATA\InvoiceVisionChild\GpuWorkerLogs\gpu_worker_server.log"
}

Write-Host ("GPU Service LIVE: " + ($HealthResp | ConvertTo-Json -Compress)) -ForegroundColor Green
Write-Host "Setup complete! Open 'InvoiceVision' from Desktop or use Universal Dump in AAH normally." -ForegroundColor Cyan
