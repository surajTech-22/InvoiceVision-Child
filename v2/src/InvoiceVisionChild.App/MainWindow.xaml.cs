using System.Collections.ObjectModel;
using System.Globalization;
using System.IO;
using System.Text;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using InvoiceVisionChild.Contracts;
using InvoiceVisionChild.Core;
using Microsoft.Win32;
using MediaColor = System.Windows.Media.Color;

namespace InvoiceVisionChild.App;

public partial class MainWindow : Window
{
    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        PropertyNameCaseInsensitive = true,
        WriteIndented = true
    };

    private static readonly HashSet<string> SupportedExts = new(StringComparer.OrdinalIgnoreCase)
    {
        ".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp", ".pdf"
    };

    private readonly LaunchOptions _launch;
    private readonly OcrRuntimePaths _runtime;
    private readonly List<string> _sourceFiles = [];
    private readonly ObservableCollection<InvoiceLineItem> _rows = [];
    private readonly ObservableCollection<InvoiceGstSlab> _slabs = [];
    private readonly ObservableCollection<AgentListItemVm> _agentItems = [];
    private readonly ObservableCollection<AgentListItemVm> _drawTargetItems = [];
    private readonly DispatcherTimer _headerSyncDebounceTimer;

    private InvoiceExtractionResult _currentResult = new();
    private InvoiceVisionUpdateCheckResult? _startupUpdateCheck;
    private string _defaultExtractMode = "hybrid";
    private double _zoomScale = 1.0;
    private bool _isCustomZoom;
    private CancellationTokenSource? _runCts;
    private bool _suppressFieldEvents;
    private bool _suppressAgentEvents;
    private string? _lastSavedResultPath;
    private string? _activeDisplayedImagePath;
    private bool _userManualRotation;
    private bool _isWindowFullScreen;
    private bool _isPhotoFullScreen;
    private WindowState _savedWindowState = WindowState.Normal;
    private WindowStyle _savedWindowStyle = WindowStyle.SingleBorderWindow;
    private ResizeMode _savedResizeMode = ResizeMode.CanResize;
    private GridLength _savedLeftColWidth = new(43, GridUnitType.Star);
    private GridLength _savedRightColWidth = new(57, GridUnitType.Star);

    public MainWindow(LaunchOptions launch, OcrRuntimePaths runtime)
    {
        InitializeComponent();
        _launch = launch;
        _runtime = runtime;
        _lastSavedResultPath = launch.ResultPath;
        _headerSyncDebounceTimer = new DispatcherTimer
        {
            Interval = TimeSpan.FromMilliseconds(250)
        };
        _headerSyncDebounceTimer.Tick += (_, _) =>
        {
            _headerSyncDebounceTimer.Stop();
            SyncControlsToResultAndReverify();
        };

        var asmVer = System.Reflection.Assembly.GetExecutingAssembly().GetName().Version;
        var verTag = asmVer is not null ? $"v{asmVer.Major}.{asmVer.Minor}.{asmVer.Build}" : "v2.10.13";
        VersionBadgeText.Text = $"{verTag} · LightOn 1B + GLM + Qwen3-VL-4B";

        RowsGrid.ItemsSource = _rows;
        SlabsGrid.ItemsSource = _slabs;
        AgentListBox.ItemsSource = _agentItems;
        DrawTargetAgentCombo.ItemsSource = _drawTargetItems;
        AgentRowsGrid.ItemsSource = _rows;
        AgentHsnGrid.ItemsSource = _rows;
        AgentCalculationEngine.BuildOrRefreshAgentViews(_currentResult);
        RefreshAgentListAndSelection();

        RuntimeBadgeText.Text = _runtime.Summary;
        RuntimeBadgeText.Foreground = _runtime.IsReady
            ? new SolidColorBrush(MediaColor.FromRgb(21, 128, 61))
            : new SolidColorBrush(MediaColor.FromRgb(185, 28, 28));

        if (_launch.ClientId > 0 || !string.IsNullOrWhiteSpace(_launch.FinancialYear))
        {
            ClientContextBadge.Text = $"AAH Client #{_launch.ClientId} · {_launch.FinancialYear}" +
                (string.IsNullOrWhiteSpace(_launch.ScanId) ? "" : $" · Scan {_launch.ScanId}");
        }

        foreach (var src in _launch.SourceFiles)
        {
            if (Directory.Exists(src)) AddDirectoryFiles(src);
            else if (File.Exists(src) && SupportedExts.Contains(Path.GetExtension(src))) _sourceFiles.Add(src);
        }
        RefreshInputSelector();

        if (!string.IsNullOrWhiteSpace(_launch.ResultPath) && File.Exists(_launch.ResultPath))
        {
            TryLoadExistingResult(_launch.ResultPath);
        }
        else if (!string.IsNullOrWhiteSpace(_launch.ScanId))
        {
            StatusFooterText.Text = "No extraction result / agent boxes yet for this scan — click Extract (Hybrid Auto) or Draw Box on the photo.";
        }

        Loaded += MainWindow_Loaded;
        Closing += (_, _) =>
        {
            _headerSyncDebounceTimer.Stop();
            _runCts?.Cancel();
        };
    }

    private void MainWindow_Loaded(object sender, RoutedEventArgs e)
    {
        ApplyAppPreferencesUi();
        UpdateAgentBoxToolbarVisibility();
        AutoSelectMatchingPageView();
        ApplyAutoRotationForCurrentPage();
        ShowSelectedPreview();
        ApplyZoomMode();
        Dispatcher.BeginInvoke(new Action(RenderAgentOverlays), DispatcherPriority.Loaded);

        if (!_launch.SelfTest)
        {
            var prefs = InvoiceVisionSettingsStore.LoadAppSettings();
            if (prefs.AutoCheckUpdatesOnStartup)
            {
                _ = CheckUpdatesOnStartupBackgroundAsync();
            }
        }
    }

    private void ApplyAppPreferencesUi()
    {
        var prefs = InvoiceVisionSettingsStore.LoadAppSettings();
        _defaultExtractMode = string.Equals(prefs.DefaultMode, "fast", StringComparison.OrdinalIgnoreCase)
            ? "fast"
            : "hybrid";

        var primaryStyle = TryFindResource("PrimaryButtonStyle") as Style;
        if (_defaultExtractMode == "fast")
        {
            RunFastBtn.Style = primaryStyle;
            RunFastBtn.ToolTip = "Default extraction mode (F5) · Fast LightOn 1B";
            RunHybridBtn.ClearValue(StyleProperty);
            RunHybridBtn.ToolTip = "Run Hybrid Auto extraction (LightOn + GLM + Qwen3-VL-4B)";
        }
        else
        {
            RunHybridBtn.Style = primaryStyle;
            RunHybridBtn.ToolTip = "Default extraction mode (F5) · Hybrid Auto";
            RunFastBtn.ClearValue(StyleProperty);
            RunFastBtn.ToolTip = "Run Fast LightOn 1B extraction";
        }
    }

    private async Task CheckUpdatesOnStartupBackgroundAsync()
    {
        try
        {
            await Task.Delay(1200).ConfigureAwait(false);
            var asmVer = System.Reflection.Assembly.GetExecutingAssembly().GetName().Version;
            var curVer = asmVer is not null ? $"{asmVer.Major}.{asmVer.Minor}.{asmVer.Build}" : "2.10.57";
            var res = await InvoiceVisionUpdateService.CheckForUpdatesAsync(curVer).ConfigureAwait(false);
            if (!res.Success || !res.IsUpdateAvailable) return;
            await Dispatcher.InvokeAsync(() =>
            {
                _startupUpdateCheck = res;
                CheckUpdatesToolbarBtn.Content = $"⬆ Update {res.LatestTag}";
                CheckUpdatesToolbarBtn.Background = new SolidColorBrush(MediaColor.FromRgb(217, 119, 6));
                CheckUpdatesToolbarBtn.Foreground = Brushes.White;
                CheckUpdatesToolbarBtn.ToolTip = res.Summary;
                if (string.IsNullOrWhiteSpace(StatusFooterText.Text) || StatusFooterText.Text == "Ready.")
                    StatusFooterText.Text = $"Update available: {res.LatestTag} — click 'Update {res.LatestTag}' in the toolbar to install.";
            });
        }
        catch { }
    }

    private void TryLoadExistingResult(string path)
    {
        try
        {
            var raw = File.ReadAllText(path);
            var parsed = JsonSerializer.Deserialize<InvoiceExtractionResult>(raw, JsonOptions);
            if (parsed is not null)
            {
                InvoiceMathVerifier.Verify(parsed);
                BindResult(parsed);
                StatusFooterText.Text = "Loaded existing AAH extraction result for review.";
            }
        }
        catch (Exception ex)
        {
            StatusFooterText.Text = "Could not load existing result: " + ex.Message;
        }
    }

    private int GetTotalPageCount() =>
        Math.Max(_sourceFiles.Count, Math.Max(_currentResult.RenderedPageImages.Count, _currentResult.PreprocessedPageImages.Count));

    private void RefreshInputSelector()
    {
        var previous = InputSelector.SelectedIndex;
        InputSelector.Items.Clear();

        var renderedCount = _currentResult.RenderedPageImages.Count;
        var prepCount = _currentResult.PreprocessedPageImages.Count;
        var totalPages = GetTotalPageCount();

        if (renderedCount > _sourceFiles.Count || prepCount > _sourceFiles.Count)
        {
            var singleSourceName = _sourceFiles.Count == 1 ? Path.GetFileName(_sourceFiles[0]) : string.Empty;
            for (var p = 0; p < totalPages; p++)
            {
                var label = !string.IsNullOrWhiteSpace(singleSourceName)
                    ? $"Page {p + 1}/{totalPages} · {singleSourceName}"
                    : $"Page {p + 1}/{totalPages}";
                InputSelector.Items.Add(label);
            }
        }
        else
        {
            foreach (var f in _sourceFiles)
                InputSelector.Items.Add(Path.GetFileName(f));
        }

        if (InputSelector.Items.Count > 0)
            InputSelector.SelectedIndex = previous >= 0 && previous < InputSelector.Items.Count ? previous : 0;
        else
            ClearImagePreview();
    }

    private void AddFiles_Click(object sender, RoutedEventArgs e)
    {
        var dlg = new OpenFileDialog
        {
            Title = "Select invoice photos or PDFs",
            Multiselect = true,
            Filter = "Invoices (*.jpg;*.jpeg;*.png;*.pdf;*.bmp;*.tif;*.tiff;*.webp)|*.jpg;*.jpeg;*.png;*.pdf;*.bmp;*.tif;*.tiff;*.webp|All files (*.*)|*.*"
        };
        if (dlg.ShowDialog(this) != true) return;
        foreach (var f in dlg.FileNames)
            if (!_sourceFiles.Contains(f, StringComparer.OrdinalIgnoreCase)) _sourceFiles.Add(f);
        RefreshInputSelector();
    }

    private void AddFolder_Click(object sender, RoutedEventArgs e)
    {
        var dlg = new OpenFolderDialog
        {
            Title = "Select folder containing invoice images/PDFs",
            Multiselect = false
        };
        if (dlg.ShowDialog(this) != true || string.IsNullOrWhiteSpace(dlg.FolderName)) return;
        AddDirectoryFiles(dlg.FolderName);
        RefreshInputSelector();
    }

    private void AddDirectoryFiles(string dir)
    {
        foreach (var f in Directory.EnumerateFiles(dir, "*.*", SearchOption.TopDirectoryOnly).OrderBy(x => x))
            if (SupportedExts.Contains(Path.GetExtension(f)) && !_sourceFiles.Contains(f, StringComparer.OrdinalIgnoreCase))
                _sourceFiles.Add(f);
    }

    private async void RunHybrid_Click(object sender, RoutedEventArgs e) => await RunExtractionAsync("hybrid");
    private async void RunFast_Click(object sender, RoutedEventArgs e) => await RunExtractionAsync("fast");

    private void OpenSettings_Click(object sender, RoutedEventArgs e)
    {
        var dlg = new SettingsWindow(_runtime) { Owner = this };
        if (dlg.ShowDialog() == true && dlg.SettingsSaved)
        {
            ApplyAppPreferencesUi();
            StatusFooterText.Text = $"Settings saved (default mode: {_defaultExtractMode}).";
        }
    }

    private async void CheckUpdatesToolbar_Click(object sender, RoutedEventArgs e)
    {
        if (_startupUpdateCheck is { Success: true, IsUpdateAvailable: true } cached)
        {
            var dlgCached = new SettingsWindow(_runtime, openOnUpdatesTab: true, preloadedCheck: cached) { Owner = this };
            dlgCached.ShowDialog();
            return;
        }
        CheckUpdatesToolbarBtn.IsEnabled = false;
        StatusFooterText.Text = "Checking GitHub for verified InvoiceVision Child updates...";
        try
        {
            var asmVer = System.Reflection.Assembly.GetExecutingAssembly().GetName().Version;
            var curVer = asmVer is not null ? $"{asmVer.Major}.{asmVer.Minor}.{asmVer.Build}" : "2.10.57";
            var res = await InvoiceVisionUpdateService.CheckForUpdatesAsync(curVer);
            StatusFooterText.Text = res.Success ? res.Summary : ("Update check failed: " + res.Error);
            if (res.Success && res.IsUpdateAvailable)
            {
                _startupUpdateCheck = res;
                var dlg = new SettingsWindow(_runtime, openOnUpdatesTab: true, preloadedCheck: res) { Owner = this };
                dlg.ShowDialog();
            }
            else
            {
                System.Windows.MessageBox.Show(
                    this,
                    res.Success ? res.Summary : ("Could not check for updates:\n" + res.Error),
                    "InvoiceVision Child Updates",
                    MessageBoxButton.OK,
                    res.Success ? MessageBoxImage.Information : MessageBoxImage.Warning);
            }
        }
        finally
        {
            CheckUpdatesToolbarBtn.IsEnabled = true;
        }
    }

    private void CancelRun_Click(object sender, RoutedEventArgs e)
    {
        _runCts?.Cancel();
        StatusFooterText.Text = "Cancelling OCR worker...";
    }

    private async Task RunExtractionAsync(string mode)
    {
        if (_sourceFiles.Count == 0)
        {
            System.Windows.MessageBox.Show(this, "Add an invoice image or PDF first.", "InvoiceVision Child v2", MessageBoxButton.OK, MessageBoxImage.Information);
            return;
        }
        if (!_runtime.IsReady)
        {
            System.Windows.MessageBox.Show(this, _runtime.Summary, "Runtime Missing", MessageBoxButton.OK, MessageBoxImage.Error);
            return;
        }

        _runCts?.Cancel();
        _runCts = new CancellationTokenSource();
        SetBusy(true);
        try
        {
            var appPrefs = InvoiceVisionSettingsStore.LoadAppSettings();
            var isManualRerun = _currentResult is not null &&
                                (_currentResult.Rows.Count > 0 ||
                                 _currentResult.InvoiceTotal > 0m ||
                                 !string.IsNullOrWhiteSpace(_lastSavedResultPath));
            var manualWorkRoot = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "InvoiceVisionChild",
                "Cache",
                "ManualExtractWork");
            Directory.CreateDirectory(manualWorkRoot);
            var reqId = Guid.NewGuid().ToString("N");
            var req = new InvoiceExtractionRequest
            {
                RequestId = reqId,
                ClientId = _launch.ClientId,
                ClientName = _launch.ClientName,
                ClientGstin = _launch.ClientGstin,
                FinancialYear = _launch.FinancialYear,
                ScanId = _launch.ScanId,
                Mode = mode,
                ForceFreshOcr = isManualRerun || appPrefs.AlwaysBypassOcrCache,
                ForceDeepRerun = isManualRerun,
                MemoryDbPath = ResolveDefaultMemoryDbPath(),
                SourceFiles = _sourceFiles.ToList(),
                WorkDirectory = Path.Combine(manualWorkRoot, "work_" + reqId[..8]),
                // Never overwrite AAH's handoff file until user clicks Save & Pass to AAH
                OutputPath = string.Empty
            };

            var result = await InvoiceExtractionOrchestrator.ExtractAsync(
                req,
                _runtime,
                (pct, msg) => Dispatcher.BeginInvoke(() =>
                {
                    WorkProgressBar.Value = Math.Clamp(pct, 0, 100);
                    StatusFooterText.Text = msg;
                }),
                _runCts.Token);

            BindResult(result);
            ShowSelectedPreview();
            StatusFooterText.Text = $"Extracted {result.Rows.Count} item(s) in {result.ElapsedSeconds:0.0}s ({result.EngineUsed}).";
        }
        catch (OperationCanceledException)
        {
            StatusFooterText.Text = "Extraction cancelled.";
        }
        catch (Exception ex)
        {
            StatusFooterText.Text = "Extraction failed: " + ex.Message;
            System.Windows.MessageBox.Show(this, ex.Message, "Extraction Error", MessageBoxButton.OK, MessageBoxImage.Error);
        }
        finally
        {
            SetBusy(false);
        }
    }

    private bool _isBusy;

    private void SetBusy(bool busy)
    {
        _isBusy = busy;
        RunHybridBtn.IsEnabled = !busy;
        RunFastBtn.IsEnabled = !busy;
        SaveResultBtn.IsEnabled = !busy;
        ReocrRegionBtn.IsEnabled = !busy;
        ReocrAllChangedBtn.IsEnabled = !busy;
        CancelRunBtn.IsEnabled = busy;
        UpdatePassToAahGate();
        if (!busy) WorkProgressBar.Value = 0;
    }

    private void UpdatePassToAahGate()
    {
        var errs = _currentResult?.Verification?.Errors;
        var hasErrors = (errs is not null && errs.Count > 0) ||
                        string.Equals(_currentResult?.Status, "Failed", StringComparison.OrdinalIgnoreCase);
        var canPass = !_isBusy && !hasErrors && (_currentResult?.InvoiceTotal ?? 0m) > 0m;
        SavePassAahBtn.IsEnabled = canPass;
        AgentSavePassBtn.IsEnabled = canPass;
        var tip = canPass
            ? "Save verified invoice edits and pass directly to AAH."
            : hasErrors
                ? "Blocked until verification error(s) are fixed: " + string.Join("; ", (errs ?? []).Take(2))
                : "Extract or enter valid invoice totals before passing to AAH.";
        SavePassAahBtn.ToolTip = tip;
        AgentSavePassBtn.ToolTip = tip;
    }

    private void BindResult(InvoiceExtractionResult result) => PopulateUiFromResult(result);

    private void PopulateUiFromResult(InvoiceExtractionResult result)
    {
        _headerSyncDebounceTimer.Stop();
        _currentResult = result;
        AgentCalculationEngine.BuildOrRefreshAgentViews(_currentResult);
        _suppressFieldEvents = true;
        try
        {
            SellerNameBox.Text = result.Seller.Name;
            SellerGstinBox.Text = result.Seller.Gstin;
            SellerPanBox.Text = result.Seller.Pan;
            SellerPincodeBox.Text = result.Seller.Pincode;
            SellerAddressBox.Text = result.Seller.Address;
            BuyerNameBox.Text = result.Buyer.Name;
            BuyerGstinBox.Text = result.Buyer.Gstin;
            InvoiceNoBox.Text = result.InvoiceNumber;
            InvoiceDateBox.Text = FormatIndianDisplayDate(result.InvoiceDate);
            DocTypeBox.Text = result.DocumentType;
            PosBox.Text = result.PlaceOfSupply;
            TaxableTotalBox.Text = result.TaxableTotal.ToString("0.00", CultureInfo.InvariantCulture);
            CgstTotalBox.Text = result.CgstTotal.ToString("0.00", CultureInfo.InvariantCulture);
            SgstTotalBox.Text = result.SgstTotal.ToString("0.00", CultureInfo.InvariantCulture);
            IgstTotalBox.Text = result.IgstTotal.ToString("0.00", CultureInfo.InvariantCulture);
            CessTotalBox.Text = result.CessTotal.ToString("0.00", CultureInfo.InvariantCulture);
            OtherChargesBox.Text = result.OtherCharges.ToString("0.00", CultureInfo.InvariantCulture);
            var combinedPostTaxDed = result.CreditNoteTotal > 0m && result.PostTaxDiscountTotal > 0m &&
                Math.Abs(result.CreditNoteTotal - result.PostTaxDiscountTotal) > 0.01m
                ? result.CreditNoteTotal + result.PostTaxDiscountTotal
                : Math.Max(result.CreditNoteTotal, result.PostTaxDiscountTotal);
            CreditNoteBox.Text = combinedPostTaxDed.ToString("0.00", CultureInfo.InvariantCulture);
            RoundOffBox.Text = result.RoundOff.ToString("0.00", CultureInfo.InvariantCulture);
            InvoiceTotalBox.Text = result.InvoiceTotal.ToString("0.00", CultureInfo.InvariantCulture);

            foreach (ComboBoxItem item in DirectionBox.Items)
            {
                if (string.Equals(item.Content?.ToString(), result.Direction, StringComparison.OrdinalIgnoreCase))
                {
                    DirectionBox.SelectedItem = item;
                    break;
                }
            }

            _rows.Clear();
            foreach (var r in result.Rows) _rows.Add(r);

            RefreshComputedDisplays();
            RefreshInputSelector();
            _userManualRotation = false;
            AutoSelectMatchingPageView();
            ApplyAutoRotationForCurrentPage();
            ShowSelectedPreview();
            ApplyZoomMode();
            RefreshAgentListAndSelection();
            RenderAgentOverlays();

            RawOcrTextBox.Text = result.RawOcrText;
            QrTextBox.Text = result.QrEvidence is { Detected: true } qr
                ? $"NIC e-Invoice QR Detected\nIRN: {qr.Irn}\nSeller GSTIN: {qr.SellerGstin}\nBuyer GSTIN: {qr.BuyerGstin}\nDoc No: {qr.DocNo} | Date: {qr.DocDate}\nTotal: {qr.TotalValue:N2} | Items: {qr.ItemCount}"
                : "No signed NIC GST e-Invoice QR detected on the source pages (UPI QRs are ignored).";
            EngineBadgeText.Text = string.IsNullOrWhiteSpace(result.EngineUsed)
                ? ""
                : $"{result.EngineUsed} · {result.ElapsedSeconds:0.0}s";
        }
        finally
        {
            _suppressFieldEvents = false;
        }
    }

    private void RefreshComputedDisplays()
    {
        _slabs.Clear();
        foreach (var s in _currentResult.GstSlabs) _slabs.Add(s);
        TaxBasisSummaryText.Text = $"Tax Basis: {_currentResult.TaxBasis}";

        var sgOk = GstChecksumValidator.IsValidGstin(_currentResult.Seller.Gstin);
        SellerGstinStateText.Text = string.IsNullOrWhiteSpace(_currentResult.Seller.Gstin)
            ? ""
            : (sgOk ? $"✓ {GstChecksumValidator.TryGetStateName(_currentResult.Seller.Gstin)}" : "✗ Bad checksum");
        SellerGstinStateText.Foreground = sgOk
            ? new SolidColorBrush(MediaColor.FromRgb(21, 128, 61))
            : new SolidColorBrush(MediaColor.FromRgb(185, 28, 28));

        var bgOk = GstChecksumValidator.IsValidGstin(_currentResult.Buyer.Gstin);
        BuyerGstinStateText.Text = string.IsNullOrWhiteSpace(_currentResult.Buyer.Gstin)
            ? ""
            : (bgOk ? $"✓ {GstChecksumValidator.TryGetStateName(_currentResult.Buyer.Gstin)}" : "✗ Bad checksum");
        BuyerGstinStateText.Foreground = bgOk
            ? new SolidColorBrush(MediaColor.FromRgb(21, 128, 61))
            : new SolidColorBrush(MediaColor.FromRgb(185, 28, 28));

        var v = _currentResult.Verification;
        if (v.IsBalanced && v.Errors.Count == 0)
        {
            VerifyBanner.Background = new SolidColorBrush(MediaColor.FromRgb(236, 253, 245));
            VerifyBannerText.Foreground = new SolidColorBrush(MediaColor.FromRgb(6, 95, 70));
            VerifyBannerText.Text = $"✓ Verified · Score {v.Score}/100 · All GSTIN & GST accounting math balanced ({_currentResult.InvoiceTotal:N2})";
        }
        else if (v.Errors.Count == 0)
        {
            VerifyBanner.Background = new SolidColorBrush(MediaColor.FromRgb(255, 251, 235));
            VerifyBannerText.Foreground = new SolidColorBrush(MediaColor.FromRgb(146, 64, 14));
            VerifyBannerText.Text = $"Review ({v.Score}/100): " + string.Join(" · ", v.Warnings.Take(3));
        }
        else
        {
            VerifyBanner.Background = new SolidColorBrush(MediaColor.FromRgb(254, 242, 242));
            VerifyBannerText.Foreground = new SolidColorBrush(MediaColor.FromRgb(153, 27, 27));
            VerifyBannerText.Text = $"Action Required ({v.Score}/100): " + string.Join(" · ", v.Errors.Take(3));
        }

        var sb = new StringBuilder();
        foreach (var e in v.Errors) sb.AppendLine("[ERROR] " + e);
        foreach (var w in v.Warnings) sb.AppendLine("[WARN]  " + w);
        foreach (var p in v.PassedChecks) sb.AppendLine("[PASS]  " + p);
        ChecksTextBox.Text = sb.ToString();
        UpdatePassToAahGate();
    }

    private void SyncControlsToResultAndReverify()
    {
        if (_suppressFieldEvents || !IsLoaded) return;
        _currentResult.Seller.Name = SellerNameBox.Text.Trim();
        _currentResult.Seller.Gstin = SellerGstinBox.Text.Trim();
        _currentResult.Seller.Pan = SellerPanBox.Text.Trim().ToUpperInvariant();
        _currentResult.Seller.Pincode = SellerPincodeBox.Text.Trim();
        _currentResult.Seller.Address = SellerAddressBox.Text.Trim();
        _currentResult.Buyer.Name = BuyerNameBox.Text.Trim();
        _currentResult.Buyer.Gstin = BuyerGstinBox.Text.Trim();
        _currentResult.InvoiceNumber = InvoiceNoBox.Text.Trim();
        _currentResult.InvoiceDate = NormalizeIndianDateToIso(InvoiceDateBox.Text);
        _currentResult.DocumentType = DocTypeBox.Text.Trim();
        _currentResult.PlaceOfSupply = PosBox.Text.Trim();
        _currentResult.Direction = (DirectionBox.SelectedItem as ComboBoxItem)?.Content?.ToString() ?? _currentResult.Direction;
        _currentResult.TaxableTotal = ParseDec(TaxableTotalBox.Text);
        _currentResult.CgstTotal = ParseDec(CgstTotalBox.Text);
        _currentResult.SgstTotal = ParseDec(SgstTotalBox.Text);
        _currentResult.IgstTotal = ParseDec(IgstTotalBox.Text);
        _currentResult.CessTotal = ParseDec(CessTotalBox.Text);
        _currentResult.OtherCharges = ParseDec(OtherChargesBox.Text);
        var enteredDed = Math.Abs(ParseDec(CreditNoteBox.Text));
        var existingCombined = _currentResult.CreditNoteTotal > 0m && _currentResult.PostTaxDiscountTotal > 0m &&
            Math.Abs(_currentResult.CreditNoteTotal - _currentResult.PostTaxDiscountTotal) > 0.01m
            ? _currentResult.CreditNoteTotal + _currentResult.PostTaxDiscountTotal
            : Math.Max(_currentResult.CreditNoteTotal, _currentResult.PostTaxDiscountTotal);
        if (Math.Abs(enteredDed - existingCombined) > 0.005m)
        {
            // User explicitly edited the deduction box: assign cleanly without wiping PostTaxDiscountTotal when unchanged
            if (_currentResult.PostTaxDiscountTotal > 0m && _currentResult.CreditNoteTotal == 0m)
                _currentResult.PostTaxDiscountTotal = enteredDed;
            else
            {
                _currentResult.CreditNoteTotal = enteredDed;
                _currentResult.PostTaxDiscountTotal = 0m;
            }
        }
        _currentResult.RoundOff = ParseDec(RoundOffBox.Text);
        _currentResult.InvoiceTotal = ParseDec(InvoiceTotalBox.Text);
        _currentResult.Rows = _rows.ToList();

        InvoiceMathVerifier.Verify(_currentResult);
        AgentCalculationEngine.BuildOrRefreshAgentViews(_currentResult);
        RefreshComputedDisplays();
        RefreshAgentListAndSelection();
        RenderAgentOverlays();
    }

    private static readonly string[] IndianDateInputFormats =
    [
        "dd-MM-yyyy", "d-M-yyyy", "dd-M-yyyy", "d-MM-yyyy",
        "dd/MM/yyyy", "d/M/yyyy", "dd/M/yyyy", "d/MM/yyyy",
        "dd.MM.yyyy", "d.M.yyyy", "dd.M.yyyy", "d.MM.yyyy",
        "yyyy-MM-dd", "yyyy/MM/dd",
        "dd-MMM-yyyy", "d-MMM-yyyy", "dd MMM yyyy", "d MMM yyyy",
        "dd-MMM-yy", "d-MMM-yy",
        "dd-MM-yy", "d-M-yy", "dd/MM/yy", "d/M/yy", "dd.MM.yy", "d.M.yy"
    ];

    internal static string FormatIndianDisplayDate(string? raw)
    {
        var s = (raw ?? string.Empty).Trim();
        if (s.Length == 0) return string.Empty;
        if (DateTime.TryParseExact(s, IndianDateInputFormats, CultureInfo.InvariantCulture, DateTimeStyles.None, out var dt))
            return dt.ToString("dd-MM-yyyy", CultureInfo.InvariantCulture);
        return s;
    }

    internal static string NormalizeIndianDateToIso(string? raw)
    {
        var s = (raw ?? string.Empty).Trim();
        if (s.Length == 0) return string.Empty;
        if (DateTime.TryParseExact(s, IndianDateInputFormats, CultureInfo.InvariantCulture, DateTimeStyles.None, out var dt))
            return dt.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);
        return s;
    }

    private static decimal ParseDec(string? s) =>
        decimal.TryParse(s?.Trim(), NumberStyles.Any, CultureInfo.InvariantCulture, out var d) ? d : 0m;

    private void EditableHeader_Changed(object sender, TextChangedEventArgs e)
    {
        if (_suppressFieldEvents || !IsLoaded) return;
        _headerSyncDebounceTimer.Stop();
        _headerSyncDebounceTimer.Start();
    }

    private void DirectionBox_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        _headerSyncDebounceTimer.Stop();
        SyncControlsToResultAndReverify();
    }

    private void Reaudit_Click(object sender, RoutedEventArgs e)
    {
        _headerSyncDebounceTimer.Stop();
        SyncControlsToResultAndReverify();
    }

    private void RowsGrid_CellEditEnding(object? sender, DataGridCellEditEndingEventArgs e) =>
        Dispatcher.BeginInvoke(new Action(() =>
        {
            if (RowsGrid.Items is System.ComponentModel.IEditableCollectionView { IsEditingItem: true } ||
                RowsGrid.Items is System.ComponentModel.IEditableCollectionView { IsAddingNew: true })
                return;
            SyncControlsToResultAndReverify();
        }), System.Windows.Threading.DispatcherPriority.Background);

    private void AddRow_Click(object sender, RoutedEventArgs e)
    {
        _rows.Add(new InvoiceLineItem { LineNumber = _rows.Count + 1 });
        SyncControlsToResultAndReverify();
    }

    private void DeleteRow_Click(object sender, RoutedEventArgs e)
    {
        if (RowsGrid.SelectedItem is InvoiceLineItem item)
        {
            _rows.Remove(item);
            SyncControlsToResultAndReverify();
        }
    }

    private static string ResolveDefaultMemoryDbPath() =>
        Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "Accounting Automation Hub",
            "MobileLink",
            "supplier_memory.db");

    private async void SaveResult_Click(object sender, RoutedEventArgs e)
    {
        _headerSyncDebounceTimer.Stop();
        RowsGrid.CommitEdit(DataGridEditingUnit.Cell, true);
        RowsGrid.CommitEdit(DataGridEditingUnit.Row, true);
        SyncControlsToResultAndReverify();
        var isPassToAah = ReferenceEquals(sender, SavePassAahBtn) || ReferenceEquals(sender, AgentSavePassBtn);
        var hasErrors = _currentResult.Verification.Errors.Count > 0 ||
                        string.Equals(_currentResult.Status, "Failed", StringComparison.OrdinalIgnoreCase);
        if (isPassToAah && hasErrors)
        {
            var errSummary = string.Join("\n• ", _currentResult.Verification.Errors.Take(5));
            System.Windows.MessageBox.Show(
                this,
                "Cannot pass this invoice to AAH while verification errors exist:\n\n• " + errSummary,
                "Resolve Verification Errors First",
                MessageBoxButton.OK,
                MessageBoxImage.Warning);
            return;
        }
        var target = _lastSavedResultPath;
        if (string.IsNullOrWhiteSpace(target))
        {
            var dlg = new SaveFileDialog
            {
                Title = "Save verified InvoiceVision JSON",
                Filter = "JSON files (*.json)|*.json",
                FileName = string.IsNullOrWhiteSpace(_currentResult.InvoiceNumber)
                    ? "invoice_result.json"
                    : $"invoice_{_currentResult.InvoiceNumber.Replace('/', '_')}.json"
            };
            if (dlg.ShowDialog(this) != true) return;
            target = dlg.FileName;
        }
        _currentResult.UserApproved = !hasErrors;
        AgentCalculationEngine.BuildOrRefreshAgentViews(_currentResult);

        // v2.10.38: If launched from AAH and the live Queue\SCAN-...\ folder was already removed/rejected/confirmed
        // in AAH while this window was open, save safely to Cache\SavedCopies instead of recreating a phantom Queue dir.
        var launchedFromAah = _launch.ClientId > 0 || !string.IsNullOrWhiteSpace(_launch.ScanId);
        var aahScanFolderMissing = false;
        if (launchedFromAah && !string.IsNullOrWhiteSpace(target))
        {
            try
            {
                var targetDir = Path.GetDirectoryName(Path.GetFullPath(target));
                var scanDir = !string.IsNullOrWhiteSpace(targetDir) &&
                              Path.GetFileName(targetDir).Equals("ChildHandoff", StringComparison.OrdinalIgnoreCase)
                    ? Path.GetDirectoryName(targetDir)
                    : targetDir;
                if (!string.IsNullOrWhiteSpace(scanDir) && !Directory.Exists(scanDir))
                {
                    aahScanFolderMissing = true;
                    var fallbackDir = Path.Combine(
                        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                        "InvoiceVisionChild",
                        "Cache",
                        "SavedCopies");
                    Directory.CreateDirectory(fallbackDir);
                    var safeName = string.IsNullOrWhiteSpace(_currentResult.InvoiceNumber)
                        ? (_launch.ScanId ?? "invoice")
                        : _currentResult.InvoiceNumber;
                    foreach (var bad in Path.GetInvalidFileNameChars())
                        safeName = safeName.Replace(bad, '_');
                    target = Path.Combine(fallbackDir, $"{safeName}_{DateTime.Now:yyyyMMdd_HHmmss}.json");
                }
            }
            catch { }
        }

        InvoiceExtractionOrchestrator.WriteJsonAtomically(target, _currentResult);
        if (!hasErrors && !aahScanFolderMissing)
        {
            try
            {
                var dir = Path.GetDirectoryName(Path.GetFullPath(target));
                if (!string.IsNullOrWhiteSpace(dir))
                {
                    var flagPath = Path.Combine(dir, "handoff_updated.flag");
                    var flagJson = JsonSerializer.Serialize(new
                    {
                        updatedUtc = DateTime.UtcNow.ToString("O", CultureInfo.InvariantCulture),
                        invoiceNumber = _currentResult.InvoiceNumber,
                        status = _currentResult.Status,
                        sellerName = _currentResult.Seller.Name,
                        sellerGstin = _currentResult.Seller.Gstin,
                        sellerPan = _currentResult.Seller.Pan,
                        sellerAddress = _currentResult.Seller.Address,
                        pendingLearnedLabelsCount = _currentResult.PendingLearnedLabels.Count
                    }, JsonOptions);
                    File.WriteAllText(flagPath, flagJson, new UTF8Encoding(false));
                }
            }
            catch { }
        }
        _lastSavedResultPath = target;

        if (launchedFromAah)
        {
            var timeTag = DateTime.Now.ToString("HH:mm:ss", CultureInfo.InvariantCulture);
            if (aahScanFolderMissing)
            {
                VerifyBannerText.Text = $"⚠ Scan already removed from AAH queue · Saved local copy ({timeTag})";
                StatusFooterText.Text = $"This scan was already confirmed or rejected in AAH. Saved local copy to {target} (use AAH ✕ Rejected → Restore if needed).";
                MessageBox.Show(
                    this,
                    $"This scan was already confirmed or removed from AAH's active queue while InvoiceVision was open.\n\nA backup copy was safely saved to:\n{target}\n\nIf you rejected it by mistake, open AAH's ✕ Rejected history drawer and click Restore.",
                    "Scan Already Removed in AAH",
                    MessageBoxButton.OK,
                    MessageBoxImage.Information);
                return;
            }
            VerifyBannerText.Text = $"✓ Saved & passed to AAH ({timeTag}) · Score {_currentResult.Verification.Score}/100 ({_currentResult.InvoiceTotal:N2})";
            StatusFooterText.Text = _currentResult.PendingLearnedLabels.Count > 0
                ? $"Saved & passed to AAH ({timeTag}) · {_currentResult.PendingLearnedLabels.Count} pending label(s) will save for supplier + globally on Confirm in AAH: {target}"
                : $"Saved & passed to AAH ({timeTag}): {target}";
            return;
        }

        if (_currentResult.PendingLearnedLabels.Count > 0)
        {
            var preview = string.Join("\n", _currentResult.PendingLearnedLabels.Select(l => $"• {l.LabelText} → {l.AgentName}"));
            var confirm = System.Windows.MessageBox.Show(
                this,
                $"Confirm & save {_currentResult.PendingLearnedLabels.Count} learned label name(s) for this supplier AND globally across all clients?\n\n{preview}",
                "Confirm Global & Supplier Label Learning",
                MessageBoxButton.YesNo,
                MessageBoxImage.Question);
            if (confirm == MessageBoxResult.Yes)
            {
                try
                {
                    var committed = await InvoiceExtractionOrchestrator.CommitLearnedLabelsAsync(
                        ResolveDefaultMemoryDbPath(),
                        _currentResult.Seller.Gstin,
                        _launch.ClientGstin,
                        _currentResult.PendingLearnedLabels,
                        _runtime);
                    StatusFooterText.Text = $"Saved JSON & committed {committed} learned label(s) (supplier + global): {target}";
                    return;
                }
                catch (Exception ex)
                {
                    StatusFooterText.Text = $"Saved JSON (label commit failed: {ex.Message}): {target}";
                    return;
                }
            }
        }
        StatusFooterText.Text = "Saved verified JSON: " + target;
    }

    private void InputSelector_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (!IsLoaded) return;
        _userManualRotation = false;
        ApplyAutoRotationForCurrentPage();
        ShowSelectedPreview();
        ApplyZoomMode();
        Dispatcher.BeginInvoke(new Action(RenderAgentOverlays), System.Windows.Threading.DispatcherPriority.Loaded);
    }

    private void PageViewSelector_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (!IsLoaded) return;
        ShowSelectedPreview();
        ApplyZoomMode();
        Dispatcher.BeginInvoke(new Action(RenderAgentOverlays), System.Windows.Threading.DispatcherPriority.Loaded);
    }

    private void RotateLeft_Click(object sender, RoutedEventArgs e)
    {
        _userManualRotation = true;
        ImageRotateTransform.Angle = (ImageRotateTransform.Angle + 270) % 360;
        ApplyZoomMode();
        Dispatcher.BeginInvoke(new Action(RenderAgentOverlays), System.Windows.Threading.DispatcherPriority.Loaded);
    }

    private void RotateRight_Click(object sender, RoutedEventArgs e)
    {
        _userManualRotation = true;
        ImageRotateTransform.Angle = (ImageRotateTransform.Angle + 90) % 360;
        ApplyZoomMode();
        Dispatcher.BeginInvoke(new Action(RenderAgentOverlays), System.Windows.Threading.DispatcherPriority.Loaded);
    }

    private void ZoomMode_Changed(object sender, RoutedEventArgs e)
    {
        if (!IsLoaded) return;
        if (FitViewRadio?.IsChecked == true)
        {
            _isCustomZoom = false;
            _zoomScale = 1.0;
        }
        else if (ActualViewRadio?.IsChecked == true)
        {
            _isCustomZoom = false;
            _zoomScale = 1.0;
        }
        ApplyZoomMode();
        Dispatcher.BeginInvoke(new Action(RenderAgentOverlays), DispatcherPriority.Loaded);
    }

    private void ZoomIn_Click(object sender, RoutedEventArgs e) => AdjustZoomByStep(1.2);
    private void ZoomOut_Click(object sender, RoutedEventArgs e) => AdjustZoomByStep(1.0 / 1.2);

    private void AdjustZoomByStep(double factor)
    {
        if (PreviewImage?.Source is not BitmapSource bmp) return;
        if (!_isCustomZoom)
        {
            if (FitViewRadio?.IsChecked == true && PreviewImage.ActualWidth > 10 && bmp.PixelWidth > 0)
                _zoomScale = PreviewImage.ActualWidth / bmp.PixelWidth;
            else
                _zoomScale = 1.0;
        }
        _zoomScale = Math.Clamp(_zoomScale * factor, 0.25, 4.0);
        _isCustomZoom = true;
        if (FitViewRadio is not null) FitViewRadio.IsChecked = false;
        if (ActualViewRadio is not null) ActualViewRadio.IsChecked = false;
        ApplyZoomMode();
        Dispatcher.BeginInvoke(new Action(RenderAgentOverlays), DispatcherPriority.Loaded);
    }

    private void ImageScroller_PreviewMouseWheel(object sender, MouseWheelEventArgs e)
    {
        if ((Keyboard.Modifiers & ModifierKeys.Control) == ModifierKeys.Control)
        {
            AdjustZoomByStep(e.Delta > 0 ? 1.15 : (1.0 / 1.15));
            e.Handled = true;
        }
    }

    private void ImageScroller_SizeChanged(object sender, SizeChangedEventArgs e)
    {
        if (!IsLoaded) return;
        if (FitViewRadio?.IsChecked == true)
        {
            ApplyZoomMode();
            Dispatcher.BeginInvoke(new Action(RenderAgentOverlays), System.Windows.Threading.DispatcherPriority.Loaded);
        }
    }

    private int GetPagePreprocessOrientation(int activePage)
    {
        if (activePage >= 0 && activePage < _currentResult.PagePreprocessOrientations.Count)
        {
            var deg = _currentResult.PagePreprocessOrientations[activePage];
            if (deg is 90 or 180 or 270) return deg;
        }
        return _currentResult.AgentRegions
            .Where(r => r.PageIndex == activePage)
            .Select(r => r.PreprocessOrientationDeg)
            .FirstOrDefault(d => d is 90 or 180 or 270);
    }

    private bool IsShowingPreprocessedPage(int activePage) =>
        PageViewSelector?.SelectedIndex == 1 &&
        activePage >= 0 &&
        activePage < _currentResult.PreprocessedPageImages.Count &&
        File.Exists(_currentResult.PreprocessedPageImages[activePage]);

    private void ApplyAutoRotationForCurrentPage()
    {
        if (_userManualRotation || ImageRotateTransform is null) return;
        var activePage = Math.Max(0, InputSelector?.SelectedIndex ?? 0);
        if (!IsShowingPreprocessedPage(activePage))
        {
            var prepDeg = GetPagePreprocessOrientation(activePage);
            if (prepDeg is 90 or 180 or 270)
            {
                // preprocess.py rotates ori_label 90 by 90° CCW (= 270° CW), 180 by 180°, 270 by 90° CW
                ImageRotateTransform.Angle = prepDeg == 90 ? 270 : (prepDeg == 270 ? 90 : 180);
                return;
            }
        }
        var deg = _currentResult.AgentRegions
            .Where(r => r.PageIndex == activePage && r.HasRegion)
            .Select(r => r.DetectedOrientationDeg)
            .FirstOrDefault(d => d is 90 or 180 or 270);
        if (deg == 0)
        {
            deg = _currentResult.AgentRegions
                .Where(r => r.PageIndex == activePage)
                .Select(r => r.DetectedOrientationDeg)
                .FirstOrDefault(d => d is 90 or 180 or 270);
        }
        ImageRotateTransform.Angle = ((deg % 360) + 360) % 360;
    }

    private void ApplyZoomMode()
    {
        if (PreviewImage is null || ImageStageGrid is null || ImageScroller is null) return;
        if (_isCustomZoom && PreviewImage.Source is BitmapSource zoomBmp)
        {
            ImageScroller.HorizontalScrollBarVisibility = System.Windows.Controls.ScrollBarVisibility.Auto;
            ImageScroller.VerticalScrollBarVisibility = System.Windows.Controls.ScrollBarVisibility.Auto;
            PreviewImage.Stretch = Stretch.Uniform;
            PreviewImage.Width = Math.Max(64.0, Math.Floor(zoomBmp.PixelWidth * _zoomScale));
            PreviewImage.Height = Math.Max(64.0, Math.Floor(zoomBmp.PixelHeight * _zoomScale));
            ImageStageGrid.HorizontalAlignment = System.Windows.HorizontalAlignment.Left;
            ImageStageGrid.VerticalAlignment = System.Windows.VerticalAlignment.Top;
            if (ZoomPercentText is not null)
                ZoomPercentText.Text = $"{Math.Round(_zoomScale * 100.0):0}%";
            return;
        }
        if (ActualViewRadio?.IsChecked == true)
        {
            ImageScroller.HorizontalScrollBarVisibility = System.Windows.Controls.ScrollBarVisibility.Auto;
            ImageScroller.VerticalScrollBarVisibility = System.Windows.Controls.ScrollBarVisibility.Auto;
            PreviewImage.Stretch = Stretch.None;
            PreviewImage.Width = double.NaN;
            PreviewImage.Height = double.NaN;
            ImageStageGrid.HorizontalAlignment = System.Windows.HorizontalAlignment.Left;
            ImageStageGrid.VerticalAlignment = System.Windows.VerticalAlignment.Top;
            if (ZoomPercentText is not null) ZoomPercentText.Text = "100%";
            return;
        }

        ImageScroller.HorizontalScrollBarVisibility = System.Windows.Controls.ScrollBarVisibility.Disabled;
        ImageScroller.VerticalScrollBarVisibility = System.Windows.Controls.ScrollBarVisibility.Disabled;
        PreviewImage.Stretch = Stretch.Uniform;
        ImageStageGrid.HorizontalAlignment = System.Windows.HorizontalAlignment.Center;
        ImageStageGrid.VerticalAlignment = System.Windows.VerticalAlignment.Center;
        if (ZoomPercentText is not null) ZoomPercentText.Text = "Fit";

        if (PreviewImage.Source is BitmapSource bmp && ImageScroller.ViewportWidth > 32 && ImageScroller.ViewportHeight > 32)
        {
            var angle = (((int)Math.Round(ImageRotateTransform?.Angle ?? 0.0)) % 360 + 360) % 360;
            var swapped = angle == 90 || angle == 270;
            var availW = Math.Max(100.0, ImageScroller.ViewportWidth - 16.0);
            var availH = Math.Max(100.0, ImageScroller.ViewportHeight - 16.0);
            var preW = swapped ? availH : availW;
            var preH = swapped ? availW : availH;
            var imgW = Math.Max(1.0, (double)bmp.PixelWidth);
            var imgH = Math.Max(1.0, (double)bmp.PixelHeight);
            var scale = Math.Min(preW / imgW, preH / imgH);
            PreviewImage.Width = Math.Floor(imgW * scale);
            PreviewImage.Height = Math.Floor(imgH * scale);
        }
        else
        {
            PreviewImage.Width = double.NaN;
            PreviewImage.Height = double.NaN;
        }
    }

    private void FullScreenBtn_Click(object sender, RoutedEventArgs e)
    {
        SetWindowFullScreen(FullScreenBtn.IsChecked == true);
    }

    private void SetWindowFullScreen(bool enable)
    {
        if (_isWindowFullScreen == enable)
        {
            if (FullScreenBtn is not null) FullScreenBtn.IsChecked = enable;
            return;
        }

        _isWindowFullScreen = enable;
        if (FullScreenBtn is not null)
        {
            FullScreenBtn.IsChecked = enable;
            FullScreenBtn.Content = enable ? "⛶ Exit Full Screen" : "⛶ Full Screen";
        }

        if (enable)
        {
            _savedWindowState = WindowState;
            _savedWindowStyle = WindowStyle;
            _savedResizeMode = ResizeMode;
            WindowStyle = WindowStyle.None;
            ResizeMode = ResizeMode.NoResize;
            WindowState = WindowState.Normal;
            WindowState = WindowState.Maximized;
        }
        else
        {
            WindowStyle = _savedWindowStyle;
            ResizeMode = _savedResizeMode;
            WindowState = _savedWindowState == WindowState.Minimized ? WindowState.Normal : _savedWindowState;
        }

        Dispatcher.BeginInvoke(new Action(() =>
        {
            ApplyZoomMode();
            RenderAgentOverlays();
        }), System.Windows.Threading.DispatcherPriority.Loaded);
    }

    private void PhotoFullScreenBtn_Click(object sender, RoutedEventArgs e)
    {
        SetPhotoFullScreen(PhotoFullScreenBtn.IsChecked == true);
    }

    private void SetPhotoFullScreen(bool enable)
    {
        if (_isPhotoFullScreen == enable)
        {
            if (PhotoFullScreenBtn is not null) PhotoFullScreenBtn.IsChecked = enable;
            return;
        }

        _isPhotoFullScreen = enable;
        if (PhotoFullScreenBtn is not null)
        {
            PhotoFullScreenBtn.IsChecked = enable;
            PhotoFullScreenBtn.Content = enable ? "⛶ Restore Split" : "⛶ Expand Photo";
        }

        if (enable)
        {
            if (LeftPhotoCol.Width.Value > 0) _savedLeftColWidth = LeftPhotoCol.Width;
            if (RightReviewCol.Width.Value > 0) _savedRightColWidth = RightReviewCol.Width;
            RightReviewBorder.Visibility = Visibility.Collapsed;
            MainGridSplitter.Visibility = Visibility.Collapsed;
            MainSplitterCol.Width = new GridLength(0);
            RightReviewCol.MinWidth = 0;
            RightReviewCol.Width = new GridLength(0);
            LeftPhotoCol.Width = new GridLength(1, GridUnitType.Star);
        }
        else
        {
            MainSplitterCol.Width = new GridLength(6);
            RightReviewCol.MinWidth = 420;
            LeftPhotoCol.Width = _savedLeftColWidth.Value > 0 ? _savedLeftColWidth : new GridLength(43, GridUnitType.Star);
            RightReviewCol.Width = _savedRightColWidth.Value > 0 ? _savedRightColWidth : new GridLength(57, GridUnitType.Star);
            MainGridSplitter.Visibility = Visibility.Visible;
            RightReviewBorder.Visibility = Visibility.Visible;
        }

        Dispatcher.BeginInvoke(new Action(() =>
        {
            ApplyZoomMode();
            RenderAgentOverlays();
        }), System.Windows.Threading.DispatcherPriority.Loaded);
    }

    private static bool IsTextInputFocused() =>
        Keyboard.FocusedElement is System.Windows.Controls.Primitives.TextBoxBase or PasswordBox;

    private async void MainWindow_KeyDown(object sender, KeyEventArgs e)
    {
        var ctrl = (Keyboard.Modifiers & ModifierKeys.Control) == ModifierKeys.Control;
        if (ctrl && e.Key == Key.S)
        {
            if (!_isBusy)
            {
                SaveResult_Click(SavePassAahBtn.IsEnabled ? SavePassAahBtn : SaveResultBtn, new RoutedEventArgs());
            }
            e.Handled = true;
            return;
        }
        if (e.Key == Key.F5)
        {
            if (!_isBusy)
                await RunExtractionAsync(_defaultExtractMode);
            e.Handled = true;
            return;
        }
        if (ctrl && e.Key == Key.Z && !IsTextInputFocused())
        {
            if (UndoLastAgentBoxChange())
                e.Handled = true;
            return;
        }
        if ((ctrl || !IsTextInputFocused()) && (e.Key is Key.OemPlus or Key.Add))
        {
            AdjustZoomByStep(1.2);
            e.Handled = true;
            return;
        }
        if ((ctrl || !IsTextInputFocused()) && (e.Key is Key.OemMinus or Key.Subtract))
        {
            AdjustZoomByStep(1.0 / 1.2);
            e.Handled = true;
            return;
        }
        if (ctrl && (e.Key is Key.D0 or Key.NumPad0))
        {
            _isCustomZoom = false;
            _zoomScale = 1.0;
            if (FitViewRadio is not null) FitViewRadio.IsChecked = true;
            ApplyZoomMode();
            _ = Dispatcher.BeginInvoke(new Action(RenderAgentOverlays), DispatcherPriority.Loaded);
            e.Handled = true;
            return;
        }
        if (e.Key == Key.F11)
        {
            SetWindowFullScreen(!_isWindowFullScreen);
            e.Handled = true;
        }
        else if (e.Key == Key.Escape)
        {
            if (_isPhotoFullScreen)
            {
                SetPhotoFullScreen(false);
                e.Handled = true;
            }
            else if (_isWindowFullScreen)
            {
                SetWindowFullScreen(false);
                e.Handled = true;
            }
        }
    }

    private static (int Width, int Height)? TryReadImagePixelSize(string path)
    {
        if (string.IsNullOrWhiteSpace(path) || !File.Exists(path) || Path.GetExtension(path).Equals(".pdf", StringComparison.OrdinalIgnoreCase))
            return null;
        try
        {
            using var fs = File.OpenRead(path);
            var frame = BitmapFrame.Create(fs, BitmapCreateOptions.DelayCreation, BitmapCacheOption.None);
            return (frame.PixelWidth, frame.PixelHeight);
        }
        catch
        {
            return null;
        }
    }

    private void AutoSelectMatchingPageView()
    {
        if (InputSelector is null || PageViewSelector is null) return;
        var idx = Math.Max(0, InputSelector.SelectedIndex);
        if (idx >= _currentResult.PreprocessedPageImages.Count)
            return;
        var p2Path = _currentResult.PreprocessedPageImages[idx];
        if (!File.Exists(p2Path))
            return;
        var origPath = idx < _currentResult.RenderedPageImages.Count && File.Exists(_currentResult.RenderedPageImages[idx])
            ? _currentResult.RenderedPageImages[idx]
            : (idx < _sourceFiles.Count ? _sourceFiles[idx] : string.Empty);
        var origSz = TryReadImagePixelSize(origPath);
        var p2Sz = TryReadImagePixelSize(p2Path);
        var dimsDiffer = origSz is { } o && p2Sz is { } p && (o.Width != p.Width || o.Height != p.Height);
        var hasPreprocessRotation = GetPagePreprocessOrientation(idx) is 90 or 180 or 270;
        var hasPageRegions = _currentResult.AgentRegions.Any(r => r.PageIndex == idx && r.HasRegion);
        // Always switch to preprocessed p2 (where agentRegions were located) whenever p2 was rotated,
        // resized/cropped, or carries detected zone boxes.
        if (dimsDiffer || hasPreprocessRotation || hasPageRegions)
        {
            if (PageViewSelector.SelectedIndex != 1)
                PageViewSelector.SelectedIndex = 1;
            else
                ShowSelectedPreview();
        }
    }

    private void ClearImagePreview()
    {
        if (PreviewImage is null || NoImageHint is null || ImageMetaText is null) return;
        _activeDisplayedImagePath = null;
        PreviewImage.Source = null;
        AgentOverlayCanvas?.Children.Clear();
        NoImageHint.Visibility = Visibility.Visible;
        ImageMetaText.Text = "No file selected";
    }

    private void ShowSelectedPreview()
    {
        if (InputSelector is null || PreviewImage is null || PageViewSelector is null) return;
        var idx = InputSelector.SelectedIndex;
        var totalPages = GetTotalPageCount();
        if (idx < 0 || idx >= totalPages)
        {
            ClearImagePreview();
            return;
        }

        var wantDewarped = PageViewSelector.SelectedIndex == 1;
        string path = string.Empty;
        if (wantDewarped && idx < _currentResult.PreprocessedPageImages.Count && File.Exists(_currentResult.PreprocessedPageImages[idx]))
            path = _currentResult.PreprocessedPageImages[idx];
        else if (idx < _currentResult.RenderedPageImages.Count && File.Exists(_currentResult.RenderedPageImages[idx]))
            path = _currentResult.RenderedPageImages[idx];
        else if (idx < _sourceFiles.Count)
            path = _sourceFiles[idx];
        else if (idx < _currentResult.PreprocessedPageImages.Count && File.Exists(_currentResult.PreprocessedPageImages[idx]))
            path = _currentResult.PreprocessedPageImages[idx];

        if (string.IsNullOrWhiteSpace(path) || !File.Exists(path) || Path.GetExtension(path).Equals(".pdf", StringComparison.OrdinalIgnoreCase))
        {
            _activeDisplayedImagePath = null;
            PreviewImage.Source = null;
            NoImageHint.Text = (string.IsNullOrWhiteSpace(path) ? $"Page {idx + 1}" : Path.GetFileName(path)) + " (PDF page preview renders during Extract)";
            NoImageHint.Visibility = Visibility.Visible;
            ImageMetaText.Text = string.IsNullOrWhiteSpace(path) ? $"Page {idx + 1}" : Path.GetFileName(path);
            return;
        }

        try
        {
            var bmp = new BitmapImage();
            bmp.BeginInit();
            bmp.CacheOption = BitmapCacheOption.OnLoad;
            bmp.UriSource = new Uri(path, UriKind.Absolute);
            bmp.EndInit();
            bmp.Freeze();
            _activeDisplayedImagePath = path;
            PreviewImage.Source = bmp;
            NoImageHint.Visibility = Visibility.Collapsed;
            ImageMetaText.Text = $"{bmp.PixelWidth}×{bmp.PixelHeight} px · {Path.GetFileName(path)}";
            ApplyZoomMode();
            Dispatcher.BeginInvoke(new Action(RenderAgentOverlays), System.Windows.Threading.DispatcherPriority.Loaded);
        }
        catch (Exception ex)
        {
            _activeDisplayedImagePath = null;
            PreviewImage.Source = null;
            NoImageHint.Text = "Image preview error: " + ex.Message;
            NoImageHint.Visibility = Visibility.Visible;
        }
    }
}
