using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace InvoiceVisionChild.Core;

public sealed class RemoteGpuConfig
{
    public bool Enabled { get; set; } = true;
    public string Url { get; set; } = string.Empty;
    public string HostName { get; set; } = string.Empty;
    public string ApiKey { get; set; } = string.Empty;
    public double HealthTimeoutSec { get; set; } = 4.5;
    public bool FallbackToLocalCpu { get; set; } = true;
    public bool AutoDetectLocalGpu { get; set; } = true;
}

public sealed class RemoteGpuNodeSummary
{
    public bool Enabled { get; init; } = true;
    public string Url { get; init; } = string.Empty;
    public string HostName { get; init; } = string.Empty;
    public double VramGb { get; init; }
    public int OcrParallelSlots { get; init; }
    public bool CoResidencyEnabled { get; init; }
}

public sealed class InvoiceVisionAppSettings
{
    public string DefaultMode { get; set; } = "hybrid";
    public bool AlwaysBypassOcrCache { get; set; }
    public bool AutoCheckUpdatesOnStartup { get; set; } = true;
}

public sealed class RemoteGpuHealthInfo
{
    public bool IsOnline { get; init; }
    public string Url { get; init; } = string.Empty;
    public string WorkerVersion { get; init; } = string.Empty;
    public string HostName { get; init; } = string.Empty;
    public string GpuName { get; init; } = string.Empty;
    public double VramGb { get; init; }
    public int VramUsedMb { get; init; }
    public int VramFreeMb { get; init; }
    public int VramTotalMb { get; init; }
    public int OcrParallelSlots { get; init; }
    public bool CoResidencyEnabled { get; init; }
    public string ActiveRole { get; init; } = string.Empty;
    public int BusyRequests { get; init; }
    public bool OcrReady { get; init; }
    public bool GlmReady { get; init; }
    public bool QwenReady { get; init; }
    public bool BankOcrReady { get; init; }
    public string Error { get; init; } = string.Empty;

    public string SummaryText => IsOnline
        ? $"ONLINE · v{WorkerVersion} · {(string.IsNullOrWhiteSpace(HostName) ? Url : HostName)} · {GpuName} " +
          $"({VramFreeMb}/{VramTotalMb} MB VRAM free, {OcrParallelSlots} OCR slot(s))" +
          $" · Models: {(OcrReady ? "LightOn" : "-")}/{(GlmReady ? "GLM" : "-")}/{(QwenReady ? "Qwen4B" : "-")}/{(BankOcrReady ? "PaddleVL" : "-")}" +
          (string.IsNullOrWhiteSpace(ActiveRole) ? " · Idle" : $" · Active: {ActiveRole} ({BusyRequests} busy)")
        : $"OFFLINE ({Url}): {Error}";
}

public static class InvoiceVisionSettingsStore
{
    private static readonly UTF8Encoding Utf8NoBom = new(false);
    private static readonly JsonSerializerOptions WriteOpts = new() { WriteIndented = true };

