using System.Diagnostics;
using System.IO.Compression;
using System.Net;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace InvoiceVisionChild.Core;

public sealed class InvoiceVisionUpdateCheckResult
{
    public bool Success { get; init; }
    public bool IsUpdateAvailable { get; init; }
    public string InstalledVersion { get; init; } = string.Empty;
    public string LatestTag { get; init; } = string.Empty;
    public string LatestVersion { get; init; } = string.Empty;
    public string AssetName { get; init; } = string.Empty;
    public string AssetDownloadUrl { get; init; } = string.Empty;
    public string ExpectedSha256 { get; init; } = string.Empty;
    public string ReleaseNotes { get; init; } = string.Empty;
    public string Summary { get; init; } = string.Empty;
    public string Error { get; init; } = string.Empty;
}

public static class InvoiceVisionUpdateService
{
    public const string ReleaseApi = "https://api.github.com/repos/surajTech-22/InvoiceVision-Child/releases/latest";
    public const string ProtocolAssetName = "InvoiceVisionChild_AutoUpdate.json";
    public const string Protocol = "AAH-INVOICEVISION-AUTOUPDATE-v1";

    private static readonly UTF8Encoding Utf8NoBom = new(false);

    public static Version? ParseNormalizedVersion(string? raw)
    {
        if (string.IsNullOrWhiteSpace(raw)) return null;
        var clean = raw.Trim();
        var plusIdx = clean.IndexOf('+');
        if (plusIdx > 0) clean = clean[..plusIdx];
        if (!Regex.IsMatch(clean, @"^v?[0-9]+\.[0-9]+\.[0-9]+(?:\.[0-9]+)?$", RegexOptions.CultureInvariant))
            return null;
        if (!Version.TryParse(clean.TrimStart('v', 'V'), out var v))
            return null;
        return new Version(v.Major, v.Minor, Math.Max(0, v.Build), Math.Max(0, v.Revision));
    }

    public static bool IsNewer(string? remoteTagOrVersion, string? installedVersion)
    {
        var remote = ParseNormalizedVersion(remoteTagOrVersion);
        if (remote is null) return false;
        var installed = ParseNormalizedVersion(installedVersion);
        return installed is null || remote > installed;
    }

    public static bool IsTrustedAssetUrl(string? value, string tag, string assetName)
    {
        if (string.IsNullOrWhiteSpace(value) || string.IsNullOrWhiteSpace(tag) || string.IsNullOrWhiteSpace(assetName))
            return false;
        if (!Uri.TryCreate(value, UriKind.Absolute, out var uri) ||
            uri.Scheme != Uri.UriSchemeHttps ||
            !uri.Host.Equals("github.com", StringComparison.OrdinalIgnoreCase) ||
            !uri.IsDefaultPort || uri.UserInfo.Length != 0 ||
            uri.Query.Length != 0 || uri.Fragment.Length != 0)
            return false;
        return uri.AbsolutePath.Equals(
            "/surajTech-22/InvoiceVision-Child/releases/download/" +
            Uri.EscapeDataString(tag) + "/" + Uri.EscapeDataString(assetName),
            StringComparison.Ordinal);
    }

    public static bool IsProtocolAccepted(string json, string tag, out string assetName, out string expectedSha256)
    {
        assetName = string.Empty;
        expectedSha256 = string.Empty;
        try
        {
            using var doc = JsonDocument.Parse(json);
            var root = doc.RootElement;
            if (root.ValueKind != JsonValueKind.Object) return false;
            if (!root.TryGetProperty("protocol", out var p) || p.GetString() != Protocol) return false;
            if (!root.TryGetProperty("repository", out var repo) || repo.GetString() != "surajTech-22/InvoiceVision-Child") return false;
            if (!root.TryGetProperty("verification", out var verif) || verif.GetString() != "github-release-sha256-v1") return false;
            if (!root.TryGetProperty("release", out var rel) || rel.GetString() != tag) return false;
            if (!root.TryGetProperty("automatic_install_allowed", out var allowed) || allowed.ValueKind != JsonValueKind.True) return false;

            var a = root.TryGetProperty("asset", out var aEl) ? (aEl.GetString() ?? string.Empty).Trim() : string.Empty;
            var sha = root.TryGetProperty("sha256", out var hEl) ? (hEl.GetString() ?? string.Empty).Trim() : string.Empty;
            if (string.IsNullOrWhiteSpace(a) || !Regex.IsMatch(sha, @"\A[a-fA-F0-9]{64}\z", RegexOptions.CultureInvariant))
                return false;

            assetName = a;
            expectedSha256 = sha.ToLowerInvariant();
            return true;
        }
        catch
        {
            return false;
        }
    }

