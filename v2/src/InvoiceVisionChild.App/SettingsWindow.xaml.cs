using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using InvoiceVisionChild.Core;
using MediaColor = System.Windows.Media.Color;

namespace InvoiceVisionChild.App;

public partial class SettingsWindow : Window
{
    private readonly OcrRuntimePaths _runtime;
    private readonly string _installedVersion;
    private RemoteGpuHealthInfo? _lastHealth;
    private InvoiceVisionUpdateCheckResult? _lastUpdateCheck;

    public bool SettingsSaved { get; private set; }

    public SettingsWindow(OcrRuntimePaths runtime, bool openOnUpdatesTab = false, InvoiceVisionUpdateCheckResult? preloadedCheck = null)
    {
        InitializeComponent();
        _runtime = runtime;
        var v = Assembly.GetExecutingAssembly().GetName().Version;
        _installedVersion = v is not null ? $"{v.Major}.{v.Minor}.{v.Build}" : "2.10.57";

        LoadIntoUi();
        if (openOnUpdatesTab)
            SettingsTabs.SelectedItem = UpdatesTab;
        if (preloadedCheck is not null)
            ApplyUpdateCheckToUi(preloadedCheck);
    }

    private void LoadIntoUi()
    {
        var gpu = InvoiceVisionSettingsStore.LoadRemoteGpuConfig();
        RemoteGpuEnabledCheck.IsChecked = gpu.Enabled;
        RemoteGpuUrlBox.Text = gpu.Url;
        RemoteGpuHostBox.Text = gpu.HostName;
        RemoteGpuApiKeyBox.Text = gpu.ApiKey;
        HealthTimeoutBox.Text = gpu.HealthTimeoutSec.ToString("0.0", CultureInfo.InvariantCulture);
        AutoDetectLocalGpuCheck.IsChecked = gpu.AutoDetectLocalGpu;
        FallbackCpuCheck.IsChecked = gpu.FallbackToLocalCpu;
        RefreshGpuPoolNodesSummary();

        var appCfg = InvoiceVisionSettingsStore.LoadAppSettings();
        DefaultModeCombo.SelectedIndex = string.Equals(appCfg.DefaultMode, "fast", StringComparison.OrdinalIgnoreCase) ? 1 : 0;
        BypassCacheCheck.IsChecked = appCfg.AlwaysBypassOcrCache;
        AutoCheckUpdatesCheck.IsChecked = appCfg.AutoCheckUpdatesOnStartup;

        RuntimeSummaryText.Text = _runtime.Summary;
        RuntimeSummaryText.Foreground = _runtime.IsReady
            ? new SolidColorBrush(MediaColor.FromRgb(21, 128, 61))
            : new SolidColorBrush(MediaColor.FromRgb(185, 28, 28));
        RuntimePathsBox.Text =
            $"App Root      : {_runtime.AppRoot}\n" +
            $"Python        : {_runtime.PythonExe}\n" +
            $"llama-server  : {_runtime.LlamaServerExe}\n" +
            $"LightOnOCR    : {_runtime.LightOnModel}\n" +
            $"Qwen3-VL-4B   : {_runtime.QwenModel}\n" +
            $"PaddleX       : {_runtime.PaddleXCacheDir}\n" +
            $"OCR Cache     : {InvoiceVisionSettingsStore.DefaultOcrCacheDir}\n" +
            $"Region Boxes  : {InvoiceVisionSettingsStore.DefaultRegionBoxesCacheDir}";

        InstalledVersionText.Text = $"v{_installedVersion}";
    }

    private void RefreshGpuPoolNodesSummary()
    {
        var nodes = InvoiceVisionSettingsStore.LoadRemoteGpuNodes();
        if (nodes.Count == 0)
        {
            GpuPoolNodesPanel.Visibility = Visibility.Collapsed;
            GpuPoolNodesText.Text = string.Empty;
            return;
        }
        var lines = nodes.Select((n, idx) =>
        {
            var hostTag = string.IsNullOrWhiteSpace(n.HostName) ? "(unnamed)" : n.HostName;
            var specTag = n.VramGb > 0
                ? $" · {n.VramGb:0.0} GB VRAM · {Math.Max(1, n.OcrParallelSlots)} slot(s)"
                : string.Empty;
            var stateTag = n.Enabled ? "ON" : "OFF";
            return $"#{idx + 1} [{stateTag}] {hostTag} -> {n.Url}{specTag}";
        });
        GpuPoolNodesText.Text = string.Join("\n", lines);
        GpuPoolNodesPanel.Visibility = Visibility.Visible;
    }