    public static string LocalDataRoot => Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
        "InvoiceVisionChild");

    public static string DefaultRemoteGpuPath => Path.Combine(LocalDataRoot, "remote_gpu.json");
    public static string DefaultAppSettingsPath => Path.Combine(LocalDataRoot, "app_settings.json");
    public static string DefaultCacheDir => Path.Combine(LocalDataRoot, "Cache");
    public static string DefaultOcrCacheDir => Path.Combine(DefaultCacheDir, "ocr_cache");
    public static string DefaultRegionBoxesCacheDir => Path.Combine(DefaultCacheDir, "region_boxes");
    public static string DefaultLogsDir => Path.Combine(LocalDataRoot, "GpuWorkerLogs");
    public static string DefaultAutoUpdateLogDir => Path.Combine(LocalDataRoot, "AutoUpdate");

    public static string NormalizeBaseUrl(string? raw)
    {
        var s = (raw ?? string.Empty).Trim().TrimEnd('/');
        if (string.IsNullOrWhiteSpace(s)) return string.Empty;
        if (!s.StartsWith("http://", StringComparison.OrdinalIgnoreCase) &&
            !s.StartsWith("https://", StringComparison.OrdinalIgnoreCase))
        {
            s = "http://" + s;
        }
        if (s.EndsWith("/v1", StringComparison.OrdinalIgnoreCase))
            s = s[..^3].TrimEnd('/');
        return s;
    }

    public static RemoteGpuConfig LoadRemoteGpuConfig(string? path = null)
    {
        var cfg = new RemoteGpuConfig();
        var file = string.IsNullOrWhiteSpace(path) ? DefaultRemoteGpuPath : path;
        if (!File.Exists(file)) return cfg;
        try
        {
            var raw = File.ReadAllText(file, Encoding.UTF8);
            using var doc = JsonDocument.Parse(raw);
            var root = doc.RootElement;
            if (root.ValueKind != JsonValueKind.Object) return cfg;

            if (root.TryGetProperty("enabled", out var en) && (en.ValueKind == JsonValueKind.True || en.ValueKind == JsonValueKind.False))
                cfg.Enabled = en.GetBoolean();
            if (root.TryGetProperty("url", out var u) && u.ValueKind == JsonValueKind.String)
                cfg.Url = (u.GetString() ?? string.Empty).Trim();
            if (root.TryGetProperty("hostName", out var hn) && hn.ValueKind == JsonValueKind.String)
                cfg.HostName = (hn.GetString() ?? string.Empty).Trim();
            if (root.TryGetProperty("apiKey", out var ak) && ak.ValueKind == JsonValueKind.String)
                cfg.ApiKey = (ak.GetString() ?? string.Empty).Trim();
            if (root.TryGetProperty("healthTimeoutSec", out var ht) && ht.TryGetDouble(out var htVal) && htVal > 0.2)
                cfg.HealthTimeoutSec = Math.Clamp(htVal, 0.5, 30.0);
            if (root.TryGetProperty("fallbackToLocalCpu", out var fb) && (fb.ValueKind == JsonValueKind.True || fb.ValueKind == JsonValueKind.False))
                cfg.FallbackToLocalCpu = fb.GetBoolean();
            if (root.TryGetProperty("autoDetectLocalGpu", out var ad) && (ad.ValueKind == JsonValueKind.True || ad.ValueKind == JsonValueKind.False))
                cfg.AutoDetectLocalGpu = ad.GetBoolean();

            if (string.IsNullOrWhiteSpace(cfg.ApiKey) &&
                root.TryGetProperty("nodes", out var nodes) &&
                nodes.ValueKind == JsonValueKind.Array)
            {
                foreach (var n in nodes.EnumerateArray())
                {
                    if (n.ValueKind != JsonValueKind.Object) continue;
                    var nUrl = n.TryGetProperty("url", out var nu) && nu.ValueKind == JsonValueKind.String ? (nu.GetString() ?? "").Trim() : "";
                    if (string.Equals(NormalizeBaseUrl(nUrl), NormalizeBaseUrl(cfg.Url), StringComparison.OrdinalIgnoreCase) &&
                        n.TryGetProperty("apiKey", out var nak) && nak.ValueKind == JsonValueKind.String)
                    {
                        cfg.ApiKey = (nak.GetString() ?? string.Empty).Trim();
                        break;
                    }
                }
            }
        }
        catch { }
        return cfg;
    }

    public static void SaveRemoteGpuConfig(RemoteGpuConfig cfg, string? path = null, RemoteGpuHealthInfo? health = null)
    {
        var file = string.IsNullOrWhiteSpace(path) ? DefaultRemoteGpuPath : path;
        Directory.CreateDirectory(Path.GetDirectoryName(file)!);

        JsonObject rootObj;
        if (File.Exists(file))
        {
            try
            {
                rootObj = JsonNode.Parse(File.ReadAllText(file, Encoding.UTF8)) as JsonObject ?? new JsonObject();
            }
            catch
            {
                rootObj = new JsonObject();
            }
        }
        else
        {
            rootObj = new JsonObject();
        }

        var normUrl = NormalizeBaseUrl(cfg.Url);
        var host = (cfg.HostName ?? string.Empty).Trim();
        if (string.IsNullOrWhiteSpace(host) && health is { IsOnline: true } && !string.IsNullOrWhiteSpace(health.HostName))
            host = health.HostName;

        rootObj["enabled"] = cfg.Enabled;
        rootObj["url"] = normUrl;
        rootObj["hostName"] = host;
        if (!string.IsNullOrWhiteSpace(cfg.ApiKey))
            rootObj["apiKey"] = cfg.ApiKey.Trim();
        else
            rootObj.Remove("apiKey");
        rootObj["healthTimeoutSec"] = Math.Clamp(cfg.HealthTimeoutSec <= 0 ? 4.5 : cfg.HealthTimeoutSec, 0.5, 30.0);
        rootObj["fallbackToLocalCpu"] = cfg.FallbackToLocalCpu;
        rootObj["autoDetectLocalGpu"] = cfg.AutoDetectLocalGpu;

        // Keep nodes[] synchronized without erasing extra secondary GPU workers when a URL is configured;
        // when the user explicitly clears the Remote GPU URL, clear stale nodes[] as well.
        var nodesArr = rootObj["nodes"] as JsonArray ?? new JsonArray();
        if (string.IsNullOrWhiteSpace(normUrl))
        {
            nodesArr.Clear();
            rootObj["hostName"] = string.Empty;
        }
        else
        {
            JsonObject? matchNode = null;
            foreach (var item in nodesArr)
            {
                if (item is not JsonObject obj) continue;
                var existingUrl = NormalizeBaseUrl(obj["url"]?.GetValue<string>());
                var existingHost = (obj["hostName"]?.GetValue<string>() ?? string.Empty).Trim();
                if (string.Equals(existingUrl, normUrl, StringComparison.OrdinalIgnoreCase) ||
                    (!string.IsNullOrWhiteSpace(host) && string.Equals(existingHost, host, StringComparison.OrdinalIgnoreCase)))
                {
                    matchNode = obj;
                    break;
                }
            }
            if (matchNode is null)
            {
                matchNode = new JsonObject();
                nodesArr.Insert(0, matchNode);
            }
            matchNode["enabled"] = cfg.Enabled;
            matchNode["url"] = normUrl;
            matchNode["hostName"] = host;
            matchNode["apiKey"] = (cfg.ApiKey ?? string.Empty).Trim();
            if (health is { IsOnline: true })
            {
                matchNode["vramGb"] = health.VramGb;
                matchNode["ocrParallelSlots"] = health.OcrParallelSlots;
                matchNode["coResidencyEnabled"] = health.CoResidencyEnabled;
            }
        }
        rootObj["nodes"] = nodesArr;

        var json = rootObj.ToJsonString(WriteOpts);
        var tmp = file + ".tmp";
        File.WriteAllText(tmp, json, Utf8NoBom);
        File.Move(tmp, file, overwrite: true);
    }

    public static List<RemoteGpuNodeSummary> LoadRemoteGpuNodes(string? path = null)
    {
        var list = new List<RemoteGpuNodeSummary>();
        var file = string.IsNullOrWhiteSpace(path) ? DefaultRemoteGpuPath : path;
        if (!File.Exists(file)) return list;
        try
        {
            var raw = File.ReadAllText(file, Encoding.UTF8);
            using var doc = JsonDocument.Parse(raw);
            if (doc.RootElement.ValueKind != JsonValueKind.Object ||
                !doc.RootElement.TryGetProperty("nodes", out var nodesEl) ||
                nodesEl.ValueKind != JsonValueKind.Array)
                return list;

            foreach (var n in nodesEl.EnumerateArray())
            {
                if (n.ValueKind != JsonValueKind.Object) continue;
                var url = n.TryGetProperty("url", out var u) && u.ValueKind == JsonValueKind.String ? (u.GetString() ?? "").Trim() : "";
                if (string.IsNullOrWhiteSpace(url)) continue;
                list.Add(new RemoteGpuNodeSummary
                {
                    Enabled = !n.TryGetProperty("enabled", out var en) || en.ValueKind != JsonValueKind.False,
                    Url = url,
                    HostName = n.TryGetProperty("hostName", out var hn) && hn.ValueKind == JsonValueKind.String ? (hn.GetString() ?? "").Trim() : "",
                    VramGb = n.TryGetProperty("vramGb", out var vr) && vr.TryGetDouble(out var vVal) ? vVal : 0.0,
                    OcrParallelSlots = n.TryGetProperty("ocrParallelSlots", out var sl) && sl.TryGetInt32(out var sVal) ? sVal : 0,
                    CoResidencyEnabled = n.TryGetProperty("coResidencyEnabled", out var cr) && cr.ValueKind == JsonValueKind.True
                });
            }
        }
        catch { }
        return list;
    }

    public static InvoiceVisionAppSettings LoadAppSettings(string? path = null)
    {
        var file = string.IsNullOrWhiteSpace(path) ? DefaultAppSettingsPath : path;
        if (!File.Exists(file)) return new InvoiceVisionAppSettings();
        try
        {
            var raw = File.ReadAllText(file, Encoding.UTF8);
            var parsed = JsonSerializer.Deserialize<InvoiceVisionAppSettings>(raw, new JsonSerializerOptions { PropertyNameCaseInsensitive = true });
            return parsed ?? new InvoiceVisionAppSettings();
        }
        catch
        {
            return new InvoiceVisionAppSettings();
        }
    }

    public static void SaveAppSettings(InvoiceVisionAppSettings settings, string? path = null)
    {
        var file = string.IsNullOrWhiteSpace(path) ? DefaultAppSettingsPath : path;
        Directory.CreateDirectory(Path.GetDirectoryName(file)!);
        var json = JsonSerializer.Serialize(settings, WriteOpts);
        var tmp = file + ".tmp";
        File.WriteAllText(tmp, json, Utf8NoBom);
        File.Move(tmp, file, overwrite: true);
    }

    public static async Task<RemoteGpuHealthInfo> ProbeRemoteGpuAsync(
        string? rawUrl,
        string? apiKey = null,
        double timeoutSec = 4.0,
        CancellationToken ct = default)
    {
        var norm = NormalizeBaseUrl(rawUrl);
        if (string.IsNullOrWhiteSpace(norm))
            return new RemoteGpuHealthInfo { IsOnline = false, Url = "(empty)", Error = "No GPU worker URL configured." };

        try
        {
            using var http = new HttpClient { Timeout = TimeSpan.FromSeconds(Math.Clamp(timeoutSec, 1.0, 15.0)) };
            using var req = new HttpRequestMessage(HttpMethod.Get, norm + "/health");
            if (!string.IsNullOrWhiteSpace(apiKey))
                req.Headers.TryAddWithoutValidation("X-API-Key", apiKey.Trim());

            using var resp = await http.SendAsync(req, ct).ConfigureAwait(false);
            if (!resp.IsSuccessStatusCode)
            {
                return new RemoteGpuHealthInfo
                {
                    IsOnline = false,
                    Url = norm,
                    Error = $"HTTP {(int)resp.StatusCode} {resp.ReasonPhrase}"
                };
            }

            var body = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
            using var doc = JsonDocument.Parse(body);
            var r = doc.RootElement;
            string GetStr(string prop) => r.TryGetProperty(prop, out var el) && el.ValueKind == JsonValueKind.String ? (el.GetString() ?? "").Trim() : "";
            int GetInt(string prop) => r.TryGetProperty(prop, out var el) && el.TryGetInt32(out var v) ? v : 0;
            double GetDbl(string prop) => r.TryGetProperty(prop, out var el) && el.TryGetDouble(out var v) ? v : 0.0;
            bool GetBool(string prop) => r.TryGetProperty(prop, out var el) && el.ValueKind == JsonValueKind.True;

            return new RemoteGpuHealthInfo
            {
                IsOnline = true,
                Url = norm,
                WorkerVersion = GetStr("workerVersion"),
                HostName = GetStr("hostName"),
                GpuName = GetStr("gpuName"),
                VramGb = GetDbl("vramGb"),
                VramUsedMb = GetInt("vramUsedMb"),
                VramFreeMb = GetInt("vramFreeMb"),
                VramTotalMb = GetInt("vramTotalMb"),
                OcrParallelSlots = GetInt("ocrParallelSlots"),
                CoResidencyEnabled = GetBool("coResidencyEnabled"),
                ActiveRole = GetStr("activeRole"),
                BusyRequests = GetInt("busyRequests"),
                OcrReady = GetBool("ocrModelReady"),
                GlmReady = GetBool("tableHelperReady"),
                QwenReady = GetBool("qwenModelReady"),
                BankOcrReady = GetBool("bankOcrModelReady")
            };
        }
        catch (Exception ex)
        {
            return new RemoteGpuHealthInfo
            {
                IsOnline = false,
                Url = norm,
                Error = ex.Message
            };
        }
    }

    public static int ClearOcrCache(string? ocrCacheDir = null, string? regionBoxesDir = null)
    {
        var dirs = new List<string>();
        if (string.IsNullOrWhiteSpace(ocrCacheDir))
        {
            dirs.Add(DefaultOcrCacheDir);
            dirs.Add(string.IsNullOrWhiteSpace(regionBoxesDir) ? DefaultRegionBoxesCacheDir : regionBoxesDir);
        }
        else
        {
            dirs.Add(ocrCacheDir);
            if (!string.IsNullOrWhiteSpace(regionBoxesDir))
            {
                dirs.Add(regionBoxesDir);
            }
            else
            {
                var parent = Path.GetDirectoryName(Path.GetFullPath(ocrCacheDir));
                if (!string.IsNullOrWhiteSpace(parent))
                {
                    var siblingRegions = Path.Combine(parent, "region_boxes");
                    if (!string.Equals(Path.GetFullPath(siblingRegions), Path.GetFullPath(ocrCacheDir), StringComparison.OrdinalIgnoreCase))
                        dirs.Add(siblingRegions);
                }
            }
        }

        var removed = 0;
        foreach (var dir in dirs.Distinct(StringComparer.OrdinalIgnoreCase))
        {
            if (!Directory.Exists(dir)) continue;
            foreach (var f in Directory.EnumerateFiles(dir, "*", SearchOption.AllDirectories))
            {
                try
                {
                    File.Delete(f);
                    removed++;
                }
                catch { }
            }
        }
        return removed;
    }
}
