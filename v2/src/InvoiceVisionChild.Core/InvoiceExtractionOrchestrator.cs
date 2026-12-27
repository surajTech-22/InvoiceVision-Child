using System.Diagnostics;
using System.Globalization;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using InvoiceVisionChild.Contracts;

namespace InvoiceVisionChild.Core;

public static class InvoiceExtractionOrchestrator
{
    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        WriteIndented = true,
        PropertyNameCaseInsensitive = true
    };

    private static readonly HttpClient WarmDaemonHttp = new()
    {
        Timeout = Timeout.InfiniteTimeSpan
    };

    private static async Task<int> TryGetLiveWarmDaemonPortAsync(string sharedCacheDir, CancellationToken cancellationToken)
    {
        var daemonInfoPath = Path.Combine(sharedCacheDir, "warm_daemon.json");
        if (!File.Exists(daemonInfoPath)) return 0;
        try
        {
            var raw = await File.ReadAllTextAsync(daemonInfoPath, cancellationToken).ConfigureAwait(false);
            using var doc = JsonDocument.Parse(raw);
            if (!doc.RootElement.TryGetProperty("port", out var pEl) || !pEl.TryGetInt32(out var port) || port <= 0)
                return 0;
            using var pingCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            pingCts.CancelAfter(TimeSpan.FromMilliseconds(800));
            using var resp = await WarmDaemonHttp.GetAsync($"http://127.0.0.1:{port}/health", pingCts.Token).ConfigureAwait(false);
            return resp.IsSuccessStatusCode ? port : 0;
        }
        catch
        {
            return 0;
        }
    }

    private static async Task<bool> TrySubmitDirectToWarmDaemonAsync(
        int port,
        InvoiceExtractionRequest request,
        OcrRuntimePaths runtime,
        string[] resolvedFiles,
        string workDir,
        string workerOutput,
        string modeArg,
        Action<int, string>? onProgress,
        CancellationToken cancellationToken)
    {
        var invoiceId = Path.GetFileName(workDir) + "_" + Path.GetFileNameWithoutExtension(workerOutput);
        var extraGstins = request.ClientAdditionalGstins is { Count: > 0 }
            ? string.Join(",", request.ClientAdditionalGstins.Where(s => !string.IsNullOrWhiteSpace(s)).Select(s => s.Trim()))
            : string.Empty;

        var reqPayload = new Dictionary<string, object?>
        {
            ["invoiceId"] = invoiceId,
            ["inputs"] = resolvedFiles,
            ["output"] = workerOutput,
            ["workDir"] = workDir,
            ["mode"] = modeArg,
            ["clientGstin"] = request.ClientGstin ?? string.Empty,
            ["clientName"] = request.ClientName ?? string.Empty,
            ["clientAdditionalGstins"] = extraGstins,
            ["financialYear"] = (request.FinancialYear ?? string.Empty).Trim(),
            ["direction"] = string.IsNullOrWhiteSpace(request.DirectionHint) ? "Auto" : request.DirectionHint,
            ["memoryDb"] = string.IsNullOrWhiteSpace(request.MemoryDbPath) ? string.Empty : Path.GetFullPath(request.MemoryDbPath),
            ["cachedOcrJson"] = null,
            ["bypassOcrCache"] = request.ForceFreshOcr || request.ForceDeepRerun,
            ["forceDeepRerun"] = request.ForceDeepRerun,
            ["textModel"] = File.Exists(runtime.QwenModel) ? runtime.QwenModel : string.Empty,
            ["mmprojPath"] = File.Exists(runtime.QwenMmproj) ? runtime.QwenMmproj : string.Empty
        };

        var jsonBytes = JsonSerializer.SerializeToUtf8Bytes(reqPayload);
        onProgress?.Invoke(6, "Submitting directly to warm local OCR daemon...");

        using var extractCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        var maxWallMinutes = Math.Clamp(resolvedFiles.Length * 12, 45, 240);
        extractCts.CancelAfter(TimeSpan.FromMinutes(maxWallMinutes));

        using var reqMsg = new HttpRequestMessage(HttpMethod.Post, $"http://127.0.0.1:{port}/extract")
        {
            Content = new ByteArrayContent(jsonBytes)
        };
        reqMsg.Content.Headers.ContentType = new System.Net.Http.Headers.MediaTypeHeaderValue("application/json");

        var postTask = WarmDaemonHttp.SendAsync(reqMsg, extractCts.Token);
        var stagePct = new Dictionary<string, int>(StringComparer.OrdinalIgnoreCase)
        {
            ["QUEUED"] = 10,
            ["PREP_QR"] = 20,
            ["VISUAL_OCR"] = 45,
            ["CATEGORY_DISPATCH"] = 70,
            ["PEER_SUBAGENTS"] = 78,
            ["AUDIT"] = 85,
            ["SELF_CORRECT"] = 90,
            ["FINAL_HANDOFF"] = 96
        };
        var lastStage = string.Empty;
        while (!postTask.IsCompleted)
        {
            try
            {
                await Task.WhenAny(postTask, Task.Delay(750, extractCts.Token)).ConfigureAwait(false);
            }
            catch (OperationCanceledException)
            {
                throw;
            }
            if (postTask.IsCompleted) break;
            try
            {
                using var pCts = CancellationTokenSource.CreateLinkedTokenSource(extractCts.Token);
                pCts.CancelAfter(TimeSpan.FromMilliseconds(1500));
                using var pr = await WarmDaemonHttp.GetAsync($"http://127.0.0.1:{port}/progress?invoiceId={Uri.EscapeDataString(invoiceId)}", pCts.Token).ConfigureAwait(false);
                if (pr.IsSuccessStatusCode)
                {
                    var prTxt = await pr.Content.ReadAsStringAsync(pCts.Token).ConfigureAwait(false);
                    using var pDoc = JsonDocument.Parse(prTxt);
                    var stage = ReadStr(pDoc.RootElement, "stage");
                    if (!string.IsNullOrWhiteSpace(stage) && !string.Equals(stage, lastStage, StringComparison.OrdinalIgnoreCase))
                    {
                        lastStage = stage;
                        onProgress?.Invoke(stagePct.GetValueOrDefault(stage, 50), $"Warm daemon stage: {stage}");
                    }
                }
            }
            catch { }
        }

        using var postResp = await postTask.ConfigureAwait(false);
        if (!postResp.IsSuccessStatusCode || !File.Exists(workerOutput))
            return false;

        // Check whether the daemon output is already complete or needs Qwen escalation / 2-stage cross-check
        var outRaw = await File.ReadAllTextAsync(workerOutput, extractCts.Token).ConfigureAwait(false);
        using var outDoc = JsonDocument.Parse(outRaw);
        var outRoot = outDoc.RootElement;
        if (modeArg == "fast" || ReadBool(outRoot, "separateInvoicesDetected"))
            return true;

        var auditEl = outRoot.TryGetProperty("audit", out var aEl) && aEl.ValueKind == JsonValueKind.Object ? aEl : default;
        var fullyBalanced = auditEl.ValueKind == JsonValueKind.Object && ReadBool(auditEl, "fully_balanced");
        var missingDate = auditEl.ValueKind == JsonValueKind.Object && ReadBool(auditEl, "missing_invoice_date");
        var needsCrossCheck = auditEl.ValueKind == JsonValueKind.Object && ReadBool(auditEl, "needs_ai_crosscheck");
        var stage2Done = auditEl.ValueKind == JsonValueKind.Object &&
                         auditEl.TryGetProperty("two_stage_verification", out var tsEl) &&
                         tsEl.ValueKind == JsonValueKind.Object &&
                         ReadBool(tsEl, "stage2AiCrossChecked");

        if (fullyBalanced && !missingDate && (!needsCrossCheck || stage2Done))
            return true;

        // Escalate via the same warm daemon when Qwen is needed (avoiding any Python CLI spawn!)
        if ((!fullyBalanced || missingDate) && runtime.HasQwenHybrid)
        {
            var traceEl = outRoot.TryGetProperty("agentPipelineTrace", out var trEl) && trEl.ValueKind == JsonValueKind.Object ? trEl : default;
            var qwenUsed = traceEl.ValueKind == JsonValueKind.Object && ReadBool(traceEl, "qwenPassUsed");
            var tableClean = auditEl.ValueKind == JsonValueKind.Object &&
                             ReadBool(auditEl, "taxable_match") &&
                             ReadBool(auditEl, "tax_match") &&
                             ReadBool(auditEl, "slab_match") &&
                             ReadBool(auditEl, "grand_balanced");
            if (!(qwenUsed && tableClean))
            {
                onProgress?.Invoke(78, "Warm daemon escalating unresolved bill to Qwen3-VL-4B...");
                var escBody = JsonSerializer.SerializeToUtf8Bytes(new Dictionary<string, object?>
                {
                    ["workerOutput"] = workerOutput,
                    ["qwenModel"] = runtime.QwenModel,
                    ["qwenMmproj"] = runtime.QwenMmproj,
                    ["workDir"] = workDir,
                    ["clientGstin"] = request.ClientGstin ?? string.Empty,
                    ["clientName"] = request.ClientName ?? string.Empty,
                    ["clientAdditionalGstins"] = extraGstins,
                    ["financialYear"] = (request.FinancialYear ?? string.Empty).Trim(),
                    ["direction"] = string.IsNullOrWhiteSpace(request.DirectionHint) ? "Auto" : request.DirectionHint,
                    ["memoryDb"] = string.IsNullOrWhiteSpace(request.MemoryDbPath) ? string.Empty : Path.GetFullPath(request.MemoryDbPath),
                    ["waitOffsetSec"] = 0.0
                });
                using var escReq = new HttpRequestMessage(HttpMethod.Post, $"http://127.0.0.1:{port}/escalate-qwen")
                {
                    Content = new ByteArrayContent(escBody)
                };
                escReq.Content.Headers.ContentType = new System.Net.Http.Headers.MediaTypeHeaderValue("application/json");
                using var escResp = await WarmDaemonHttp.SendAsync(escReq, extractCts.Token).ConfigureAwait(false);
                if (!escResp.IsSuccessStatusCode)
                    return false;
            }
        }

        // Re-check whether Stage-2 AI cross-check is still needed after escalation
        var latestRaw = await File.ReadAllTextAsync(workerOutput, extractCts.Token).ConfigureAwait(false);
        using var latestDoc = JsonDocument.Parse(latestRaw);
        var lAudit = latestDoc.RootElement.TryGetProperty("audit", out var laEl) && laEl.ValueKind == JsonValueKind.Object ? laEl : default;
        var lNeedsXv = lAudit.ValueKind == JsonValueKind.Object && ReadBool(lAudit, "needs_ai_crosscheck");
        var lStage2Done = lAudit.ValueKind == JsonValueKind.Object &&
                          lAudit.TryGetProperty("two_stage_verification", out var ltsEl) &&
                          ltsEl.ValueKind == JsonValueKind.Object &&
                          ReadBool(ltsEl, "stage2AiCrossChecked");
        if (lNeedsXv && !lStage2Done && File.Exists(runtime.QwenModel))
        {
            onProgress?.Invoke(90, "Warm daemon running Stage 2 AI cross-check...");
            var xvBody = JsonSerializer.SerializeToUtf8Bytes(new Dictionary<string, object?>
            {
                ["workerOutput"] = workerOutput,
                ["textModel"] = runtime.QwenModel,
                ["mmprojPath"] = File.Exists(runtime.QwenMmproj) ? runtime.QwenMmproj : string.Empty,
                ["workDir"] = workDir,
                ["clientGstin"] = request.ClientGstin ?? string.Empty,
                ["clientName"] = request.ClientName ?? string.Empty,
                ["clientAdditionalGstins"] = extraGstins,
                ["financialYear"] = (request.FinancialYear ?? string.Empty).Trim(),
                ["direction"] = string.IsNullOrWhiteSpace(request.DirectionHint) ? "Auto" : request.DirectionHint,
                ["memoryDb"] = string.IsNullOrWhiteSpace(request.MemoryDbPath) ? string.Empty : Path.GetFullPath(request.MemoryDbPath)
            });
            using var xvReq = new HttpRequestMessage(HttpMethod.Post, $"http://127.0.0.1:{port}/cross-verify")
            {
                Content = new ByteArrayContent(xvBody)
            };
            xvReq.Content.Headers.ContentType = new System.Net.Http.Headers.MediaTypeHeaderValue("application/json");
            using var xvResp = await WarmDaemonHttp.SendAsync(xvReq, extractCts.Token).ConfigureAwait(false);
            if (!xvResp.IsSuccessStatusCode)
                return false;
        }

        return File.Exists(workerOutput);
    }

    public static string ComputeSha256(string filePath)
    {
        using var stream = File.OpenRead(filePath);
        return Convert.ToHexString(SHA256.HashData(stream));
    }

    public static void WriteJsonAtomically<T>(string destinationPath, T payload)
    {
        var full = Path.GetFullPath(destinationPath);
        Directory.CreateDirectory(Path.GetDirectoryName(full)!);
        var tmp = full + ".tmp";
        var json = JsonSerializer.Serialize(payload, JsonOptions);
        File.WriteAllText(tmp, json, new UTF8Encoding(false));
        File.Move(tmp, full, overwrite: true);
    }

    public static async Task<InvoiceExtractionResult> ExtractAsync(
        InvoiceExtractionRequest request,
        OcrRuntimePaths? runtimeOverride = null,
        Action<int, string>? onProgress = null,
        CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(request);
        if (request.SourceFiles.Count == 0)
            throw new ArgumentException("At least one source image or PDF is required.", nameof(request));

        var resolvedFiles = request.SourceFiles.Select(Path.GetFullPath).ToArray();
        foreach (var f in resolvedFiles)
        {
            if (!File.Exists(f))
                throw new FileNotFoundException("Source invoice file not found.", f);
        }

        var runtime = runtimeOverride ?? OcrRuntimeLocator.Locate();
        if (!runtime.IsReady)
            throw new InvalidOperationException("InvoiceVision runtime is not ready: " + string.Join(", ", runtime.GetMissingComponents()));

        var initialDigests = resolvedFiles.Select(f => new SourceFileDigest
        {
            Path = f,
            Sha256 = ComputeSha256(f),
            FileBytes = new FileInfo(f).Length
        }).ToArray();

        var workDir = string.IsNullOrWhiteSpace(request.WorkDirectory)
            ? Path.Combine(
                string.IsNullOrWhiteSpace(request.OutputPath) ? Path.GetTempPath() : Path.GetDirectoryName(Path.GetFullPath(request.OutputPath))!,
                "work_" + request.RequestId)
            : Path.GetFullPath(request.WorkDirectory);
        Directory.CreateDirectory(workDir);
        var workerOutput = Path.Combine(workDir, "worker_output.json");
        if (File.Exists(workerOutput)) File.Delete(workerOutput);

        var modeArg = (request.Mode ?? "hybrid").Trim().ToLowerInvariant() switch
        {
            "fast" => "fast",
            "qwen" => "qwen",
            _ => "hybrid"
        };

        var sharedCacheDir = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "InvoiceVisionChild",
            "Cache");
        Directory.CreateDirectory(sharedCacheDir);

        // Fast path: submit directly over loopback HTTP when warm_daemon is already alive (skips Python CLI startup)
        var usedDirectDaemon = false;
        var hasCachedOcrOverride = !(request.ForceFreshOcr || request.ForceDeepRerun) &&
                                   request.CachedPageOcrTexts.Count == resolvedFiles.Length &&
                                   request.CachedPageOcrTexts.All(t => !string.IsNullOrWhiteSpace(t));
        if (runtimeOverride is null &&
            !hasCachedOcrOverride &&
            modeArg is "hybrid" or "fast" &&
            !string.Equals(Environment.GetEnvironmentVariable("AAH_IVC_NO_DAEMON"), "1", StringComparison.Ordinal))
        {
            var livePort = await TryGetLiveWarmDaemonPortAsync(sharedCacheDir, cancellationToken).ConfigureAwait(false);
            if (livePort > 0)
            {
                try
                {
                    usedDirectDaemon = await TrySubmitDirectToWarmDaemonAsync(
                        livePort, request, runtime, resolvedFiles, workDir, workerOutput, modeArg, onProgress, cancellationToken).ConfigureAwait(false);
                }
                catch (OperationCanceledException)
                {
                    throw;
                }
                catch
                {
                    usedDirectDaemon = false;
                }
            }
        }

        if (!usedDirectDaemon)
        {
            var psi = new ProcessStartInfo(runtime.PythonExe)
            {
                WorkingDirectory = Path.GetDirectoryName(runtime.WorkerScript)!,
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true
            };
            psi.Environment["PYTHONDONTWRITEBYTECODE"] = "1";
            psi.ArgumentList.Add("-B");
            psi.ArgumentList.Add("-u");
            psi.ArgumentList.Add(runtime.WorkerScript);
            foreach (var file in resolvedFiles)
            {
                psi.ArgumentList.Add("--input");
                psi.ArgumentList.Add(file);
            }
            psi.ArgumentList.Add("--output");
            psi.ArgumentList.Add(workerOutput);
            psi.ArgumentList.Add("--work-dir");
            psi.ArgumentList.Add(workDir);
            psi.ArgumentList.Add("--cache-dir");
            psi.ArgumentList.Add(sharedCacheDir);
            psi.ArgumentList.Add("--idle-timeout");
            psi.ArgumentList.Add("1200");
            psi.ArgumentList.Add("--mode");
            psi.ArgumentList.Add(modeArg);
            if (!string.IsNullOrWhiteSpace(request.ClientGstin))
            {
                psi.ArgumentList.Add("--client-gstin");
                psi.ArgumentList.Add(request.ClientGstin);
            }
            if (!string.IsNullOrWhiteSpace(request.ClientName))
            {
                psi.ArgumentList.Add("--client-name");
                psi.ArgumentList.Add(request.ClientName);
            }
            if (request.ClientAdditionalGstins is { Count: > 0 })
            {
                var extraGstins = string.Join(",", request.ClientAdditionalGstins.Where(s => !string.IsNullOrWhiteSpace(s)).Select(s => s.Trim()));
                if (!string.IsNullOrWhiteSpace(extraGstins))
                {
                    psi.ArgumentList.Add("--client-additional-gstins");
                    psi.ArgumentList.Add(extraGstins);
                }
            }
            if (!string.IsNullOrWhiteSpace(request.FinancialYear))
            {
                psi.ArgumentList.Add("--financial-year");
                psi.ArgumentList.Add(request.FinancialYear.Trim());
            }
            if (!string.IsNullOrWhiteSpace(request.DirectionHint))
            {
                psi.ArgumentList.Add("--direction");
                psi.ArgumentList.Add(request.DirectionHint);
            }
            psi.ArgumentList.Add("--llama-server");
            psi.ArgumentList.Add(runtime.LlamaServerExe);
            psi.ArgumentList.Add("--lighton-model");
            psi.ArgumentList.Add(runtime.LightOnModel);
            psi.ArgumentList.Add("--lighton-mmproj");
            psi.ArgumentList.Add(runtime.LightOnMmproj);
            if (runtime.HasQwenHybrid)
            {
                psi.ArgumentList.Add("--qwen-model");
                psi.ArgumentList.Add(runtime.QwenModel);
                psi.ArgumentList.Add("--qwen-mmproj");
                psi.ArgumentList.Add(runtime.QwenMmproj);
            }
            if (!string.IsNullOrWhiteSpace(runtime.PaddleXCacheDir))
            {
                psi.ArgumentList.Add("--paddlex-cache");
                psi.ArgumentList.Add(runtime.PaddleXCacheDir);
            }
            if (!string.IsNullOrWhiteSpace(request.MemoryDbPath))
            {
                psi.ArgumentList.Add("--memory-db");
                psi.ArgumentList.Add(Path.GetFullPath(request.MemoryDbPath));
            }
            if (request.ForceFreshOcr || request.ForceDeepRerun)
            {
                psi.ArgumentList.Add("--no-ocr-cache");
            }
            else if (hasCachedOcrOverride)
            {
                var cachedOcrPath = Path.Combine(workDir, "cached_ocr.json");
                WriteJsonAtomically(cachedOcrPath, request.CachedPageOcrTexts);
                psi.ArgumentList.Add("--cached-ocr-json");
                psi.ArgumentList.Add(cachedOcrPath);
            }
            if (request.ForceDeepRerun)
            {
                psi.ArgumentList.Add("--force-deep");
            }
            psi.ArgumentList.Add("--progress");

            onProgress?.Invoke(2, "Starting InvoiceVision v2 OCR worker...");

            // Auto-retry once on transient Windows warm-daemon / console termination codes (e.g. 1073807364 / 0x40010004)
            var stderr = string.Empty;
            var stdoutLog = new StringBuilder();
            var exitCode = -1;
            for (var attempt = 1; attempt <= 2; attempt++)
            {
                stdoutLog.Clear();
                using var proc = new Process { StartInfo = psi };
                if (!proc.Start())
                    throw new IOException("Failed to launch InvoiceVision Python OCR worker.");

                var idleTimeout = TimeSpan.FromMinutes(8);
                var maxWallMinutes = Math.Clamp(resolvedFiles.Length * 12, 45, 240);
                using var hardCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
                hardCts.CancelAfter(TimeSpan.FromMinutes(maxWallMinutes));
                using var idleCts = CancellationTokenSource.CreateLinkedTokenSource(hardCts.Token);
                idleCts.CancelAfter(idleTimeout);

                var stderrTask = proc.StandardError.ReadToEndAsync(idleCts.Token);
                var stdoutTask = Task.Run(async () =>
                {
                    string? line;
                    while ((line = await proc.StandardOutput.ReadLineAsync(idleCts.Token).ConfigureAwait(false)) is not null)
                    {
                        try { idleCts.CancelAfter(idleTimeout); } catch { }
                        stdoutLog.AppendLine(line);
                        if (line.StartsWith("PROGRESS|", StringComparison.Ordinal))
                        {
                            var parts = line.Split('|', 3);
                            if (parts.Length == 3 && int.TryParse(parts[1], NumberStyles.Integer, CultureInfo.InvariantCulture, out var pct))
                                onProgress?.Invoke(pct, parts[2]);
                        }
                    }
                }, idleCts.Token);

                try
                {
                    await Task.WhenAll(stdoutTask, stderrTask, proc.WaitForExitAsync(idleCts.Token)).ConfigureAwait(false);
                }
                catch (OperationCanceledException)
                {
                    try { if (!proc.HasExited) proc.Kill(entireProcessTree: true); } catch { }
                    if (cancellationToken.IsCancellationRequested) throw;
                    if (hardCts.IsCancellationRequested)
                        throw new TimeoutException($"InvoiceVision OCR extraction exceeded {maxWallMinutes} minutes total.");
                    throw new TimeoutException("InvoiceVision OCR extraction stalled for 8 minutes without progress.");
                }

                stderr = await stderrTask.ConfigureAwait(false);
                exitCode = proc.ExitCode;
                if (exitCode == 0 && File.Exists(workerOutput))
                    break;

                var isTransientTerm = exitCode is 1073807364 or -1073741510 or -1073741819;
                if (attempt == 1 && isTransientTerm && !cancellationToken.IsCancellationRequested)
                {
                    onProgress?.Invoke(5, $"Warm OCR daemon restarted (exit {exitCode}) — auto-retrying cleanly...");
                    await Task.Delay(1500, cancellationToken).ConfigureAwait(false);
                    continue;
                }
                break;
            }

            if (exitCode != 0 || !File.Exists(workerOutput))
            {
                var detail = (stderr + "\n" + stdoutLog).Trim();
                if (detail.Length > 1000) detail = detail[^1000..];
                throw new InvalidOperationException($"InvoiceVision worker failed (exit {exitCode}): {detail}");
            }
        }

        // Verify source files were never mutated during extraction
        for (var i = 0; i < initialDigests.Length; i++)
        {
            var currentHash = ComputeSha256(initialDigests[i].Path);
            if (!currentHash.Equals(initialDigests[i].Sha256, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException($"Source file changed on disk during extraction: {initialDigests[i].Path}");
        }

        var workerJson = await File.ReadAllTextAsync(workerOutput, cancellationToken).ConfigureAwait(false);
        var result = ConvertWorkerPayloadToResult(workerJson, request, initialDigests);
        InvoiceMathVerifier.Verify(result, request.ClientGstin, request.DirectionHint, request.ClientAdditionalGstins);
        AgentCalculationEngine.BuildOrRefreshAgentViews(result);

        if (!string.IsNullOrWhiteSpace(request.OutputPath))
            WriteJsonAtomically(request.OutputPath, result);

        onProgress?.Invoke(100, $"Completed in {result.ElapsedSeconds:0.0}s · {result.EngineUsed}");
        return result;
    }

    public static InvoiceExtractionResult ConvertWorkerPayloadToResult(
        string workerJson,
        InvoiceExtractionRequest request,
        IReadOnlyList<SourceFileDigest> sourceDigests)
    {
        using var doc = JsonDocument.Parse(workerJson);
        var root = doc.RootElement;
        var canon = root.GetProperty("canonical");

        var result = new InvoiceExtractionResult
        {
            RequestId = request.RequestId,
            ClientId = request.ClientId,
            ClientCode = request.ClientCode,
            FinancialYear = request.FinancialYear,
            EngineUsed = ReadStr(root, "engineUsed"),
            ExtractedUtc = DateTime.UtcNow,
            ElapsedSeconds = ReadDouble(root, "elapsedSec"),
            DocumentType = ReadStr(canon, "documentType", "Tax Invoice"),
            InvoiceNumber = ReadStr(canon, "invoiceNumber"),
            InvoiceDate = ReadStr(canon, "invoiceDate"),
            PlaceOfSupply = ReadStr(canon, "placeOfSupply"),
            Irn = ReadStr(canon, "irn"),
            AckNo = ReadStr(canon, "ackNo"),
            AckDate = ReadStr(canon, "ackDate"),
            ReverseCharge = ReadBool(canon, "reverseCharge"),
            TaxableTotal = ReadDec(canon, "taxableTotal"),
            DiscountTotal = ReadDec(canon, "discountTotal"),
            CgstTotal = ReadDec(canon, "cgstTotal"),
            SgstTotal = ReadDec(canon, "sgstTotal"),
            IgstTotal = ReadDec(canon, "igstTotal"),
            CessTotal = ReadDec(canon, "cessTotal"),
            CreditNoteTotal = ReadDec(canon, "creditNoteTotal"),
            OtherCharges = ReadDec(canon, "otherCharges"),
            RoundOff = ReadDec(canon, "roundOff"),
            InvoiceTotal = ReadDec(canon, "invoiceTotal"),
            TaxBasis = ReadStr(canon, "taxBasis", "Exclusive"),
            InvoiceDiscount = ReadDec(canon, "invoiceDiscount"),
            PostTaxDiscountTotal = ReadDec(canon, "postTaxDiscountTotal"),
            DiscountMode = ReadStr(canon, "discountMode", "PreTax"),
            RawOcrText = ReadStr(root, "rawOcrText"),
            RawTablesHtml = ReadStrArray(root, "rawTablesHtml"),
            RenderedPageImages = ReadStrArray(root, "renderedPageImages"),
            PreprocessedPageImages = ReadStrArray(root, "preprocessedImages"),
            SourceFiles = sourceDigests.ToList(),
            VerificationRoute = root.TryGetProperty("verificationRoute", out var vrEl) && vrEl.ValueKind == JsonValueKind.Object ? vrEl.Clone() : null,
            LogoMatch = root.TryGetProperty("logoMatch", out var lmEl) && lmEl.ValueKind == JsonValueKind.Object ? lmEl.Clone() : null
        };

        if ((result.CgstTotal + result.SgstTotal + result.IgstTotal) > 0m &&
            (string.IsNullOrWhiteSpace(result.DocumentType) ||
             result.DocumentType.Equals("Bill of Supply", StringComparison.OrdinalIgnoreCase) ||
             result.DocumentType.Equals("Invoice", StringComparison.OrdinalIgnoreCase) ||
             result.DocumentType.Equals("Tax Invoice / Bill of Supply", StringComparison.OrdinalIgnoreCase)))
        {
            result.DocumentType = "Tax Invoice";
        }

        if (canon.TryGetProperty("seller", out var sellerEl))
        {
            result.Seller.Name = ReadStr(sellerEl, "name");
            result.Seller.Gstin = GstChecksumValidator.NormalizeGstin(ReadStr(sellerEl, "gstin"));
            result.Seller.Address = ReadStr(sellerEl, "address");
            var rawSellerPan = ReadStr(sellerEl, "pan").ToUpperInvariant();
            result.Seller.Pan = GstChecksumValidator.IsValidGstin(result.Seller.Gstin)
                ? result.Seller.Gstin.Substring(2, 10)
                : rawSellerPan;
            result.Seller.Pincode = ReadStr(sellerEl, "pincode");
        }
        if (canon.TryGetProperty("buyer", out var buyerEl))
        {
            result.Buyer.Name = ReadStr(buyerEl, "name");
            result.Buyer.Gstin = GstChecksumValidator.NormalizeGstin(ReadStr(buyerEl, "gstin"));
            result.Buyer.Address = ReadStr(buyerEl, "address");
            var rawBuyerPan = ReadStr(buyerEl, "pan").ToUpperInvariant();
            result.Buyer.Pan = GstChecksumValidator.IsValidGstin(result.Buyer.Gstin)
                ? result.Buyer.Gstin.Substring(2, 10)
                : (!string.IsNullOrWhiteSpace(result.Seller.Pan) && rawBuyerPan == result.Seller.Pan ? string.Empty : rawBuyerPan);
            result.Buyer.Pincode = ReadStr(buyerEl, "pincode");
        }

        if (root.TryGetProperty("qrInfo", out var qrInfo) &&
            qrInfo.TryGetProperty("raw_codes", out var rawCodesEl) &&
            rawCodesEl.ValueKind == JsonValueKind.Array)
        {
            var rawCodes = rawCodesEl.EnumerateArray()
                .Select(x => x.GetString() ?? string.Empty)
                .Where(s => s.Length > 0)
                .ToArray();
            result.QrEvidence = EInvoiceQrDecoder.TryDecode(rawCodes);
            // Fall back to Python's parsed UPI GST QR metadata when no signed NIC e-Invoice JWT was present
            if (result.QrEvidence is null &&
                qrInfo.TryGetProperty("upi_meta", out var upiEl) &&
                upiEl.ValueKind == JsonValueKind.Object)
            {
                var uSeller = ReadStr(upiEl, "sellerGstin");
                var uDoc = ReadStr(upiEl, "invoiceNo");
                var uDate = ReadStr(upiEl, "invoiceDate");
                var uAmt = ReadDec(upiEl, "amount");
                if (!string.IsNullOrWhiteSpace(uSeller) || !string.IsNullOrWhiteSpace(uDoc) || uAmt > 0m)
                {
                    result.QrEvidence = new EInvoiceQrInfo
                    {
                        Detected = true,
                        SellerGstin = uSeller,
                        DocNo = uDoc,
                        DocDate = uDate,
                        TotalValue = uAmt,
                        DocType = "UPI-GST-QR"
                    };
                }
            }
        }

        if (result.QrEvidence is { } qrEv)
        {
            if (string.IsNullOrWhiteSpace(result.Irn) && !string.IsNullOrWhiteSpace(qrEv.Irn))
                result.Irn = qrEv.Irn;
            if (!string.IsNullOrWhiteSpace(result.Irn) && string.IsNullOrWhiteSpace(qrEv.Irn))
                qrEv.Irn = result.Irn;
            if (string.IsNullOrWhiteSpace(result.AckNo) && !string.IsNullOrWhiteSpace(qrEv.AckNo))
                result.AckNo = qrEv.AckNo;
            if (!string.IsNullOrWhiteSpace(result.AckNo) && string.IsNullOrWhiteSpace(qrEv.AckNo))
                qrEv.AckNo = result.AckNo;
            if (string.IsNullOrWhiteSpace(result.AckDate) && !string.IsNullOrWhiteSpace(qrEv.AckDate))
                result.AckDate = qrEv.AckDate;
            if (!string.IsNullOrWhiteSpace(result.AckDate) && string.IsNullOrWhiteSpace(qrEv.AckDate))
                qrEv.AckDate = result.AckDate;
        }

        if (canon.TryGetProperty("rows", out var rowsEl) && rowsEl.ValueKind == JsonValueKind.Array)
        {
            var isInclDoc = result.TaxBasis.Equals("Inclusive", StringComparison.OrdinalIgnoreCase);
            var lineNo = 0;
            foreach (var r in rowsEl.EnumerateArray())
            {
                lineNo++;
                var txVal = ReadDec(r, "taxable");
                var ltVal = ReadDec(r, "lineTotal");
                var gstRateVal = ReadDec(r, "gstRate");
                var ocrBase = ReadDec(r, "ocrBaseAmount");
                if (ocrBase <= 0m) ocrBase = isInclDoc ? (ltVal > 0m ? ltVal : txVal) : (txVal > 0m ? txVal : ltVal);
                var ocrRawRate = ReadDec(r, "ocrRawGstRate");
                if (ocrRawRate <= 0m && gstRateVal > 0m) ocrRawRate = gstRateVal;
                var rateSource = ReadStr(r, "gstRateSource", gstRateVal == 0m ? "explicit_zero" : "ocr");
                var rowKind = ReadStr(r, "rowKind", "Item");
                var lockRate = ReadBool(r, "lockGstRate") || string.Equals(rateSource, "explicit_zero", StringComparison.OrdinalIgnoreCase);
                result.Rows.Add(new InvoiceLineItem
                {
                    LineNumber = lineNo,
                    Description = ReadStr(r, "description"),
                    HsnSac = ReadStr(r, "hsnSac"),
                    Quantity = ReadDec(r, "quantity"),
                    Unit = ReadStr(r, "unit"),
                    Rate = ReadDec(r, "rate"),
                    Discount = ReadDec(r, "discount"),
                    Taxable = txVal,
                    GstRate = gstRateVal,
                    Cgst = ReadDec(r, "cgst"),
                    Sgst = ReadDec(r, "sgst"),
                    Igst = ReadDec(r, "igst"),
                    Cess = ReadDec(r, "cess"),
                    LineTotal = ltVal,
                    OcrBaseAmount = ocrBase,
                    OcrRawGstRate = ocrRawRate,
                    GstRateSource = rateSource,
                    RowKind = rowKind,
                    LockGstRate = lockRate
                });
            }
        }

        if (canon.TryGetProperty("gstSlabs", out var slabsEl) && slabsEl.ValueKind == JsonValueKind.Array)
        {
            foreach (var s in slabsEl.EnumerateArray())
            {
                result.GstSlabs.Add(new InvoiceGstSlab
                {
                    GstRate = ReadDec(s, "gstRate"),
                    Taxable = ReadDec(s, "taxable"),
                    Cgst = ReadDec(s, "cgst"),
                    Sgst = ReadDec(s, "sgst"),
                    Igst = ReadDec(s, "igst"),
                    Cess = ReadDec(s, "cess"),
                    CombinedTax = ReadDec(s, "combinedTax")
                });
            }
        }

        if (root.TryGetProperty("supplierMemory", out var memEl) && memEl.ValueKind == JsonValueKind.Object)
        {
            result.SupplierMemory = new SupplierMemorySummary
            {
                ProfileFound = ReadBool(memEl, "profileFound"),
                Gstin = ReadStr(memEl, "gstin"),
                CanonicalName = ReadStr(memEl, "canonicalName"),
                ConfirmedCount = memEl.TryGetProperty("confirmedCount", out var cc) && cc.TryGetInt32(out var ci) ? ci : 0,
                PreferredDirection = ReadStr(memEl, "preferredDirection"),
                PreferredRecognitionMode = ReadStr(memEl, "preferredRecognitionMode"),
                AppliedRules = ReadStrArray(memEl, "appliedRules")
            };
        }

        // Resolve Seller/Buyer vs primary + additional Client GSTINs to assign Purchase/Sales direction cleanly
        var clientGstin = GstChecksumValidator.NormalizeGstin(request.ClientGstin);
        var allClientGstins = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        if (clientGstin.Length == 15) allClientGstins.Add(clientGstin);
        if (request.ClientAdditionalGstins is not null)
        {
            foreach (var ag in request.ClientAdditionalGstins)
            {
                var ng = GstChecksumValidator.NormalizeGstin(ag);
                if (ng.Length == 15) allClientGstins.Add(ng);
            }
        }
        var clientIsSeller = allClientGstins.Count > 0 && allClientGstins.Contains(result.Seller.Gstin);
        var clientIsBuyer = allClientGstins.Count > 0 && allClientGstins.Contains(result.Buyer.Gstin);

        if (clientIsSeller && !clientIsBuyer) result.Direction = "Sales";
        else if (clientIsBuyer && !clientIsSeller) result.Direction = "Purchase";
        else if (request.DirectionHint.Equals("Sales", StringComparison.OrdinalIgnoreCase) ||
                 request.DirectionHint.Equals("Purchase", StringComparison.OrdinalIgnoreCase))
            result.Direction = request.DirectionHint;
        else if (result.SupplierMemory is { ProfileFound: true, ConfirmedCount: > 0 } mem &&
                 (mem.PreferredDirection.Equals("Purchase", StringComparison.OrdinalIgnoreCase) ||
                  mem.PreferredDirection.Equals("Sales", StringComparison.OrdinalIgnoreCase)) &&
                 string.IsNullOrWhiteSpace(result.Buyer.Gstin) &&
                 GstChecksumValidator.IsValidGstin(result.Seller.Gstin) &&
                 !result.Seller.Gstin.Equals(clientGstin, StringComparison.OrdinalIgnoreCase))
            result.Direction = mem.PreferredDirection;
        else
            result.Direction = "Unknown";

        if (clientGstin.Length == 15 && !string.IsNullOrWhiteSpace(request.ClientName))
        {
            if (clientIsBuyer && string.IsNullOrWhiteSpace(result.Buyer.Name))
                result.Buyer.Name = request.ClientName.Trim();
            else if (clientIsSeller && string.IsNullOrWhiteSpace(result.Seller.Name))
                result.Seller.Name = request.ClientName.Trim();
        }

        if (root.TryGetProperty("audit", out var auditEl) && auditEl.ValueKind == JsonValueKind.Object)
        {
            var blocking = ReadStrArray(auditEl, "blocking_issues");
            foreach (var issue in blocking)
            {
                if (!string.IsNullOrWhiteSpace(issue))
                {
                    if (!result.WorkerBlockingIssues.Contains(issue, StringComparer.OrdinalIgnoreCase))
                        result.WorkerBlockingIssues.Add(issue);
                    if (!result.Verification.Errors.Contains(issue, StringComparer.OrdinalIgnoreCase))
                        result.Verification.Errors.Add(issue);
                }
            }
            if (blocking.Count > 0 || (auditEl.TryGetProperty("fully_balanced", out var fb) && fb.ValueKind == JsonValueKind.False))
            {
                if (result.WorkerBlockingIssues.Count == 0)
                    result.WorkerBlockingIssues.Add("Worker GST audit reported invoice not fully balanced.");
                result.Verification.IsBalanced = false;
                result.Status = "ReviewRequired";
            }
        }

        if (root.TryGetProperty("separateInvoicesDetected", out var sepDetEl) && sepDetEl.ValueKind == JsonValueKind.True)
        {
            result.SeparateInvoicesDetected = true;
            result.SeparateInvoiceSummary = ReadStr(root, "separateInvoiceSummary");
            result.Verification.IsBalanced = false;
            result.Status = "ActionRequired";
        }

        if (root.TryGetProperty("pagePreprocessOrientations", out var ppoArr) && ppoArr.ValueKind == JsonValueKind.Array)
        {
            foreach (var degEl in ppoArr.EnumerateArray())
            {
                if (degEl.TryGetInt32(out var dVal) && dVal is 0 or 90 or 180 or 270)
                    result.PagePreprocessOrientations.Add(dVal);
                else
                    result.PagePreprocessOrientations.Add(0);
            }
        }
        else if (root.TryGetProperty("preprocessing", out var prepArr) && prepArr.ValueKind == JsonValueKind.Array)
        {
            foreach (var prEl in prepArr.EnumerateArray())
            {
                var oriStr = prEl.ValueKind == JsonValueKind.Object ? ReadStr(prEl, "ori_label") : string.Empty;
                result.PagePreprocessOrientations.Add(
                    int.TryParse(oriStr, NumberStyles.Integer, CultureInfo.InvariantCulture, out var parsedOri) && parsedOri is 0 or 90 or 180 or 270
                        ? parsedOri
                        : 0);
            }
        }

        if (root.TryGetProperty("agentRegions", out var regArr) && regArr.ValueKind == JsonValueKind.Array)
        {
            foreach (var regEl in regArr.EnumerateArray())
            {
                if (regEl.ValueKind != JsonValueKind.Object) continue;
                var x1 = ReadDouble(regEl, "x1");
                var y1 = ReadDouble(regEl, "y1");
                var x2 = ReadDouble(regEl, "x2");
                var y2 = ReadDouble(regEl, "y2");
                var hasReg = regEl.TryGetProperty("hasRegion", out var hrEl) &&
                             (hrEl.ValueKind == JsonValueKind.True || hrEl.ValueKind == JsonValueKind.False)
                    ? hrEl.ValueKind == JsonValueKind.True
                    : (x2 - x1 > 0.01 && y2 - y1 > 0.01);
                var srcEng = ReadStr(regEl, "sourceEngine", "Auto");
                var extBy = ReadStr(regEl, "extractedBy");
                if (string.IsNullOrWhiteSpace(extBy)) extBy = srcEng;
                var box = new AgentRegionBox
                {
                    RegionId = ReadStr(regEl, "regionId"),
                    AgentName = ReadStr(regEl, "agentName"),
                    DisplayName = ReadStr(regEl, "displayName"),
                    PageIndex = regEl.TryGetProperty("pageIndex", out var pi) && pi.TryGetInt32(out var piVal) ? piVal : 0,
                    X1 = x1,
                    Y1 = y1,
                    X2 = x2,
                    Y2 = y2,
                    HasRegion = hasReg,
                    IsUserDrawn = ReadBool(regEl, "isUserDrawn"),
                    DetectedOrientationDeg = regEl.TryGetProperty("detectedOrientationDeg", out var od) && od.TryGetInt32(out var odVal) ? odVal : 0,
                    PreprocessOrientationDeg = regEl.TryGetProperty("preprocessOrientationDeg", out var po) && po.TryGetInt32(out var poVal)
                        ? poVal
                        : (regEl.TryGetProperty("pageIndex", out var pi2) && pi2.TryGetInt32(out var pi2Val) && pi2Val >= 0 && pi2Val < result.PagePreprocessOrientations.Count
                            ? result.PagePreprocessOrientations[pi2Val]
                            : 0),
                    Passed = !regEl.TryGetProperty("passed", out var pEl) || pEl.ValueKind == JsonValueKind.True,
                    Summary = ReadStr(regEl, "summary"),
                    IssueText = ReadStr(regEl, "issueText"),
                    FormulaText = ReadStr(regEl, "formulaText"),
                    SourceEngine = srcEng,
                    ExtractedBy = extBy,
                    SubAgent = ReadStr(regEl, "subAgent"),
                    ChildAgent = ReadStr(regEl, "childAgent"),
                    ProvenanceChain = ReadStr(regEl, "provenanceChain"),
                    UserHint = ReadStr(regEl, "userHint"),
                    IsModified = ReadBool(regEl, "isModified")
                };
                if (regEl.TryGetProperty("properties", out var propsEl) && propsEl.ValueKind == JsonValueKind.Object)
                {
                    foreach (var p in propsEl.EnumerateObject())
                    {
                        box.Properties[p.Name] = p.Value.ValueKind == JsonValueKind.String
                            ? (p.Value.GetString() ?? string.Empty)
                            : p.Value.ToString();
                    }
                }
                if (!string.IsNullOrWhiteSpace(box.AgentName))
                    result.AgentRegions.Add(box);
            }
        }

        if (root.TryGetProperty("pendingLearnedLabels", out var pendArr) && pendArr.ValueKind == JsonValueKind.Array)
        {
            foreach (var pEl in pendArr.EnumerateArray())
            {
                if (pEl.ValueKind != JsonValueKind.Object) continue;
                var lbl = new PendingLearnedLabel
                {
                    AgentName = ReadStr(pEl, "agentName"),
                    FieldRole = ReadStr(pEl, "fieldRole"),
                    LabelText = ReadStr(pEl, "labelText"),
                    LabelNorm = ReadStr(pEl, "labelNorm"),
                    UserHint = ReadStr(pEl, "userHint"),
                    DiscountMode = ReadStr(pEl, "discountMode"),
                    Source = ReadStr(pEl, "source")
                };
                if (!string.IsNullOrWhiteSpace(lbl.AgentName) && !string.IsNullOrWhiteSpace(lbl.LabelText))
                    result.PendingLearnedLabels.Add(lbl);
            }
        }

        if (root.TryGetProperty("skippedConflictLabels", out var skipArr) && skipArr.ValueKind == JsonValueKind.Array)
        {
            foreach (var sEl in skipArr.EnumerateArray())
            {
                if (sEl.ValueKind != JsonValueKind.Object) continue;
                var sk = new SkippedConflictLabel
                {
                    LabelText = ReadStr(sEl, "labelText"),
                    RequestedAgent = ReadStr(sEl, "requestedAgent"),
                    OwnerAgent = ReadStr(sEl, "ownerAgent"),
                    Reason = ReadStr(sEl, "reason")
                };
                if (!string.IsNullOrWhiteSpace(sk.LabelText))
                    result.SkippedConflictLabels.Add(sk);
            }
        }

        result.ReocrWarnings = ReadStrArray(root, "reocrWarnings");

        return result;
    }

    private static string ReadStr(JsonElement el, string prop, string fallback = "") =>
        el.ValueKind == JsonValueKind.Object && el.TryGetProperty(prop, out var v) && v.ValueKind != JsonValueKind.Null
            ? (v.ValueKind == JsonValueKind.String ? v.GetString() ?? fallback : v.ToString()).Trim()
            : fallback;

    private static bool ReadBool(JsonElement el, string prop) =>
        el.ValueKind == JsonValueKind.Object && el.TryGetProperty(prop, out var v) && v.ValueKind == JsonValueKind.True;

    private static double ReadDouble(JsonElement el, string prop) =>
        el.ValueKind == JsonValueKind.Object && el.TryGetProperty(prop, out var v) && v.TryGetDouble(out var d) ? d : 0.0;

    private static decimal ReadDec(JsonElement el, string prop)
    {
        if (el.ValueKind != JsonValueKind.Object || !el.TryGetProperty(prop, out var v)) return 0m;
        if (v.ValueKind == JsonValueKind.Number && v.TryGetDecimal(out var dec)) return dec;
        if (v.ValueKind == JsonValueKind.String && decimal.TryParse(v.GetString(), NumberStyles.Any, CultureInfo.InvariantCulture, out dec)) return dec;
        return 0m;
    }

    private static List<string> ReadStrArray(JsonElement el, string prop)
    {
        var list = new List<string>();
        if (el.ValueKind != JsonValueKind.Object || !el.TryGetProperty(prop, out var arr) || arr.ValueKind != JsonValueKind.Array)
            return list;
        foreach (var item in arr.EnumerateArray())
        {
            var s = item.GetString();
            if (!string.IsNullOrWhiteSpace(s)) list.Add(s);
        }
        return list;
    }

    public static async Task<InvoiceAnalysisResult> AnalyzeAsync(
        InvoiceAnalysisRequest request,
        OcrRuntimePaths? runtimeOverride = null,
        CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(request);
        var runtime = runtimeOverride ?? OcrRuntimeLocator.Locate();
        if (!runtime.HasPython || !File.Exists(runtime.AnalystScript))
            throw new InvalidOperationException("InvoiceVision analyst runtime (Python / ai_analyst.py) is missing.");

        var workDir = Path.Combine(
            string.IsNullOrWhiteSpace(request.OutputPath) ? Path.GetTempPath() : Path.GetDirectoryName(Path.GetFullPath(request.OutputPath))!,
            "analyze_" + request.RequestId);
        Directory.CreateDirectory(workDir);
        var reqJsonPath = Path.Combine(workDir, "analysis_request.json");
        var outJsonPath = string.IsNullOrWhiteSpace(request.OutputPath)
            ? Path.Combine(workDir, "analysis_result.json")
            : Path.GetFullPath(request.OutputPath);
        if (File.Exists(outJsonPath)) File.Delete(outJsonPath);
        WriteJsonAtomically(reqJsonPath, request);

        var psi = new ProcessStartInfo(runtime.PythonExe)
        {
            WorkingDirectory = Path.GetDirectoryName(runtime.AnalystScript)!,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        psi.ArgumentList.Add("-u");
        psi.ArgumentList.Add(runtime.AnalystScript);
        psi.ArgumentList.Add("--input");
        psi.ArgumentList.Add(reqJsonPath);
        psi.ArgumentList.Add("--output");
        psi.ArgumentList.Add(outJsonPath);
        if (!string.IsNullOrWhiteSpace(request.MemoryDbPath))
        {
            psi.ArgumentList.Add("--memory-db");
            psi.ArgumentList.Add(Path.GetFullPath(request.MemoryDbPath));
        }
        if (runtime.HasLlamaServer)
        {
            psi.ArgumentList.Add("--llama-server");
            psi.ArgumentList.Add(runtime.LlamaServerExe);
        }
        if (File.Exists(runtime.QwenModel))
        {
            psi.ArgumentList.Add("--qwen-model");
            psi.ArgumentList.Add(runtime.QwenModel);
        }
        if (!request.UseLlm)
            psi.ArgumentList.Add("--no-llm");

        using var proc = new Process { StartInfo = psi };
        if (!proc.Start())
            throw new IOException("Failed to start offline AI analyst process.");

        using var timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeoutCts.CancelAfter(TimeSpan.FromSeconds(120));

        var outTask = proc.StandardOutput.ReadToEndAsync(timeoutCts.Token);
        var errTask = proc.StandardError.ReadToEndAsync(timeoutCts.Token);
        try
        {
            await Task.WhenAll(outTask, errTask, proc.WaitForExitAsync(timeoutCts.Token)).ConfigureAwait(false);
        }
        catch (OperationCanceledException)
        {
            try { if (!proc.HasExited) proc.Kill(entireProcessTree: true); } catch { }
            if (cancellationToken.IsCancellationRequested) throw;
            throw new TimeoutException("Offline AI analyst timed out after 120 seconds.");
        }

        var stderr = await errTask.ConfigureAwait(false);
        if (proc.ExitCode != 0 || !File.Exists(outJsonPath))
            throw new InvalidOperationException($"Offline AI analyst failed (exit {proc.ExitCode}): {stderr}");

        var json = await File.ReadAllTextAsync(outJsonPath, cancellationToken).ConfigureAwait(false);
        return JsonSerializer.Deserialize<InvoiceAnalysisResult>(json, JsonOptions)
            ?? throw new InvalidDataException("Empty or invalid analysis output JSON.");
    }

    public static async Task<InvoiceExtractionResult> ReocrRegionsAsync(
        InvoiceExtractionResult current,
        IReadOnlyList<AgentRegionReocrItem> regions,
        InvoiceExtractionRequest baseRequest,
        OcrRuntimePaths? runtimeOverride = null,
        Action<int, string>? onProgress = null,
        CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(current);
        ArgumentNullException.ThrowIfNull(baseRequest);
        if (regions is null || regions.Count == 0)
            throw new ArgumentException("At least one region is required for targeted re-OCR.", nameof(regions));

        var runtime = runtimeOverride ?? OcrRuntimeLocator.Locate();
        if (!runtime.HasPython || !File.Exists(runtime.WorkerScript))
            throw new InvalidOperationException("InvoiceVision OCR worker runtime is missing.");

        // v2.10.38: Always isolate reocr_* work directories inside InvoiceVisionChild's own Cache\ReocrWork
        // (NEVER inside AAH's mutable Queue\SCAN-...\ChildHandoff folder) AND snapshot page images locally so
        // rejecting/confirming/moving a scan in AAH while Region Re-OCR runs can NEVER cause FileNotFoundError!
        var reocrRoot = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "InvoiceVisionChild",
            "Cache",
            "ReocrWork");
        Directory.CreateDirectory(reocrRoot);
        try
        {
            var cutoffUtc = DateTime.UtcNow.AddHours(-24);
            foreach (var oldDir in Directory.EnumerateDirectories(reocrRoot, "reocr_*"))
            {
                try
                {
                    if (Directory.GetLastWriteTimeUtc(oldDir) < cutoffUtc)
                        Directory.Delete(oldDir, recursive: true);
                }
                catch { }
            }
        }
        catch { }

        var workDir = Path.Combine(reocrRoot, "reocr_" + Guid.NewGuid().ToString("N")[..8]);
        Directory.CreateDirectory(workDir);

        var imgPaths = current.PreprocessedPageImages.Where(File.Exists).ToList();
        if (imgPaths.Count == 0)
            imgPaths = current.RenderedPageImages.Where(File.Exists).ToList();
        if (imgPaths.Count == 0)
            imgPaths = current.SourceFiles.Select(s => s.Path).Where(File.Exists).ToList();
        if (imgPaths.Count == 0)
            throw new InvalidOperationException("No page images are available to crop for region re-OCR (the scan may have been removed in AAH).");

        // Snapshot page images into isolated workDir\pages so concurrent AAH queue moves cannot break cropping
        var snapPagesDir = Path.Combine(workDir, "pages");
        Directory.CreateDirectory(snapPagesDir);
        var snappedImgPaths = new List<string>(imgPaths.Count);
        var snappedMap = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        for (var pi = 0; pi < imgPaths.Count; pi++)
        {
            var srcImg = imgPaths[pi];
            var ext = Path.GetExtension(srcImg);
            if (string.IsNullOrWhiteSpace(ext)) ext = ".png";
            var dstImg = Path.Combine(snapPagesDir, $"page_{pi + 1:D3}{ext}");
            try
            {
                File.Copy(srcImg, dstImg, overwrite: true);
                snappedImgPaths.Add(dstImg);
                snappedMap[srcImg] = dstImg;
            }
            catch
            {
                snappedImgPaths.Add(srcImg);
            }
        }
        imgPaths = snappedImgPaths;
        var snappedRegions = regions.Select(r =>
        {
            if (string.IsNullOrWhiteSpace(r.ImagePath)) return r;
            if (snappedMap.TryGetValue(r.ImagePath, out var mappedPath))
            {
                return new AgentRegionReocrItem
                {
                    RegionId = r.RegionId,
                    AgentName = r.AgentName,
                    PageIndex = r.PageIndex,
                    X1 = r.X1,
                    Y1 = r.Y1,
                    X2 = r.X2,
                    Y2 = r.Y2,
                    UserHint = r.UserHint,
                    EngineHint = r.EngineHint,
                    DiscountMode = r.DiscountMode,
                    ImagePath = mappedPath,
                    DetectedOrientationDeg = r.DetectedOrientationDeg,
                    PreprocessOrientationDeg = r.PreprocessOrientationDeg
                };
            }
            if (File.Exists(r.ImagePath))
            {
                try
                {
                    var ext = Path.GetExtension(r.ImagePath);
                    if (string.IsNullOrWhiteSpace(ext)) ext = ".png";
                    var extraDst = Path.Combine(snapPagesDir, $"reg_{Guid.NewGuid().ToString("N")[..6]}{ext}");
                    File.Copy(r.ImagePath, extraDst, overwrite: true);
                    snappedMap[r.ImagePath] = extraDst;
                    return new AgentRegionReocrItem
                    {
                        RegionId = r.RegionId,
                        AgentName = r.AgentName,
                        PageIndex = r.PageIndex,
                        X1 = r.X1,
                        Y1 = r.Y1,
                        X2 = r.X2,
                        Y2 = r.Y2,
                        UserHint = r.UserHint,
                        EngineHint = r.EngineHint,
                        DiscountMode = r.DiscountMode,
                        ImagePath = extraDst,
                        DetectedOrientationDeg = r.DetectedOrientationDeg,
                        PreprocessOrientationDeg = r.PreprocessOrientationDeg
                    };
                }
                catch { }
            }
            return r;
        }).ToList();

        var reqPath = Path.Combine(workDir, "reocr_request.json");
        var outJsonPath = Path.Combine(workDir, "reocr_worker_output.json");

        var canonMap = BuildReocrCanonicalMap(current);

        var qrInfoMap = new Dictionary<string, object?>();
        if (current.QrEvidence is { Detected: true } curQr)
        {
            if (string.Equals(curQr.DocType, "UPI-GST-QR", StringComparison.OrdinalIgnoreCase))
            {
                qrInfoMap["upi_meta"] = new Dictionary<string, object?>
                {
                    ["sellerGstin"] = curQr.SellerGstin,
                    ["invoiceNo"] = curQr.DocNo,
                    ["invoiceDate"] = curQr.DocDate,
                    ["amount"] = curQr.TotalValue
                };
            }
            else
            {
                qrInfoMap["einvoice_found"] = true;
                qrInfoMap["einvoice"] = new Dictionary<string, object?>
                {
                    ["SellerGstin"] = curQr.SellerGstin,
                    ["BuyerGstin"] = curQr.BuyerGstin,
                    ["DocNo"] = curQr.DocNo,
                    ["DocDt"] = curQr.DocDate,
                    ["TotInvVal"] = curQr.TotalValue,
                    ["ItemCnt"] = curQr.ItemCount,
                    ["Irn"] = curQr.Irn
                };
            }
        }

        var reocrReq = new AgentRegionReocrRequest
        {
            SourceFiles = current.SourceFiles.Select(s => s.Path).ToList(),
            PreprocessedImages = imgPaths,
            ImagePaths = imgPaths,
            OutputPath = outJsonPath,
            WorkDir = workDir,
            MemoryDbPath = baseRequest.MemoryDbPath ?? string.Empty,
            ClientGstin = baseRequest.ClientGstin ?? string.Empty,
            Direction = baseRequest.DirectionHint ?? "Auto",
            Canonical = canonMap,
            QrInfo = qrInfoMap,
            EngineUsed = current.EngineUsed ?? string.Empty,
            RawOcrText = current.RawOcrText ?? string.Empty,
            Regions = snappedRegions,
            ExistingRegions = current.AgentRegions.ToList()
        };
        WriteJsonAtomically(reqPath, reocrReq);

        var psi = new ProcessStartInfo(runtime.PythonExe)
        {
            WorkingDirectory = Path.GetDirectoryName(runtime.WorkerScript)!,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        psi.Environment["PYTHONDONTWRITEBYTECODE"] = "1";
        psi.ArgumentList.Add("-B");
        psi.ArgumentList.Add("-u");
        psi.ArgumentList.Add(runtime.WorkerScript);
        psi.ArgumentList.Add("--reocr-region");
        psi.ArgumentList.Add(reqPath);
        psi.ArgumentList.Add("--output");
        psi.ArgumentList.Add(outJsonPath);
        psi.ArgumentList.Add("--work-dir");
        psi.ArgumentList.Add(workDir);
        var sharedCacheDir = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "InvoiceVisionChild",
            "Cache");
        Directory.CreateDirectory(sharedCacheDir);
        psi.ArgumentList.Add("--cache-dir");
        psi.ArgumentList.Add(sharedCacheDir);
        psi.ArgumentList.Add("--llama-server");
        psi.ArgumentList.Add(runtime.LlamaServerExe);
        if (File.Exists(runtime.QwenModel))
        {
            psi.ArgumentList.Add("--qwen-model");
            psi.ArgumentList.Add(runtime.QwenModel);
        }
        if (File.Exists(runtime.QwenMmproj))
        {
            psi.ArgumentList.Add("--qwen-mmproj");
            psi.ArgumentList.Add(runtime.QwenMmproj);
        }
        if (!string.IsNullOrWhiteSpace(baseRequest.ClientGstin))
        {
            psi.ArgumentList.Add("--client-gstin");
            psi.ArgumentList.Add(baseRequest.ClientGstin);
        }
        if (!string.IsNullOrWhiteSpace(baseRequest.DirectionHint))
        {
            psi.ArgumentList.Add("--direction");
            psi.ArgumentList.Add(baseRequest.DirectionHint);
        }
        if (!string.IsNullOrWhiteSpace(baseRequest.MemoryDbPath))
        {
            psi.ArgumentList.Add("--memory-db");
            psi.ArgumentList.Add(Path.GetFullPath(baseRequest.MemoryDbPath));
        }
        psi.ArgumentList.Add("--progress");

        onProgress?.Invoke(10, $"Re-OCR'ing {regions.Count} selected region(s)...");
        using var proc = new Process { StartInfo = psi };
        if (!proc.Start())
            throw new IOException("Failed to start InvoiceVision Python worker for region re-OCR.");

        using var cts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        cts.CancelAfter(TimeSpan.FromMinutes(4));
        var stderrTask = proc.StandardError.ReadToEndAsync(cts.Token);
        var stdoutTask = Task.Run(async () =>
        {
            string? line;
            while ((line = await proc.StandardOutput.ReadLineAsync(cts.Token).ConfigureAwait(false)) is not null)
            {
                if (line.StartsWith("PROGRESS|", StringComparison.Ordinal))
                {
                    var parts = line.Split('|', 3);
                    if (parts.Length == 3 && int.TryParse(parts[1], NumberStyles.Integer, CultureInfo.InvariantCulture, out var pct))
                        onProgress?.Invoke(pct, parts[2]);
                }
            }
        }, cts.Token);

        try
        {
            await Task.WhenAll(stdoutTask, stderrTask, proc.WaitForExitAsync(cts.Token)).ConfigureAwait(false);
        }
        catch (OperationCanceledException)
        {
            try { if (!proc.HasExited) proc.Kill(entireProcessTree: true); } catch { }
            throw;
        }

        var stderr = await stderrTask.ConfigureAwait(false);
        if (proc.ExitCode != 0 || !File.Exists(outJsonPath))
        {
            var detail = stderr.Trim();
            if (detail.Length > 800) detail = detail[^800..];
            throw new InvalidOperationException($"Region Re-OCR worker failed (exit {proc.ExitCode}): {detail}");
        }

        var workerJson = await File.ReadAllTextAsync(outJsonPath, cancellationToken).ConfigureAwait(false);
        var updated = ConvertWorkerPayloadToResult(workerJson, baseRequest, current.SourceFiles);
        if (updated.PreprocessedPageImages.Count == 0)
            updated.PreprocessedPageImages = current.PreprocessedPageImages.ToList();
        if (updated.PagePreprocessOrientations.Count == 0)
            updated.PagePreprocessOrientations = current.PagePreprocessOrientations.ToList();
        if (updated.RenderedPageImages.Count == 0)
            updated.RenderedPageImages = current.RenderedPageImages.ToList();
        if (updated.QrEvidence is null && current.QrEvidence is not null)
            updated.QrEvidence = current.QrEvidence;
        if (string.IsNullOrWhiteSpace(updated.Irn) && !string.IsNullOrWhiteSpace(current.Irn))
            updated.Irn = current.Irn;
        if (string.IsNullOrWhiteSpace(updated.AckNo) && !string.IsNullOrWhiteSpace(current.AckNo))
            updated.AckNo = current.AckNo;
        if (string.IsNullOrWhiteSpace(updated.AckDate) && !string.IsNullOrWhiteSpace(current.AckDate))
            updated.AckDate = current.AckDate;

        // Preserve any modified coordinates/hints on regions that were NOT part of this re-OCR call (matching RegionId first for multi-box)
        static string CanonAg(string s) => (s ?? string.Empty).Trim().ToLowerInvariant() switch
        {
            "buyer_identity" => "buyer_direction",
            "item_table" => "line_items",
            "discount_roundoff" => "discount_charges",
            "roundoff" or "rounding" => "round_off",
            "footer_grand_total" => "totals_words",
            "qr_cross_check" or "einvoice_irn" or "einvoice_details" or "einvoice" => "qr_authority",
            var other => other
        };
        var updatedRegionIds = regions
            .Select(r => r.RegionId?.Trim() ?? string.Empty)
            .Where(s => !string.IsNullOrEmpty(s))
            .ToHashSet(StringComparer.OrdinalIgnoreCase);
        var updatedCanonSet = regions.Select(r => CanonAg(r.AgentName)).ToHashSet(StringComparer.OrdinalIgnoreCase);
        foreach (var prevBox in current.AgentRegions.Where(b => b.IsModified))
        {
            var prevRid = prevBox.RegionId?.Trim() ?? string.Empty;
            var prevCanon = CanonAg(prevBox.AgentName);
            var wasUpdated = (!string.IsNullOrEmpty(prevRid) && updatedRegionIds.Contains(prevRid))
                || (string.IsNullOrEmpty(prevRid) && updatedCanonSet.Contains(prevCanon));
            if (wasUpdated) continue;

            AgentRegionBox? targetBox = !string.IsNullOrEmpty(prevRid)
                ? updated.AgentRegions.FirstOrDefault(b => b.RegionId.Equals(prevRid, StringComparison.OrdinalIgnoreCase))
                : updated.AgentRegions.FirstOrDefault(b => CanonAg(b.AgentName).Equals(prevCanon, StringComparison.OrdinalIgnoreCase));
            if (targetBox is not null)
            {
                targetBox.RegionId = prevRid;
                targetBox.PageIndex = prevBox.PageIndex;
                targetBox.X1 = prevBox.X1;
                targetBox.Y1 = prevBox.Y1;
                targetBox.X2 = prevBox.X2;
                targetBox.Y2 = prevBox.Y2;
                targetBox.HasRegion = prevBox.HasRegion;
                targetBox.IsUserDrawn = prevBox.IsUserDrawn;
                if (targetBox.DetectedOrientationDeg == 0 && prevBox.DetectedOrientationDeg != 0)
                    targetBox.DetectedOrientationDeg = prevBox.DetectedOrientationDeg;
                if (!string.IsNullOrWhiteSpace(prevBox.ExtractedBy))
                    targetBox.ExtractedBy = prevBox.ExtractedBy;
                if (!string.IsNullOrWhiteSpace(prevBox.SubAgent))
                    targetBox.SubAgent = prevBox.SubAgent;
                if (!string.IsNullOrWhiteSpace(prevBox.ChildAgent))
                    targetBox.ChildAgent = prevBox.ChildAgent;
                if (!string.IsNullOrWhiteSpace(prevBox.ProvenanceChain))
                    targetBox.ProvenanceChain = prevBox.ProvenanceChain;
                targetBox.UserHint = prevBox.UserHint;
                targetBox.IsModified = true;
                if (prevBox.Properties is not null)
                {
                    targetBox.Properties ??= new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
                    foreach (var pk in new[] { "boxDiscountAmount", "boxDiscountMode", "boxDiscountModeUserSet", "boxCreditNoteAmount", "boxAlreadyNetted", "boxLabels" })
                    {
                        if (!targetBox.Properties.ContainsKey(pk) && prevBox.Properties.TryGetValue(pk, out var pv))
                            targetBox.Properties[pk] = pv;
                    }
                }
            }
            else if (prevBox.HasRegion)
            {
                updated.AgentRegions.Add(prevBox);
            }
        }

        // Accumulate pending learned labels across multi-box and sequential agent Re-OCR runs
        var mergedPending = updated.PendingLearnedLabels.ToList();
        var seenPending = mergedPending
            .Select(p => $"{CanonAg(p.AgentName)}|{p.FieldRole}|{p.LabelNorm}")
            .ToHashSet(StringComparer.OrdinalIgnoreCase);
        foreach (var prevPend in current.PendingLearnedLabels)
        {
            var keyP = $"{CanonAg(prevPend.AgentName)}|{prevPend.FieldRole}|{prevPend.LabelNorm}";
            if (seenPending.Add(keyP))
                mergedPending.Add(prevPend);
        }
        updated.PendingLearnedLabels = mergedPending;

        InvoiceMathVerifier.Verify(updated, baseRequest.ClientGstin, baseRequest.DirectionHint, baseRequest.ClientAdditionalGstins);
        AgentCalculationEngine.BuildOrRefreshAgentViews(updated);

        // Never overwrite AAH's handoff file (baseRequest.OutputPath) automatically after Region Re-OCR;
        // persist to AAH ONLY when the user explicitly clicks Save & Pass to AAH.
        onProgress?.Invoke(100, $"Updated {regions.Count} region(s) via {updated.EngineUsed}");
        return updated;
    }

    public static Dictionary<string, object?> BuildReocrCanonicalMap(InvoiceExtractionResult current)
    {
        ArgumentNullException.ThrowIfNull(current);
        return new Dictionary<string, object?>
        {
            ["documentType"] = current.DocumentType,
            ["invoiceNumber"] = current.InvoiceNumber,
            ["invoiceDate"] = current.InvoiceDate,
            ["placeOfSupply"] = current.PlaceOfSupply,
            ["irn"] = current.Irn,
            ["ackNo"] = current.AckNo,
            ["ackDate"] = current.AckDate,
            ["reverseCharge"] = current.ReverseCharge,
            ["taxBasis"] = current.TaxBasis,
            ["seller"] = new Dictionary<string, object?>
            {
                ["name"] = current.Seller.Name,
                ["gstin"] = current.Seller.Gstin,
                ["address"] = current.Seller.Address,
                ["pan"] = current.Seller.Pan,
                ["pincode"] = current.Seller.Pincode
            },
            ["buyer"] = new Dictionary<string, object?>
            {
                ["name"] = current.Buyer.Name,
                ["gstin"] = current.Buyer.Gstin,
                ["address"] = current.Buyer.Address,
                ["pan"] = current.Buyer.Pan,
                ["pincode"] = current.Buyer.Pincode
            },
            ["rows"] = current.Rows.Select(r => new Dictionary<string, object?>
            {
                ["description"] = r.Description,
                ["hsnSac"] = r.HsnSac,
                ["quantity"] = r.Quantity,
                ["unit"] = r.Unit,
                ["rate"] = r.Rate,
                ["discount"] = r.Discount,
                ["taxable"] = r.Taxable,
                ["gstRate"] = r.GstRate,
                ["cgst"] = r.Cgst,
                ["sgst"] = r.Sgst,
                ["igst"] = r.Igst,
                ["cess"] = r.Cess,
                ["lineTotal"] = r.LineTotal,
                ["ocrBaseAmount"] = r.OcrBaseAmount,
                ["ocrRawGstRate"] = r.OcrRawGstRate,
                ["gstRateSource"] = r.GstRateSource,
                ["rowKind"] = r.RowKind,
                ["lockGstRate"] = r.LockGstRate
            }).ToList(),
            ["gstSlabs"] = current.GstSlabs.Select(s => new Dictionary<string, object?>
            {
                ["gstRate"] = s.GstRate,
                ["taxable"] = s.Taxable,
                ["cgst"] = s.Cgst,
                ["sgst"] = s.Sgst,
                ["igst"] = s.Igst,
                ["cess"] = s.Cess
            }).ToList(),
            ["taxableTotal"] = current.TaxableTotal,
            ["discountTotal"] = current.DiscountTotal,
            ["invoiceDiscount"] = current.InvoiceDiscount,
            ["postTaxDiscountTotal"] = current.PostTaxDiscountTotal,
            ["discountMode"] = current.DiscountMode,
            ["cgstTotal"] = current.CgstTotal,
            ["sgstTotal"] = current.SgstTotal,
            ["igstTotal"] = current.IgstTotal,
            ["cessTotal"] = current.CessTotal,
            ["otherCharges"] = current.OtherCharges,
            ["creditNoteTotal"] = current.CreditNoteTotal,
            ["roundOff"] = current.RoundOff,
            ["invoiceTotal"] = current.InvoiceTotal
        };
    }

    public static async Task<int> CommitLearnedLabelsAsync(
        string memoryDbPath,
        string supplierGstin,
        string clientGstin,
        IReadOnlyList<PendingLearnedLabel> labels,
        OcrRuntimePaths? runtimeOverride = null,
        CancellationToken cancellationToken = default)
    {
        if (string.IsNullOrWhiteSpace(memoryDbPath) || labels is null || labels.Count == 0)
            return 0;

        var runtime = runtimeOverride ?? OcrRuntimeLocator.Locate();
        if (!runtime.HasPython || !File.Exists(runtime.WorkerScript))
            return 0;

        var workDir = Path.Combine(Path.GetTempPath(), "ivc_commit_" + Guid.NewGuid().ToString("N")[..8]);
        Directory.CreateDirectory(workDir);
        var reqPath = Path.Combine(workDir, "commit_labels.json");
        var outPath = Path.Combine(workDir, "commit_result.json");
        WriteJsonAtomically(reqPath, new
        {
            memoryDbPath = Path.GetFullPath(memoryDbPath),
            supplierGstin = supplierGstin ?? string.Empty,
            clientGstin = clientGstin ?? string.Empty,
            labels
        });

        var psi = new ProcessStartInfo(runtime.PythonExe)
        {
            WorkingDirectory = Path.GetDirectoryName(runtime.WorkerScript)!,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        psi.Environment["PYTHONDONTWRITEBYTECODE"] = "1";
        psi.ArgumentList.Add("-B");
        psi.ArgumentList.Add("-u");
        psi.ArgumentList.Add(runtime.WorkerScript);
        psi.ArgumentList.Add("--commit-learned-labels");
        psi.ArgumentList.Add(reqPath);
        psi.ArgumentList.Add("--output");
        psi.ArgumentList.Add(outPath);

        using var proc = new Process { StartInfo = psi };
        if (!proc.Start()) return 0;
        await proc.WaitForExitAsync(cancellationToken).ConfigureAwait(false);
        if (proc.ExitCode != 0 || !File.Exists(outPath)) return 0;
        using var doc = JsonDocument.Parse(await File.ReadAllTextAsync(outPath, cancellationToken).ConfigureAwait(false));
        return doc.RootElement.TryGetProperty("committedCount", out var cc) && cc.TryGetInt32(out var n) ? n : 0;
    }
}