    private static HttpClient CreateClient()
    {
        var c = new HttpClient { Timeout = TimeSpan.FromSeconds(45) };
        c.DefaultRequestHeaders.UserAgent.ParseAdd("InvoiceVisionChild-Updater/1.0");
        c.DefaultRequestHeaders.Accept.ParseAdd("application/vnd.github+json");
        return c;
    }

    public static async Task<InvoiceVisionUpdateCheckResult> CheckForUpdatesAsync(
        string installedVersion,
        CancellationToken ct = default)
    {
        var normInstalled = ParseNormalizedVersion(installedVersion) is { } iv
            ? $"{iv.Major}.{iv.Minor}.{iv.Build}"
            : installedVersion.Trim().TrimStart('v', 'V');
        try
        {
            using var client = CreateClient();
            using var resp = await client.GetAsync(ReleaseApi, ct).ConfigureAwait(false);
            if (resp.StatusCode == HttpStatusCode.Forbidden || (int)resp.StatusCode == 429)
            {
                return new InvoiceVisionUpdateCheckResult
                {
                    Success = false,
                    InstalledVersion = normInstalled,
                    Error = $"GitHub API rate limit (HTTP {(int)resp.StatusCode}). Try again in a few minutes."
                };
            }
            resp.EnsureSuccessStatusCode();

            var raw = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
            using var doc = JsonDocument.Parse(raw);
            var rel = doc.RootElement;
            if ((rel.TryGetProperty("draft", out var d) && d.GetBoolean()) ||
                (rel.TryGetProperty("prerelease", out var pre) && pre.GetBoolean()))
            {
                return new InvoiceVisionUpdateCheckResult
                {
                    Success = true,
                    IsUpdateAvailable = false,
                    InstalledVersion = normInstalled,
                    Summary = $"Installed v{normInstalled} is current (no newer stable release)."
                };
            }

            var tag = rel.TryGetProperty("tag_name", out var tEl) ? (tEl.GetString() ?? "").Trim() : "";
            var parsedRemote = ParseNormalizedVersion(tag);
            if (parsedRemote is null)
            {
                return new InvoiceVisionUpdateCheckResult
                {
                    Success = false,
                    InstalledVersion = normInstalled,
                    Error = $"Invalid remote release tag: {tag}"
                };
            }
            var latestVer = $"{parsedRemote.Major}.{parsedRemote.Minor}.{parsedRemote.Build}";
            var notes = rel.TryGetProperty("body", out var bEl) && bEl.ValueKind == JsonValueKind.String
                ? (bEl.GetString() ?? string.Empty).Trim()
                : string.Empty;

            if (!IsNewer(tag, normInstalled))
            {
                return new InvoiceVisionUpdateCheckResult
                {
                    Success = true,
                    IsUpdateAvailable = false,
                    InstalledVersion = normInstalled,
                    LatestTag = tag,
                    LatestVersion = latestVer,
                    ReleaseNotes = notes,
                    Summary = $"Up to date — InvoiceVision Child v{normInstalled} is the latest release."
                };
            }

            string? FindAsset(string name)
            {
                if (!rel.TryGetProperty("assets", out var assets) || assets.ValueKind != JsonValueKind.Array)
                    return null;
                foreach (var a in assets.EnumerateArray())
                {
                    if (a.TryGetProperty("name", out var nEl) &&
                        string.Equals(nEl.GetString(), name, StringComparison.Ordinal) &&
                        a.TryGetProperty("browser_download_url", out var uEl))
                    {
                        return uEl.GetString();
                    }
                }
                return null;
            }

            var protoUrl = FindAsset(ProtocolAssetName);
            if (!IsTrustedAssetUrl(protoUrl, tag, ProtocolAssetName))
            {
                return new InvoiceVisionUpdateCheckResult
                {
                    Success = false,
                    InstalledVersion = normInstalled,
                    LatestTag = tag,
                    LatestVersion = latestVer,
                    Error = $"Release {tag} is missing a trusted {ProtocolAssetName} manifest."
                };
            }

            var protoJson = await client.GetStringAsync(protoUrl!, ct).ConfigureAwait(false);
            if (!IsProtocolAccepted(protoJson, tag, out var assetName, out var sha256))
            {
                return new InvoiceVisionUpdateCheckResult
                {
                    Success = false,
                    InstalledVersion = normInstalled,
                    LatestTag = tag,
                    LatestVersion = latestVer,
                    Error = $"Release {tag} failed manifest protocol/SHA-256 validation."
                };
            }

            var zipUrl = FindAsset(assetName);
            if (!IsTrustedAssetUrl(zipUrl, tag, assetName))
            {
                return new InvoiceVisionUpdateCheckResult
                {
                    Success = false,
                    InstalledVersion = normInstalled,
                    LatestTag = tag,
                    LatestVersion = latestVer,
                    Error = $"Release {tag} asset URL failed trust verification."
                };
            }

            return new InvoiceVisionUpdateCheckResult
            {
                Success = true,
                IsUpdateAvailable = true,
                InstalledVersion = normInstalled,
                LatestTag = tag,
                LatestVersion = latestVer,
                AssetName = assetName,
                AssetDownloadUrl = zipUrl!,
                ExpectedSha256 = sha256,
                ReleaseNotes = notes,
                Summary = $"Update available: v{normInstalled} → {tag} (SHA-256 verified manifest ready)."
            };
        }
        catch (Exception ex)
        {
            return new InvoiceVisionUpdateCheckResult
            {
                Success = false,
                InstalledVersion = normInstalled,
                Error = ex.Message
            };
        }
    }