    private async void TestGpu_Click(object sender, RoutedEventArgs e)
    {
        TestGpuBtn.IsEnabled = false;
        GpuProbeStatusText.Text = "Probing Remote GPU Worker (/health)...";
        GpuProbeStatusText.Foreground = new SolidColorBrush(MediaColor.FromRgb(71, 85, 105));
        try
        {
            var timeout = double.TryParse(HealthTimeoutBox.Text, NumberStyles.Float, CultureInfo.InvariantCulture, out var t) ? t : 4.5;
            var health = await InvoiceVisionSettingsStore.ProbeRemoteGpuAsync(RemoteGpuUrlBox.Text, RemoteGpuApiKeyBox.Text, timeout);
            _lastHealth = health;
            GpuProbeStatusText.Text = health.SummaryText;
            GpuProbeStatusText.Foreground = health.IsOnline
                ? new SolidColorBrush(MediaColor.FromRgb(21, 128, 61))
                : new SolidColorBrush(MediaColor.FromRgb(185, 28, 28));
            if (health.IsOnline)
            {
                if (string.IsNullOrWhiteSpace(RemoteGpuHostBox.Text) && !string.IsNullOrWhiteSpace(health.HostName))
                    RemoteGpuHostBox.Text = health.HostName;
                RemoteWorkerVersionText.Text = $"v{health.WorkerVersion} ({health.HostName} · {health.GpuName})";
            }
        }
        finally
        {
            TestGpuBtn.IsEnabled = true;
        }
    }

    private void ClearCache_Click(object sender, RoutedEventArgs e)
    {
        var count = InvoiceVisionSettingsStore.ClearOcrCache();
        DialogStatusText.Text = count > 0
            ? $"Cleared {count} cached OCR & region box file(s)."
            : "OCR & region box caches are already empty.";
    }

    private static void OpenFolder(string path)
    {
        try
        {
            Directory.CreateDirectory(path);
            Process.Start(new ProcessStartInfo("explorer.exe", $"\"{path}\"") { UseShellExecute = true });
        }
        catch { }
    }

    private void OpenConfigFolder_Click(object sender, RoutedEventArgs e) => OpenFolder(InvoiceVisionSettingsStore.LocalDataRoot);
    private void OpenCacheFolder_Click(object sender, RoutedEventArgs e) => OpenFolder(InvoiceVisionSettingsStore.DefaultCacheDir);
    private void OpenLogsFolder_Click(object sender, RoutedEventArgs e) => OpenFolder(InvoiceVisionSettingsStore.DefaultLogsDir);

    private async void CheckUpdates_Click(object sender, RoutedEventArgs e)
    {
        CheckUpdatesBtn.IsEnabled = false;
        InstallUpdateBtn.IsEnabled = false;
        UpdateStatusText.Text = "Checking GitHub releases and probing GPU worker...";
        try
        {
            var checkTask = InvoiceVisionUpdateService.CheckForUpdatesAsync(_installedVersion);
            var url = RemoteGpuUrlBox.Text.Trim();
            Task<RemoteGpuHealthInfo?> gpuTask = !string.IsNullOrWhiteSpace(url)
                ? InvoiceVisionSettingsStore.ProbeRemoteGpuAsync(url, RemoteGpuApiKeyBox.Text, 3.0)
                    .ContinueWith<RemoteGpuHealthInfo?>(t => t.Result)
                : Task.FromResult<RemoteGpuHealthInfo?>(null);

            await Task.WhenAll(checkTask, gpuTask);
            var res = checkTask.Result;
            var gpu = gpuTask.Result;
            if (gpu is { IsOnline: true })
            {
                RemoteWorkerVersionText.Text = $"v{gpu.WorkerVersion} ({gpu.HostName} · {gpu.VramFreeMb}/{gpu.VramTotalMb} MB free)";
            }
            else if (!string.IsNullOrWhiteSpace(url))
            {
                RemoteWorkerVersionText.Text = $"Offline ({url})";
            }
            ApplyUpdateCheckToUi(res);
        }
        finally
        {
            CheckUpdatesBtn.IsEnabled = true;
        }
    }

