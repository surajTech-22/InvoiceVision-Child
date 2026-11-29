[CmdletBinding()]
param(
    [int]$Port = 8081,
    [string]$RuntimeRoot = "C:\AccountingAutomationHub\InvoiceVisionChild\Runtime",
    [switch]$DownloadModels,
    [switch]$StartNow
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Write-Host "=== InvoiceVision-Child Suraj GPU Worker Setup ===" -ForegroundColor Cyan

# 1. Verify Python executable
$PyCandidates = @(
    (Join-Path $RuntimeRoot "venv\Scripts\python.exe"),
    (Get-Command python -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue)
) | Where-Object { $_ -and (Test-Path $_) }
$PythonExe = $PyCandidates | Select-Object -First 1
if (-not $PythonExe) {
    throw "Python executable not found in $RuntimeRoot\venv or PATH. Please install Python 3.11+ first."
}
Write-Host "Python: $PythonExe" -ForegroundColor Green

# 2. Verify CUDA llama-server.exe (RTX 3050 6GB requires CUDA DLLs in llama_bin)
$LlamaBinDir = Join-Path $RuntimeRoot "llama_bin"
$LlamaServer = Join-Path $LlamaBinDir "llama-server.exe"
New-Item -ItemType Directory -Force -Path $LlamaBinDir | Out-Null

$HasCuda = (Test-Path $LlamaServer) -and ((Get-ChildItem -Path $LlamaBinDir -Filter "*ggml-cuda*.dll" -ErrorAction SilentlyContinue).Count -gt 0)
if (-not $HasCuda) {
    Write-Host "CUDA llama-server.exe not detected in $LlamaBinDir. Fetching latest Windows CUDA release from ggml-org/llama.cpp..." -ForegroundColor Yellow
    $Headers = @{ "User-Agent" = "InvoiceVisionChild-Setup" }
    $Rel = Invoke-RestMethod -Uri "https://api.github.com/repos/ggml-org/llama.cpp/releases/latest" -Headers $Headers
    $CudaAsset = $Rel.assets | Where-Object { $_.name -match "bin-win-cuda.*-x64\.zip$" -and $_.name -notmatch "cudart" } | Select-Object -First 1
    $CudartAsset = $Rel.assets | Where-Object { $_.name -match "cudart-llama-bin-win-cuda.*-x64\.zip$" } | Select-Object -First 1
    if (-not $CudaAsset) {
        throw "Could not locate Windows CUDA zip asset in latest llama.cpp release."
    }
    $TmpZip = Join-Path $env:TEMP $CudaAsset.name
    Write-Host "Downloading $($CudaAsset.name)..."
    Invoke-WebRequest -Uri $CudaAsset.browser_download_url -OutFile $TmpZip -UseBasicParsing
    Expand-Archive -Path $TmpZip -DestinationPath $LlamaBinDir -Force
    Remove-Item -Force $TmpZip -ErrorAction SilentlyContinue
    if ($CudartAsset) {
        $TmpCudart = Join-Path $env:TEMP $CudartAsset.name
        Write-Host "Downloading $($CudartAsset.name)..."
        Invoke-WebRequest -Uri $CudartAsset.browser_download_url -OutFile $TmpCudart -UseBasicParsing
        Expand-Archive -Path $TmpCudart -DestinationPath $LlamaBinDir -Force
        Remove-Item -Force $TmpCudart -ErrorAction SilentlyContinue
    }
    # Flatten nested bin folder if zip extracted a subfolder
    $NestedExe = Get-ChildItem -Path $LlamaBinDir -Recurse -Filter "llama-server.exe" | Select-Object -First 1
    if ($NestedExe -and $NestedExe.DirectoryName -ne $LlamaBinDir) {
        Get-ChildItem -Path $NestedExe.DirectoryName -File | Move-Item -Destination $LlamaBinDir -Force
    }
}
if (-not (Test-Path $LlamaServer)) {
    throw "llama-server.exe missing after setup in $LlamaBinDir"
}
Write-Host "CUDA llama-server.exe ready: $LlamaServer" -ForegroundColor Green

# 3. Verify Models (LightOnOCR-2-1B + Qwen3-VL-4B)
$ModelsRoot = Join-Path $RuntimeRoot "models"
$RequiredModels = @(
    @{ Rel = "lightonocr-2-1b\LightOnOCR-2-1B-Q8_0.gguf"; Url = "https://huggingface.co/mradermacher/LightOnOCR-2-1B-GGUF/resolve/main/LightOnOCR-2-1B.Q8_0.gguf" },
    @{ Rel = "lightonocr-2-1b\mmproj-LightOnOCR-2-1B-f16.gguf"; Url = "https://huggingface.co/mradermacher/LightOnOCR-2-1B-GGUF/resolve/main/LightOnOCR-2-1B.mmproj-f16.gguf" },
    @{ Rel = "qwen3-vl-4b\Qwen3VL-4B-Instruct-Q4_K_M.gguf"; Url = "https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct-GGUF/resolve/main/Qwen3VL-4B-Instruct-Q4_K_M.gguf" },
    @{ Rel = "qwen3-vl-4b\mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf"; Url = "https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct-GGUF/resolve/main/mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf" }
)
$Missing = @()
foreach ($m in $RequiredModels) {
    $Target = Join-Path $ModelsRoot $m.Rel
    $IsReady = (Test-Path $Target) -and ((Get-Item $Target).Length -ge 10MB)
    if (-not $IsReady) {
        if ($DownloadModels) {
            New-Item -ItemType Directory -Force -Path (Split-Path $Target -Parent) | Out-Null
            Write-Host "Downloading $($m.Rel) from $($m.Url)..." -ForegroundColor Yellow
            $curlExe = Get-Command curl.exe -ErrorAction SilentlyContinue
            if ($curlExe) {
                & $curlExe.Source -L --fail --retry 3 -C - -o "$Target" "$($m.Url)"
                if ($LASTEXITCODE -ne 0) {
                    Write-Warning "curl.exe exited with $LASTEXITCODE for $($m.Rel); retrying via Invoke-WebRequest..."
                    Remove-Item -Path $Target -Force -ErrorAction SilentlyContinue
                    try {
                        Invoke-WebRequest -Uri $m.Url -OutFile $Target -UseBasicParsing
                    } catch {
                        Write-Warning "Download failed for $($m.Rel): $_"
                    }
                }
            } else {
                try {
                    Invoke-WebRequest -Uri $m.Url -OutFile $Target -UseBasicParsing
                } catch {
                    Write-Warning "Download failed for $($m.Rel): $_"
                }
            }
            $IsReady = (Test-Path $Target) -and ((Get-Item $Target).Length -ge 10MB)
        }
        if (-not $IsReady) {
            $Missing += $Target
            Write-Warning "Missing model: $Target (copy from main PC's C:\AccountingAutomationHub\InvoiceVisionChild\Runtime\models\ or run with -DownloadModels)"
        } else {
            Write-Host "Downloaded model: $Target" -ForegroundColor Green
        }
    } else {
        Write-Host "Found model: $Target" -ForegroundColor Green
    }
}

# 4. Windows Firewall Inbound Rule (Private & Domain networks only)
try {
    $RuleName = "InvoiceVisionChild-GPU-Worker-$Port"
    $Existing = Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
    if ($Existing) { Remove-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue }
    New-NetFirewallRule -DisplayName $RuleName -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow -Profile Private,Domain | Out-Null
    Write-Host "Firewall rule configured for TCP port $Port (Private/Domain)." -ForegroundColor Green
} catch {
    Write-Warning "Could not configure Windows Firewall rule automatically (run as Administrator once if needed): $_"
}

# 5. Desktop shortcut for 1-click launch
$DesktopLnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "InvoiceVision GPU Worker.lnk"
$BatPath = Join-Path $ScriptDir "Start-GpuWorker.bat"
$Wsh = New-Object -ComObject WScript.Shell
$Sc = $Wsh.CreateShortcut($DesktopLnk)
$Sc.TargetPath = $BatPath
$Sc.WorkingDirectory = $ScriptDir
$Sc.Description = "Start InvoiceVision-Child RTX GPU Worker on port $Port"
$Sc.Save()
Write-Host "Created Desktop shortcut: $DesktopLnk" -ForegroundColor Green

$Ips = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" } | Select-Object -ExpandProperty IPAddress) -join ", "
Write-Host "LAN IPv4 address(es): $Ips (port $Port)" -ForegroundColor Cyan

if ($Missing.Count -eq 0 -and $StartNow) {
    Write-Host "Starting GPU worker now..." -ForegroundColor Cyan
    Start-Process -FilePath $BatPath -WorkingDirectory $ScriptDir
}