    public const string UpdateLockFileName = ".iv-update.lock";

    public static string DefaultUpdateLockPath =>
        Path.Combine(InvoiceVisionSettingsStore.DefaultAutoUpdateLogDir, UpdateLockFileName);

    public static string BuildApplyUpdateScript(
        int targetPid,
        string extractDir,
        string installRoot,
        string cleanVersion,
        string attemptDir,
        string lockPath)
    {
        var safeSrc = extractDir.Replace("'", "''");
        var safeDst = installRoot.TrimEnd('\\').Replace("'", "''");
        var safeAttempt = attemptDir.Replace("'", "''");
        var safeLock = lockPath.Replace("'", "''");
        var safeVer = cleanVersion.Replace("'", "''");
        var warmDaemonInfo = Path.Combine(InvoiceVisionSettingsStore.DefaultCacheDir, "warm_daemon.json").Replace("'", "''");

        return $$"""
$ErrorActionPreference = 'SilentlyContinue'
$targetPid = {{targetPid}}
$srcDir = '{{safeSrc}}'
$dstDir = '{{safeDst}}'
$verTxt = '{{safeVer}}'
$attemptDir = '{{safeAttempt}}'
$lockPath = '{{safeLock}}'
$warmDaemonInfo = '{{warmDaemonInfo}}'

$lockStream = $null
try {
    $lockDir = Split-Path -Parent $lockPath
    if (-not (Test-Path $lockDir)) { New-Item -ItemType Directory -Path $lockDir -Force | Out-Null }
    for ($li = 0; $li -lt 60; $li++) {
        try {
            $lockStream = [IO.File]::Open($lockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
            break
        } catch {
            Start-Sleep -Milliseconds 250
        }
    }
    if ($null -eq $lockStream) { exit 4 }

    for ($i = 0; $i -lt 40; $i++) {
        if (-not (Get-Process -Id $targetPid -ErrorAction SilentlyContinue)) { break }
        Start-Sleep -Milliseconds 250
    }

    # 1. Stop warm_daemon cleanly (graceful HTTP /shutdown first, then process termination)
    $ivParentPids = @()
    if (Test-Path $warmDaemonInfo) {
        try {
            $dInfo = Get-Content -Path $warmDaemonInfo -Raw | ConvertFrom-Json
            if ($dInfo -and $dInfo.port) {
                Invoke-RestMethod -Uri ("http://127.0.0.1:" + $dInfo.port + "/shutdown") -Method Post -Body '{}' -ContentType 'application/json' -TimeoutSec 2 -ErrorAction SilentlyContinue | Out-Null
                Start-Sleep -Milliseconds 400
            }
        } catch { }
    }
    $daemonProcs = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -match 'extract_worker\.py.*--daemon' })
    foreach ($dp in $daemonProcs) {
        $ivParentPids += [int]$dp.ProcessId
        Stop-Process -Id $dp.ProcessId -Force -ErrorAction SilentlyContinue
    }

    # 2. Capture GPU worker command-line args & drain busyRequests == 0 (up to 30s) before stopping
    $workerWasRunning = $false
    $capturedWorkerExe = ''
    $capturedWorkerArgs = ''
    $wProcs = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -match 'gpu_worker_server\.py' })
    if ($wProcs.Count -gt 0) {
        $workerWasRunning = $true
        $primaryWorker = $wProcs[0]
        $origCmd = [string]$primaryWorker.CommandLine
        $capturedWorkerExe = [string]$primaryWorker.ExecutablePath
        if ($origCmd -match 'gpu_worker_server\.py["'']?\s*(.*)$') {
            $capturedWorkerArgs = $Matches[1].Trim()
        }
        $workerPort = 8081
        if ($capturedWorkerArgs -match '--port\s+(\d+)') {
            $workerPort = [int]$Matches[1]
        }
        $workerApiKey = ''
        if ($capturedWorkerArgs -match '--api-key\s+(?:"([^"]+)"|''([^'']+)''|(\S+))') {
            if ($Matches[1]) { $workerApiKey = $Matches[1] }
            elseif ($Matches[2]) { $workerApiKey = $Matches[2] }
            elseif ($Matches[3]) { $workerApiKey = $Matches[3] }
        }
        $healthHeaders = @{}
        if ($workerApiKey) { $healthHeaders['X-API-Key'] = $workerApiKey }

        for ($w = 0; $w -lt 30; $w++) {
            try {
                $hResp = Invoke-RestMethod -Uri ("http://127.0.0.1:" + $workerPort + "/health") -Headers $healthHeaders -TimeoutSec 2 -ErrorAction Stop
                if ($null -eq $hResp -or ([int]$hResp.busyRequests -le 0)) { break }
            } catch {
                break
            }
            Start-Sleep -Seconds 1
        }

        foreach ($wp in $wProcs) {
            $ivParentPids += [int]$wp.ProcessId
            Stop-Process -Id $wp.ProcessId -Force -ErrorAction SilentlyContinue
        }
    }

    # 3. Only stop llama-server.exe processes spawned by InvoiceVision (never arbitrary external llama-server instances)
    $llamaProcs = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -ieq 'llama-server.exe' -and (
            ($ivParentPids -contains [int]$_.ParentProcessId) -or
            ($_.ExecutablePath -and $_.ExecutablePath.StartsWith($dstDir, [StringComparison]::OrdinalIgnoreCase)) -or
            ($_.CommandLine -and $_.CommandLine.IndexOf($dstDir, [StringComparison]::OrdinalIgnoreCase) -ge 0)
        )
    })
    foreach ($lp in $llamaProcs) {
        Stop-Process -Id $lp.ProcessId -Force -ErrorAction SilentlyContinue
    }
    if ($workerWasRunning -or $daemonProcs.Count -gt 0 -or $llamaProcs.Count -gt 0) {
        Start-Sleep -Milliseconds 1200
    }

    # 4. Critical file copy with strict Stop semantics — NEVER overwrite VERSION.txt if any copy fails!
    $copySucceeded = $false
    try {
        $ErrorActionPreference = 'Stop'
        $filesToCopy = @(Get-ChildItem -Path $srcDir -Recurse -File)
        foreach ($f in $filesToCopy) {
            $rel = $f.FullName.Substring($srcDir.Length).TrimStart('\')
            if ($rel -like 'Runtime\*') { continue }
            $destFile = Join-Path $dstDir $rel
            $destParent = Split-Path -Parent $destFile
            if (-not (Test-Path $destParent)) { New-Item -ItemType Directory -Path $destParent -Force | Out-Null }
            $copied = $false
            for ($try = 1; $try -le 4; $try++) {
                try {
                    Copy-Item -Path $f.FullName -Destination $destFile -Force
                    $copied = $true
                    break
                } catch {
                    if ($try -ge 4) { throw }
                    Start-Sleep -Milliseconds 400
                }
            }
            if (-not $copied -or -not (Test-Path $destFile)) {
                throw "Failed to copy update file: $rel"
            }
        }
        $copySucceeded = $true
    } catch {
        $copySucceeded = $false
    } finally {
        $ErrorActionPreference = 'SilentlyContinue'
    }

    if ($copySucceeded) {
        Remove-Item -Path (Join-Path $dstDir 'Engine\__pycache__') -Recurse -Force -ErrorAction SilentlyContinue
        Remove-Item -Path (Join-Path $dstDir 'gpu_worker\__pycache__') -Recurse -Force -ErrorAction SilentlyContinue
        [IO.File]::WriteAllText((Join-Path $dstDir 'VERSION.txt'), "$verTxt`n", [Text.UTF8Encoding]::new($false))
    }

    # 5. Restart GPU worker preserving original CLI arguments
    if ($workerWasRunning) {
        $pyw = Join-Path $dstDir 'Runtime\venv\Scripts\pythonw.exe'
        if (-not (Test-Path $pyw) -and $capturedWorkerExe -and (Test-Path $capturedWorkerExe)) {
            $pyw = $capturedWorkerExe
        }
        $wpy = Join-Path $dstDir 'gpu_worker\gpu_worker_server.py'
        $restartArgs = if ($capturedWorkerArgs) { $capturedWorkerArgs } else { '--host 0.0.0.0 --port 8081 --idle-unload-sec 180' }
        if ((Test-Path $pyw) -and (Test-Path $wpy)) {
            Start-Process -FilePath $pyw -ArgumentList "-u `"$wpy`" $restartArgs" -WorkingDirectory (Split-Path -Parent $wpy) -WindowStyle Hidden
        }
    }

    $exe = Join-Path $dstDir 'InvoiceVisionChild.exe'
    if (Test-Path $exe) {
        Start-Process -FilePath $exe -WorkingDirectory $dstDir
    }
    Start-Sleep -Seconds 2
    Remove-Item -Path $attemptDir -Recurse -Force -ErrorAction SilentlyContinue
} finally {
    if ($null -ne $lockStream) {
        try { $lockStream.Close() } catch { }
        try { $lockStream.Dispose() } catch { }
    }
}
""";
    }