    private void ApplyUpdateCheckToUi(InvoiceVisionUpdateCheckResult res)
    {
        _lastUpdateCheck = res;
        if (!res.Success)
        {
            UpdateStatusText.Text = "Update check failed: " + res.Error;
            UpdateStatusText.Foreground = new SolidColorBrush(MediaColor.FromRgb(185, 28, 28));
            InstallUpdateBtn.IsEnabled = false;
            return;
        }

        UpdateStatusText.Text = res.Summary;
        UpdateStatusText.Foreground = res.IsUpdateAvailable
            ? new SolidColorBrush(MediaColor.FromRgb(180, 83, 9))
            : new SolidColorBrush(MediaColor.FromRgb(21, 128, 61));
        InstallUpdateBtn.IsEnabled = res.IsUpdateAvailable;
        ReleaseNotesBox.Text = string.IsNullOrWhiteSpace(res.ReleaseNotes)
            ? "(No release notes provided.)"
            : res.ReleaseNotes;
    }

    private async void InstallUpdate_Click(object sender, RoutedEventArgs e)
    {
        if (_lastUpdateCheck is null || !_lastUpdateCheck.IsUpdateAvailable) return;
        InstallUpdateBtn.IsEnabled = false;
        CheckUpdatesBtn.IsEnabled = false;
        try
        {
            var installRoot = Directory.Exists(OcrRuntimeLocator.DefaultInstallDir)
                ? OcrRuntimeLocator.DefaultInstallDir
                : _runtime.AppRoot;
            await InvoiceVisionUpdateService.DownloadVerifyAndStageInstallAsync(
                _lastUpdateCheck,
                installRoot,
                msg => Dispatcher.BeginInvoke(() => UpdateStatusText.Text = msg));

            System.Windows.MessageBox.Show(
                this,
                $"InvoiceVision Child {_lastUpdateCheck.LatestTag} has been verified (SHA-256) and staged.\n\n" +
                "The application will now close briefly, apply the update (preserving all AI models), and relaunch automatically.",
                "Installing Verified Update",
                MessageBoxButton.OK,
                MessageBoxImage.Information);
            System.Windows.Application.Current?.Shutdown();
        }
        catch (Exception ex)
        {
            UpdateStatusText.Text = "Update install failed: " + ex.Message;
            UpdateStatusText.Foreground = new SolidColorBrush(MediaColor.FromRgb(185, 28, 28));
            InstallUpdateBtn.IsEnabled = true;
            CheckUpdatesBtn.IsEnabled = true;
        }
    }

    private void Save_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            var timeout = double.TryParse(HealthTimeoutBox.Text, NumberStyles.Float, CultureInfo.InvariantCulture, out var t) ? t : 4.5;
            var gpu = new RemoteGpuConfig
            {
                Enabled = RemoteGpuEnabledCheck.IsChecked == true,
                Url = RemoteGpuUrlBox.Text.Trim(),
                HostName = RemoteGpuHostBox.Text.Trim(),
                ApiKey = RemoteGpuApiKeyBox.Text.Trim(),
                HealthTimeoutSec = Math.Clamp(timeout, 0.5, 30.0),
                AutoDetectLocalGpu = AutoDetectLocalGpuCheck.IsChecked == true,
                FallbackToLocalCpu = FallbackCpuCheck.IsChecked == true
            };
            InvoiceVisionSettingsStore.SaveRemoteGpuConfig(gpu, health: _lastHealth);

            var modeTag = (DefaultModeCombo.SelectedItem as ComboBoxItem)?.Tag?.ToString() ?? "hybrid";
            var appCfg = new InvoiceVisionAppSettings
            {
                DefaultMode = modeTag,
                AlwaysBypassOcrCache = BypassCacheCheck.IsChecked == true,
                AutoCheckUpdatesOnStartup = AutoCheckUpdatesCheck.IsChecked == true
            };
            InvoiceVisionSettingsStore.SaveAppSettings(appCfg);

            SettingsSaved = true;
            DialogResult = true;
            Close();
        }
        catch (Exception ex)
        {
            System.Windows.MessageBox.Show(this, "Could not save settings: " + ex.Message, "Settings Error", MessageBoxButton.OK, MessageBoxImage.Error);
        }
    }

    private void Cancel_Click(object sender, RoutedEventArgs e)
    {
        DialogResult = false;
        Close();
    }
}