    public static async Task<string> DownloadVerifyAndStageInstallAsync(
        InvoiceVisionUpdateCheckResult check,
        string installRoot,
        Action<string>? onProgress = null,
        CancellationToken ct = default)
    {
        if (!check.IsUpdateAvailable || string.IsNullOrWhiteSpace(check.AssetDownloadUrl))
            throw new InvalidOperationException("No verified update is available to install.");

        var stateRoot = InvoiceVisionSettingsStore.DefaultAutoUpdateLogDir;
        Directory.CreateDirectory(stateRoot);
        var lockPath = DefaultUpdateLockPath;
        FileStream? lockStream = null;
        try
        {
            lockStream = new FileStream(lockPath, FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None);
            lockStream.SetLength(0);
            var lockBanner = Encoding.UTF8.GetBytes($"pid={Environment.ProcessId};utc={DateTime.UtcNow:O};tag={check.LatestTag}\n");
            await lockStream.WriteAsync(lockBanner, ct).ConfigureAwait(false);
            await lockStream.FlushAsync(ct).ConfigureAwait(false);
        }
        catch (IOException ex)
        {
            lockStream?.Dispose();
            throw new InvalidOperationException(
                "Another InvoiceVision update is already in progress (lock held at .iv-update.lock). Please wait a moment and try again.",
                ex);
        }

        var attemptDir = Path.Combine(stateRoot, $"manual-{check.LatestTag}-{Guid.NewGuid():N}");
        var zipPath = Path.Combine(attemptDir, check.AssetName);
        var extractDir = Path.Combine(attemptDir, "extracted");
        string applyPs1;
        try
        {
            Directory.CreateDirectory(attemptDir);

            onProgress?.Invoke($"Downloading {check.AssetName} ({check.LatestTag})...");
            using (var dlClient = CreateClient())
            {
                dlClient.Timeout = TimeSpan.FromMinutes(10);
                using var resp = await dlClient.GetAsync(check.AssetDownloadUrl, HttpCompletionOption.ResponseHeadersRead, ct).ConfigureAwait(false);
                resp.EnsureSuccessStatusCode();
                await using var src = await resp.Content.ReadAsStreamAsync(ct).ConfigureAwait(false);
                await using var dst = new FileStream(zipPath, FileMode.Create, FileAccess.Write, FileShare.None);
                await src.CopyToAsync(dst, ct).ConfigureAwait(false);
            }

            onProgress?.Invoke("Verifying SHA-256 checksum...");
            string actualSha;
            await using (var fs = File.OpenRead(zipPath))
            {
                actualSha = Convert.ToHexString(await SHA256.HashDataAsync(fs, ct).ConfigureAwait(false)).ToLowerInvariant();
            }
            if (!actualSha.Equals(check.ExpectedSha256, StringComparison.OrdinalIgnoreCase))
            {
                try { Directory.Delete(attemptDir, true); } catch { }
                throw new InvalidDataException($"SHA-256 mismatch: expected {check.ExpectedSha256}, got {actualSha}");
            }

            onProgress?.Invoke("Extracting verified release (preserving Runtime models)...");
            Directory.CreateDirectory(extractDir);
            var normRoot = Path.GetFullPath(extractDir) + Path.DirectorySeparatorChar;
            using (var archive = ZipFile.OpenRead(zipPath))
            {
                foreach (var entry in archive.Entries)
                {
                    var rel = entry.FullName.Replace('\\', '/').TrimStart('/');
                    if (rel.StartsWith("Runtime/", StringComparison.OrdinalIgnoreCase) ||
                        rel.Equals("Runtime", StringComparison.OrdinalIgnoreCase))
                        continue;
                    var outPath = Path.GetFullPath(Path.Combine(extractDir, entry.FullName));
                    if (!outPath.StartsWith(normRoot, StringComparison.OrdinalIgnoreCase))
                        throw new InvalidDataException($"Unsafe zip entry: {entry.FullName}");
                    if (string.IsNullOrEmpty(entry.Name))
                    {
                        Directory.CreateDirectory(outPath);
                        continue;
                    }
                    Directory.CreateDirectory(Path.GetDirectoryName(outPath)!);
                    entry.ExtractToFile(outPath, true);
                }
            }

            applyPs1 = Path.Combine(attemptDir, "apply_update.ps1");
            var script = BuildApplyUpdateScript(
                Environment.ProcessId,
                extractDir,
                installRoot,
                check.LatestVersion,
                attemptDir,
                lockPath);
            File.WriteAllText(applyPs1, script, Utf8NoBom);
        }
        finally
        {
            // Release C# lock handle right before launching apply_update.ps1 so the PS1 script acquires it cleanly
            lockStream.Dispose();
        }

        onProgress?.Invoke("Launching update installer...");
        var psi = new ProcessStartInfo("powershell.exe")
        {
            UseShellExecute = false,
            CreateNoWindow = true,
            WindowStyle = ProcessWindowStyle.Hidden
        };
        psi.ArgumentList.Add("-NoProfile");
        psi.ArgumentList.Add("-ExecutionPolicy");
        psi.ArgumentList.Add("Bypass");
        psi.ArgumentList.Add("-File");
        psi.ArgumentList.Add(applyPs1);
        Process.Start(psi);
        return applyPs1;
    }
}
