using System.Globalization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using InvoiceVisionChild.Contracts;
using InvoiceVisionChild.Core;
using MediaColor = System.Windows.Media.Color;
using WpfPoint = System.Windows.Point;
using WpfShape = System.Windows.Shapes;

namespace InvoiceVisionChild.App;

public sealed class AgentListItemVm
{
    public string RegionId { get; init; } = string.Empty;
    public string AgentName { get; init; } = string.Empty;
    public string DisplayName { get; init; } = string.Empty;
    public string StatusLabel { get; init; } = "PASS";
    public Brush StatusBg { get; init; } = Brushes.DarkGreen;
    public Brush StatusFg { get; init; } = Brushes.White;
    public string PageLabel { get; init; } = "P1";
    public string SourceBadge { get; init; } = string.Empty;
    public string ToolTipText { get; init; } = string.Empty;
    public string Summary { get; init; } = string.Empty;
    public AgentRegionBox Box { get; init; } = new();
}

public partial class MainWindow
{
    private enum OverlayDragMode
    {
        None,
        DrawNew,
        MoveBox,
        ResizeTL,
        ResizeTR,
        ResizeBL,
        ResizeBR
    }

    private sealed record AgentBoxUndoSnapshot(
        AgentRegionBox Box,
        int PageIndex,
        double X1,
        double Y1,
        double X2,
        double Y2,
        bool HasRegion,
        bool IsUserDrawn,
        bool IsModified,
        bool WasAddedNew,
        bool WasRemovedPeer,
        int RemovedIndex);

    private readonly Stack<AgentBoxUndoSnapshot> _boxUndoStack = new();
    private AgentBoxUndoSnapshot? _pendingDragUndo;
    private string _selectedAgentName = "supplier_identity";
    private string _selectedRegionId = string.Empty;
    private bool _drawAsExtraBox;
    private OverlayDragMode _dragMode = OverlayDragMode.None;
    private AgentRegionBox? _dragBox;
    private WpfPoint _dragStartPt;
    private double _origX1, _origY1, _origX2, _origY2;
    private WpfShape.Rectangle? _rubberBandRect;

    private void PushAgentBoxUndo(AgentBoxUndoSnapshot snap)
    {
        if (_boxUndoStack.Count >= 30)
        {
            var keep = _boxUndoStack.Take(29).Reverse().ToList();
            _boxUndoStack.Clear();
            foreach (var item in keep) _boxUndoStack.Push(item);
        }
        _boxUndoStack.Push(snap);
        if (UndoBoxBtn is not null) UndoBoxBtn.IsEnabled = _boxUndoStack.Count > 0;
    }

    private bool UndoLastAgentBoxChange()
    {
        if (_boxUndoStack.Count == 0) return false;
        var snap = _boxUndoStack.Pop();
        if (UndoBoxBtn is not null) UndoBoxBtn.IsEnabled = _boxUndoStack.Count > 0;

        if (snap.WasAddedNew)
        {
            _currentResult.AgentRegions.Remove(snap.Box);
        }
        else if (snap.WasRemovedPeer)
        {
            if (!_currentResult.AgentRegions.Contains(snap.Box))
            {
                var idx = Math.Clamp(snap.RemovedIndex, 0, _currentResult.AgentRegions.Count);
                _currentResult.AgentRegions.Insert(idx, snap.Box);
            }
            snap.Box.PageIndex = snap.PageIndex;
            snap.Box.X1 = snap.X1;
            snap.Box.Y1 = snap.Y1;
            snap.Box.X2 = snap.X2;
            snap.Box.Y2 = snap.Y2;
            snap.Box.HasRegion = snap.HasRegion;
            snap.Box.IsUserDrawn = snap.IsUserDrawn;
            snap.Box.IsModified = snap.IsModified;
        }
        else
        {
            snap.Box.PageIndex = snap.PageIndex;
            snap.Box.X1 = snap.X1;
            snap.Box.Y1 = snap.Y1;
            snap.Box.X2 = snap.X2;
            snap.Box.Y2 = snap.Y2;
            snap.Box.HasRegion = snap.HasRegion;
            snap.Box.IsUserDrawn = snap.IsUserDrawn;
            snap.Box.IsModified = snap.IsModified;
        }

        _selectedAgentName = snap.Box.AgentName;
        _selectedRegionId = snap.Box.RegionId;
        RefreshAgentListAndSelection();
        RenderAgentOverlays();
        StatusFooterText.Text = $"Undid last Agent Box change ({snap.Box.DisplayName}).";
        return true;
    }

    private void UndoBoxBtn_Click(object sender, RoutedEventArgs e) => UndoLastAgentBoxChange();

    private void UpdateAgentBoxToolbarVisibility()
    {
        if (AgentBoxToolsPanel is null || ShowAgentBoxesCheck is null) return;
        AgentBoxToolsPanel.Visibility = ShowAgentBoxesCheck.IsChecked == true
            ? Visibility.Visible
            : Visibility.Collapsed;
    }

    private void MainRightTabs_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (!IsLoaded || !ReferenceEquals(e.Source, MainRightTabs)) return;
        var inAgentMode = ReferenceEquals(MainRightTabs?.SelectedItem, AgentModeTab);
        if (ShowAgentBoxesCheck is not null)
        {
            ShowAgentBoxesCheck.IsChecked = inAgentMode;
        }
        UpdateAgentBoxToolbarVisibility();
        RenderAgentOverlays();
    }

    private void ShowAgentBoxes_Changed(object sender, RoutedEventArgs e)
    {
        if (!IsLoaded) return;
        UpdateAgentBoxToolbarVisibility();
        RenderAgentOverlays();
    }

    private static string FormatShortAgentTarget(string? agentName) =>
        (agentName ?? string.Empty).Trim().ToLowerInvariant() switch
        {
            "supplier_identity" => "Supplier",
            "buyer_direction" or "buyer_identity" => "Buyer",
            "invoice_header" => "Header",
            "line_items" or "item_table" => "Item Table",
            "hsn_classification" => "HSN / GST%",
            "tax_summary_slab" => "Tax Summary",
            "discount_charges" or "discount_roundoff" => "Discount",
            "round_off" or "roundoff" or "rounding" => "Round Off",
            "totals_words" or "footer_grand_total" => "Grand Total",
            "qr_authority" or "qr_cross_check" or "einvoice_irn" or "einvoice_details" or "einvoice" => "e-Invoice (IRN/QR)",
            var other => string.IsNullOrWhiteSpace(other) ? "Agent" : other
        };

    private void UpdateDrawBoxButtonText()
    {
        if (DrawAgentBoxBtn is not null)
            DrawAgentBoxBtn.Content = $"Draw Box: {FormatShortAgentTarget(_selectedAgentName)}";
    }

    private void UpdatePendingLearningStatusText()
    {
        if (PendingLearningStatusText is null) return;
        var pend = _currentResult.PendingLearnedLabels;
        var skip = _currentResult.SkippedConflictLabels;
        if (pend.Count == 0 && skip.Count == 0)
        {
            PendingLearningStatusText.Text = "Label Auto-Learning: draws & Re-OCR only stage candidate names — saves for supplier + globally ONLY after Confirm.";
            PendingLearningStatusText.Foreground = new SolidColorBrush(MediaColor.FromRgb(71, 85, 105));
            return;
        }
        var parts = new List<string>();
        if (skip.Count > 0)
        {
            var skTxt = string.Join(", ", skip.Take(2).Select(s => $"\"{s.LabelText}\" ({s.OwnerAgent})"));
            parts.Add($"Excluded genuine peer overlap: {skTxt}");
        }
        if (pend.Count > 0)
        {
            var pTxt = string.Join(", ", pend.Take(3).Select(p => $"\"{p.LabelText}\" → {p.AgentName}"));
            parts.Add($"Pending learning (saves for supplier + globally on Confirm): {pTxt}");
        }
        PendingLearningStatusText.Text = string.Join("  ·  ", parts);
        PendingLearningStatusText.Foreground = pend.Count > 0
            ? new SolidColorBrush(MediaColor.FromRgb(15, 118, 110))
            : new SolidColorBrush(MediaColor.FromRgb(180, 83, 9));
    }

    private void DrawTargetAgentCombo_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppressAgentEvents || !IsLoaded) return;
        if (DrawTargetAgentCombo?.SelectedItem is AgentListItemVm vm)
        {
            _suppressAgentEvents = true;
            try
            {
                _selectedAgentName = vm.AgentName;
                var listMatch = _agentItems.FirstOrDefault(a => a.AgentName.Equals(vm.AgentName, StringComparison.OrdinalIgnoreCase)) ?? vm;
                _selectedRegionId = listMatch.RegionId;
                if (AgentListBox is not null) AgentListBox.SelectedItem = listMatch;
                PopulateAgentInspector(listMatch.Box);
                UpdateDrawBoxButtonText();
                RenderAgentOverlays();
            }
            finally
            {
                _suppressAgentEvents = false;
            }
        }
    }

    private void DrawInspectorBoxBtn_Click(object sender, RoutedEventArgs e)
    {
        if (ShowAgentBoxesCheck is not null) ShowAgentBoxesCheck.IsChecked = true;
        if (AddExtraBoxBtn is not null) AddExtraBoxBtn.IsChecked = false;
        if (DrawAgentBoxBtn is not null) DrawAgentBoxBtn.IsChecked = true;
        _drawAsExtraBox = false;
        UpdateDrawBoxButtonText();
        StatusFooterText.Text = $"Drawing mode ON for {FormatShortAgentTarget(_selectedAgentName)} — drag a box on the left photo.";
    }

    private void SnapshotPrimaryDiscountBoxIfMissing(AgentRegionBox? box)
    {
        if (box is null || !box.HasRegion ||
            !box.AgentName.Equals("discount_charges", StringComparison.OrdinalIgnoreCase))
            return;
        box.Properties ??= new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        if (box.Properties.ContainsKey("boxDiscountAmount") || box.Properties.ContainsKey("boxCreditNoteAmount"))
            return;
        var invFmt = CultureInfo.InvariantCulture;
        var mode = string.Equals(_currentResult.DiscountMode, "PostTax", StringComparison.OrdinalIgnoreCase) ? "PostTax" : "PreTax";
        var disc = mode == "PostTax" ? _currentResult.PostTaxDiscountTotal : _currentResult.InvoiceDiscount;
        box.Properties["boxDiscountAmount"] = Math.Abs(disc).ToString("0.00", invFmt);
        box.Properties["boxDiscountMode"] = mode;
        box.Properties["boxCreditNoteAmount"] = Math.Abs(_currentResult.CreditNoteTotal).ToString("0.00", invFmt);
        box.Properties["boxAlreadyNetted"] = "false";
    }

    private void AddInspectorBoxBtn_Click(object sender, RoutedEventArgs e)
    {
        SnapshotPrimaryDiscountBoxIfMissing(GetSelectedAgentBox());
        if (ShowAgentBoxesCheck is not null) ShowAgentBoxesCheck.IsChecked = true;
        if (DrawAgentBoxBtn is not null) DrawAgentBoxBtn.IsChecked = false;
        if (AddExtraBoxBtn is not null) AddExtraBoxBtn.IsChecked = true;
        _drawAsExtraBox = true;
        UpdateDrawBoxButtonText();
        StatusFooterText.Text = $"Add Extra Box ON for {FormatShortAgentTarget(_selectedAgentName)} — drag another box on the photo without replacing the existing one.";
    }

    private void DrawAgentBoxBtn_Changed(object sender, RoutedEventArgs e)
    {
        if (_suppressAgentEvents || AgentOverlayCanvas is null) return;
        var active = DrawAgentBoxBtn.IsChecked == true;
        if (active && AddExtraBoxBtn is not null && AddExtraBoxBtn.IsChecked == true)
        {
            _suppressAgentEvents = true;
            try { AddExtraBoxBtn.IsChecked = false; }
            finally { _suppressAgentEvents = false; }
        }
        _drawAsExtraBox = AddExtraBoxBtn?.IsChecked == true;
        AgentOverlayCanvas.Cursor = (active || _drawAsExtraBox) ? Cursors.Cross : Cursors.Arrow;
        UpdateDrawBoxButtonText();
    }

    private void AddExtraBoxBtn_Changed(object sender, RoutedEventArgs e)
    {
        if (_suppressAgentEvents || AgentOverlayCanvas is null) return;
        var extraOn = AddExtraBoxBtn?.IsChecked == true;
        if (extraOn && DrawAgentBoxBtn is not null && DrawAgentBoxBtn.IsChecked == true)
        {
            _suppressAgentEvents = true;
            try { DrawAgentBoxBtn.IsChecked = false; }
            finally { _suppressAgentEvents = false; }
        }
        _drawAsExtraBox = extraOn;
        var drawOn = DrawAgentBoxBtn?.IsChecked == true;
        AgentOverlayCanvas.Cursor = (drawOn || _drawAsExtraBox) ? Cursors.Cross : Cursors.Arrow;
        if (extraOn)
            StatusFooterText.Text = $"Add Extra Box ON for {FormatShortAgentTarget(_selectedAgentName)} — drag a new box on the photo.";
        UpdateDrawBoxButtonText();
    }

    private void PreviewImage_SizeChanged(object sender, SizeChangedEventArgs e) => RenderAgentOverlays();

    private void RefreshAgentListAndSelection()
    {
        if (AgentListBox is null) return;
        _suppressAgentEvents = true;
        try
        {
            _agentItems.Clear();
            _drawTargetItems.Clear();
            var seenTargets = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (var box in _currentResult.AgentRegions)
            {
                string label;
                Brush bg;
                Brush fg = Brushes.White;
                if (box.IsModified)
                {
                    label = "MOD";
                    bg = new SolidColorBrush(MediaColor.FromRgb(217, 119, 6));
                }
                else if (box.Passed)
                {
                    label = "PASS";
                    bg = new SolidColorBrush(MediaColor.FromRgb(21, 128, 61));
                }
                else
                {
                    label = "ISSUE";
                    bg = new SolidColorBrush(MediaColor.FromRgb(185, 28, 28));
                }

                var itemVm = new AgentListItemVm
                {
                    RegionId = box.RegionId,
                    AgentName = box.AgentName,
                    DisplayName = string.IsNullOrWhiteSpace(box.DisplayName) ? box.AgentName : box.DisplayName,
                    StatusLabel = label,
                    StatusBg = bg,
                    StatusFg = fg,
                    PageLabel = box.HasRegion ? $"P{box.PageIndex + 1}" : "-",
                    SourceBadge = FormatSourceBadge(box),
                    ToolTipText = string.IsNullOrWhiteSpace(box.ProvenanceChain) ? box.ExtractedBy : box.ProvenanceChain,
                    Summary = box.Summary,
                    Box = box
                };
                _agentItems.Add(itemVm);
                if (seenTargets.Add(box.AgentName))
                    _drawTargetItems.Add(itemVm);
            }

            var match = (!string.IsNullOrWhiteSpace(_selectedRegionId)
                            ? _agentItems.FirstOrDefault(a => a.RegionId.Equals(_selectedRegionId, StringComparison.OrdinalIgnoreCase))
                            : null)
                        ?? _agentItems.FirstOrDefault(a => a.AgentName.Equals(_selectedAgentName, StringComparison.OrdinalIgnoreCase))
                        ?? _agentItems.FirstOrDefault();
            if (match is not null)
            {
                _selectedAgentName = match.AgentName;
                _selectedRegionId = match.RegionId;
                AgentListBox.SelectedItem = match;
                var comboMatch = _drawTargetItems.FirstOrDefault(t => t.AgentName.Equals(match.AgentName, StringComparison.OrdinalIgnoreCase));
                if (DrawTargetAgentCombo is not null)
                    DrawTargetAgentCombo.SelectedItem = comboMatch ?? match;
                PopulateAgentInspector(match.Box);
            }
            UpdateDrawBoxButtonText();
            UpdatePendingLearningStatusText();
        }
        finally
        {
            _suppressAgentEvents = false;
        }
    }

    private void AgentListBox_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppressAgentEvents || !IsLoaded) return;
        if (AgentListBox.SelectedItem is AgentListItemVm vm)
        {
            _suppressAgentEvents = true;
            try
            {
                _selectedAgentName = vm.AgentName;
                _selectedRegionId = vm.RegionId;
                var comboMatch = _drawTargetItems.FirstOrDefault(t => t.AgentName.Equals(vm.AgentName, StringComparison.OrdinalIgnoreCase));
                if (DrawTargetAgentCombo is not null)
                    DrawTargetAgentCombo.SelectedItem = comboMatch ?? vm;
                PopulateAgentInspector(vm.Box);
                UpdateDrawBoxButtonText();
                RenderAgentOverlays();
            }
            finally
            {
                _suppressAgentEvents = false;
            }
        }
    }

    private static string FormatSourceBadge(AgentRegionBox box)
    {
        var ext = (string.IsNullOrWhiteSpace(box.ExtractedBy) ? box.SourceEngine : box.ExtractedBy).Trim();
        if (string.IsNullOrWhiteSpace(ext) || ext.Equals("Not Detected", StringComparison.OrdinalIgnoreCase))
            return "Not Detected";
        if (ext.Contains("User Region Re-OCR", StringComparison.OrdinalIgnoreCase))
            return "User Re-OCR";
        if (ext.Contains("User Override", StringComparison.OrdinalIgnoreCase))
            return "User Override";
        if (ext.Contains("NIC", StringComparison.OrdinalIgnoreCase) && ext.Contains("QR", StringComparison.OrdinalIgnoreCase))
            return ext.Contains("LightOn", StringComparison.OrdinalIgnoreCase) ? "NIC QR+LightOn" : "NIC QR";
        if (ext.Contains("GLM-OCR", StringComparison.OrdinalIgnoreCase))
            return "LightOn+GLM";
        if (ext.Contains("Qwen3-VL", StringComparison.OrdinalIgnoreCase))
            return ext.Contains("LightOn", StringComparison.OrdinalIgnoreCase) ? "LightOn+Qwen" : "Qwen3-VL";
        if (ext.Contains("Supplier Memory", StringComparison.OrdinalIgnoreCase))
            return "LightOn+Mem";
        if (ext.Contains("Cached", StringComparison.OrdinalIgnoreCase))
            return "LightOn (Cache)";
        if (ext.Contains("LightOn", StringComparison.OrdinalIgnoreCase))
            return "LightOnOCR";
        return ext.Length > 16 ? ext[..16] : ext;
    }

    private AgentRegionBox? GetSelectedAgentBox() =>
        (!string.IsNullOrWhiteSpace(_selectedRegionId)
            ? _currentResult.AgentRegions.FirstOrDefault(b => b.RegionId.Equals(_selectedRegionId, StringComparison.OrdinalIgnoreCase))
            : null)
        ?? _currentResult.AgentRegions.FirstOrDefault(b => b.AgentName.Equals(_selectedAgentName, StringComparison.OrdinalIgnoreCase));

    private void ClearSelectedBox_Click(object sender, RoutedEventArgs e)
    {
        var box = GetSelectedAgentBox();
        if (box is null) return;
        var peers = _currentResult.AgentRegions
            .Where(b => b.AgentName.Equals(box.AgentName, StringComparison.OrdinalIgnoreCase))
            .ToList();
        if (peers.Count > 1)
        {
            var removedIdx = _currentResult.AgentRegions.IndexOf(box);
            PushAgentBoxUndo(new AgentBoxUndoSnapshot(
                box, box.PageIndex, box.X1, box.Y1, box.X2, box.Y2,
                box.HasRegion, box.IsUserDrawn, box.IsModified,
                WasAddedNew: false, WasRemovedPeer: true, RemovedIndex: removedIdx));
            _currentResult.AgentRegions.Remove(box);
            AgentCalculationEngine.BuildOrRefreshAgentViews(_currentResult);
            var remaining = _currentResult.AgentRegions.FirstOrDefault(b => b.AgentName.Equals(box.AgentName, StringComparison.OrdinalIgnoreCase));
            _selectedRegionId = remaining?.RegionId ?? string.Empty;
        }
        else
        {
            PushAgentBoxUndo(new AgentBoxUndoSnapshot(
                box, box.PageIndex, box.X1, box.Y1, box.X2, box.Y2,
                box.HasRegion, box.IsUserDrawn, box.IsModified,
                WasAddedNew: false, WasRemovedPeer: false, RemovedIndex: -1));
            box.HasRegion = false;
            box.IsUserDrawn = false;
            box.IsModified = false;
            box.X1 = 0.0;
            box.Y1 = 0.0;
            box.X2 = 0.0;
            box.Y2 = 0.0;
        }
        RefreshAgentListAndSelection();
        RenderAgentOverlays();
        StatusFooterText.Text = $"Cleared box overlay for {box.DisplayName}.";
    }

    private void PopulateAgentInspector(AgentRegionBox box)
    {
        if (SelectedAgentTitleText is null) return;
        _suppressAgentEvents = true;
        try
        {
            SelectedAgentTitleText.Text = string.IsNullOrWhiteSpace(box.DisplayName) ? box.AgentName : box.DisplayName;
            var hasBox = box.HasRegion && (box.X2 - box.X1) > 0.005 && (box.Y2 - box.Y1) > 0.005;
            SelectedAgentBoxCoordsText.Text = hasBox
                ? string.Create(CultureInfo.InvariantCulture, $"Page {box.PageIndex + 1} · [{box.X1:0.00}, {box.Y1:0.00}] → [{box.X2:0.00}, {box.Y2:0.00}]")
                : "No box on photo (use Draw Box to mark area)";
            if (SelectedAgentProvenanceText is not null)
            {
                var ext = string.IsNullOrWhiteSpace(box.ExtractedBy) ? box.SourceEngine : box.ExtractedBy;
                var sub = string.IsNullOrWhiteSpace(box.SubAgent) ? box.AgentName : box.SubAgent;
                var ch = string.IsNullOrWhiteSpace(box.ChildAgent) ? $"audit_{box.AgentName}" : box.ChildAgent;
                SelectedAgentProvenanceText.Text = $"Extracted By: {ext}\nSub-Agent: {sub}  ·  Child Audit: {ch}";
            }
            SelectedAgentFormulaBox.Text = box.FormulaText;
            if (!string.IsNullOrWhiteSpace(box.IssueText))
            {
                SelectedAgentIssueText.Text = "⚠ " + box.IssueText;
                SelectedAgentIssueText.Visibility = Visibility.Visible;
            }
            else
            {
                SelectedAgentIssueText.Text = string.Empty;
                SelectedAgentIssueText.Visibility = Visibility.Collapsed;
            }
            RegionHintBox.Text = box.UserHint ?? string.Empty;

            AgentPartyPropsPanel.Visibility = Visibility.Collapsed;
            AgentHeaderPropsPanel.Visibility = Visibility.Collapsed;
            AgentItemsPropsPanel.Visibility = Visibility.Collapsed;
            AgentHsnPropsPanel.Visibility = Visibility.Collapsed;
            AgentDiscountPropsPanel.Visibility = Visibility.Collapsed;
            if (AgentRoundOffPropsPanel is not null) AgentRoundOffPropsPanel.Visibility = Visibility.Collapsed;
            AgentFooterPropsPanel.Visibility = Visibility.Collapsed;
            AgentQrPropsPanel.Visibility = Visibility.Collapsed;

            var name = (box.AgentName ?? string.Empty).ToLowerInvariant();
            if (name == "supplier_identity")
            {
                AgentPartyPropsPanel.Visibility = Visibility.Visible;
                AgentPartyNameBox.Text = _currentResult.Seller.Name;
                AgentPartyGstinBox.Text = _currentResult.Seller.Gstin;
                AgentPartyPanBox.Text = _currentResult.Seller.Pan;
                AgentPartyPincodeBox.Text = _currentResult.Seller.Pincode;
                AgentPartyAddressBox.Text = _currentResult.Seller.Address;
            }
            else if (name is "buyer_direction" or "buyer_identity")
            {
                AgentPartyPropsPanel.Visibility = Visibility.Visible;
                AgentPartyNameBox.Text = _currentResult.Buyer.Name;
                AgentPartyGstinBox.Text = _currentResult.Buyer.Gstin;
                AgentPartyPanBox.Text = _currentResult.Buyer.Pan;
                AgentPartyPincodeBox.Text = _currentResult.Buyer.Pincode;
                AgentPartyAddressBox.Text = _currentResult.Buyer.Address;
            }
            else if (name == "invoice_header")
            {
                AgentHeaderPropsPanel.Visibility = Visibility.Visible;
                AgentInvNoBox.Text = _currentResult.InvoiceNumber;
                AgentInvDateBox.Text = FormatIndianDisplayDate(_currentResult.InvoiceDate);
                AgentPosBox.Text = _currentResult.PlaceOfSupply;
                AgentDocTypeBox.Text = _currentResult.DocumentType;
                AgentRcmCheck.IsChecked = _currentResult.ReverseCharge;
            }
            else if (name is "line_items" or "item_table" or "tax_summary_slab")
            {
                AgentItemsPropsPanel.Visibility = Visibility.Visible;
                var isIncl = _currentResult.TaxBasis.Equals("Inclusive", StringComparison.OrdinalIgnoreCase);
                TaxBasisInclusiveRadio.IsChecked = isIncl;
                TaxBasisExclusiveRadio.IsChecked = !isIncl;
            }
            else if (name == "hsn_classification")
            {
                AgentHsnPropsPanel.Visibility = Visibility.Visible;
                if (AgentHsnGrid.SelectedIndex < 0 && _rows.Count > 0)
                    AgentHsnGrid.SelectedIndex = 0;
                SyncHsnRateEditorFromGrid();
            }
            else if (name is "discount_charges" or "discount_roundoff")
            {
                AgentDiscountPropsPanel.Visibility = Visibility.Visible;
                var invFmt = CultureInfo.InvariantCulture;
                var discBoxesCount = _currentResult.AgentRegions.Count(b =>
                    b.AgentName.Equals("discount_charges", StringComparison.OrdinalIgnoreCase) && b.HasRegion);
                var hasSavedDisc = box.Properties is not null && box.Properties.ContainsKey("boxDiscountAmount");
                var hasSavedCn = box.Properties is not null && box.Properties.ContainsKey("boxCreditNoteAmount");
                var boxOrd = 1;
                var hasExtraOrd = box.RegionId is not null && box.RegionId.Contains('#') &&
                    int.TryParse(box.RegionId[(box.RegionId.LastIndexOf('#') + 1)..], NumberStyles.Integer, invFmt, out boxOrd) &&
                    boxOrd >= 2;
                var preventCrossBoxPrefill = hasExtraOrd || discBoxesCount > 1;
                var boxDiscAmt = hasSavedDisc
                    ? (decimal.TryParse(box.Properties!["boxDiscountAmount"], NumberStyles.Any, invFmt, out var parsedBd) ? parsedBd : 0m)
                    : (preventCrossBoxPrefill ? 0m : _currentResult.InvoiceDiscount);
                var boxCnAmt = hasSavedCn
                    ? (decimal.TryParse(box.Properties!["boxCreditNoteAmount"], NumberStyles.Any, invFmt, out var parsedBcn) ? parsedBcn : 0m)
                    : (preventCrossBoxPrefill ? 0m : _currentResult.CreditNoteTotal);
                var boxMode = box.Properties is not null &&
                              box.Properties.TryGetValue("boxDiscountMode", out var rawBm) &&
                              !string.IsNullOrWhiteSpace(rawBm)
                    ? rawBm.Trim()
                    : _currentResult.DiscountMode;
                AgentInvDiscountBox.Text = boxDiscAmt.ToString("0.00", invFmt);
                AgentCreditNoteBox.Text = boxCnAmt.ToString("0.00", invFmt);
                foreach (ComboBoxItem item in AgentDiscountModeCombo.Items)
                {
                    if (string.Equals(item.Content?.ToString(), boxMode, StringComparison.OrdinalIgnoreCase))
                    {
                        AgentDiscountModeCombo.SelectedItem = item;
                        break;
                    }
                }
            }
            else if (name is "round_off" or "roundoff" or "rounding")
            {
                if (AgentRoundOffPropsPanel is not null) AgentRoundOffPropsPanel.Visibility = Visibility.Visible;
                AgentRoundOffBox.Text = _currentResult.RoundOff.ToString("0.00", CultureInfo.InvariantCulture);
            }
            else if (name is "totals_words" or "footer_grand_total")
            {
                AgentFooterPropsPanel.Visibility = Visibility.Visible;
                AgentFooterTotalBox.Text = _currentResult.InvoiceTotal.ToString("0.00", CultureInfo.InvariantCulture);
            }
            else if (name is "qr_authority" or "qr_cross_check" or "einvoice_irn" or "einvoice_details" or "einvoice")
            {
                AgentQrPropsPanel.Visibility = Visibility.Visible;
                var irnEff = _currentResult.Irn;
                var ackNoEff = _currentResult.AckNo;
                var ackDtEff = _currentResult.AckDate;
                if (_currentResult.QrEvidence is { Detected: true } qr)
                {
                    if (string.IsNullOrWhiteSpace(irnEff)) irnEff = qr.Irn;
                    if (string.IsNullOrWhiteSpace(ackNoEff)) ackNoEff = qr.AckNo;
                    if (string.IsNullOrWhiteSpace(ackDtEff)) ackDtEff = qr.AckDate;
                    AgentQrSummaryText.Text = $"IRN: {irnEff}\nAck No: {ackNoEff} | Ack Date: {ackDtEff} | QR Doc: {qr.DocNo} | Total: {qr.TotalValue:N2}";
                    AgentQrApplyTruthBtn.Visibility = Visibility.Visible;
                }
                else
                {
                    AgentQrApplyTruthBtn.Visibility = Visibility.Collapsed;
                    if (!string.IsNullOrWhiteSpace(irnEff) || !string.IsNullOrWhiteSpace(ackNoEff) || !string.IsNullOrWhiteSpace(ackDtEff))
                    {
                        AgentQrSummaryText.Text = $"IRN: {irnEff}\nAck No: {ackNoEff} | Ack Date: {ackDtEff}";
                    }
                    else
                    {
                        AgentQrSummaryText.Text = "No e-Invoice QR or IRN detected on the current image. Draw a box around the IRN / Ack No / QR area or enter them below.";
                    }
                }
                AgentIrnBox.Text = irnEff;
                AgentAckNoBox.Text = ackNoEff;
                AgentAckDateBox.Text = ackDtEff;
            }
        }
        finally
        {
            _suppressAgentEvents = false;
        }
    }

    private void SyncHsnRateEditorFromGrid()
    {
        if (AgentHsnGrid.SelectedItem is InvoiceLineItem row)
        {
            AgentGstRateCombo.Text = row.GstRate.ToString("0.##", CultureInfo.InvariantCulture);
            AgentLockRateCheck.IsChecked = row.LockGstRate || row.GstRate == 0m;
        }
    }

    private void AgentHsnGrid_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppressAgentEvents || !IsLoaded) return;
        _suppressAgentEvents = true;
        try { SyncHsnRateEditorFromGrid(); }
        finally { _suppressAgentEvents = false; }
    }

    private void ApplyAgentParty_Click(object sender, RoutedEventArgs e)
    {
        var isBuyer = _selectedAgentName.Equals("buyer_direction", StringComparison.OrdinalIgnoreCase) ||
                      _selectedAgentName.Equals("buyer_identity", StringComparison.OrdinalIgnoreCase);
        var party = isBuyer ? _currentResult.Buyer : _currentResult.Seller;
        party.Name = AgentPartyNameBox.Text.Trim();
        party.Gstin = GstChecksumValidator.NormalizeGstin(AgentPartyGstinBox.Text);
        party.Pan = AgentPartyPanBox.Text.Trim().ToUpperInvariant();
        party.Pincode = AgentPartyPincodeBox.Text.Trim();
        party.Address = AgentPartyAddressBox.Text.Trim();

        AgentCalculationEngine.RecalculateFromOcrBase(_currentResult);
        BindResult(_currentResult);
        StatusFooterText.Text = $"Updated {(isBuyer ? "Buyer" : "Seller")} details & recalculated.";
    }

    private void ApplyAgentHeader_Click(object sender, RoutedEventArgs e)
    {
        _currentResult.InvoiceNumber = AgentInvNoBox.Text.Trim();
        _currentResult.InvoiceDate = NormalizeIndianDateToIso(AgentInvDateBox.Text);
        _currentResult.PlaceOfSupply = AgentPosBox.Text.Trim();
        _currentResult.DocumentType = AgentDocTypeBox.Text.Trim();
        _currentResult.ReverseCharge = AgentRcmCheck.IsChecked == true;
        InvoiceMathVerifier.Verify(_currentResult);
        BindResult(_currentResult);
        StatusFooterText.Text = "Updated invoice header properties.";
    }

    private void TaxBasis_Changed(object sender, RoutedEventArgs e)
    {
        if (_suppressAgentEvents || !IsLoaded) return;
        var basis = TaxBasisInclusiveRadio.IsChecked == true ? "Inclusive" : "Exclusive";
        AgentCalculationEngine.RecalculateFromOcrBase(_currentResult, basis);
        BindResult(_currentResult);
        StatusFooterText.Text = $"Recalculated invoice under Tax Basis = {basis}.";
    }

    private void SyncHeaderFromRows_Click(object sender, RoutedEventArgs e)
    {
        AgentCalculationEngine.RecalculateFromOcrBase(_currentResult);
        BindResult(_currentResult);
        StatusFooterText.Text = "Synced invoice header totals from active rows.";
    }

    private List<int> GetSelectedRowIndices(DataGrid grid)
    {
        var list = new List<int>();
        foreach (var obj in grid.SelectedItems)
        {
            if (obj is InvoiceLineItem row)
            {
                var idx = _currentResult.Rows.IndexOf(row);
                if (idx >= 0) list.Add(idx);
            }
        }
        return list.Distinct().OrderBy(i => i).ToList();
    }

    private void AgentMergeRows_Click(object sender, RoutedEventArgs e)
    {
        var indices = GetSelectedRowIndices(AgentRowsGrid);
        if (indices.Count < 2)
        {
            System.Windows.MessageBox.Show(this, "Hold Ctrl/Shift and select 2 or more rows in the table to merge them into one row.", "Merge Rows", MessageBoxButton.OK, MessageBoxImage.Information);
            return;
        }
        if (AgentCalculationEngine.MergeRows(_currentResult, indices))
        {
            BindResult(_currentResult);
            StatusFooterText.Text = $"Merged {indices.Count} rows into row #{indices[0] + 1}.";
        }
    }

    private void AgentMarkFree_Click(object sender, RoutedEventArgs e) => UpdateSelectedRowsKind("FreeZeroValue");
    private void AgentIgnoreRow_Click(object sender, RoutedEventArgs e) => UpdateSelectedRowsKind("IgnoredSummary");
    private void AgentRestoreItem_Click(object sender, RoutedEventArgs e) => UpdateSelectedRowsKind("Item");

    private void UpdateSelectedRowsKind(string rowKind)
    {
        var indices = GetSelectedRowIndices(AgentRowsGrid);
        if (indices.Count == 0)
        {
            System.Windows.MessageBox.Show(this, "Select at least one row first.", "Row Classification", MessageBoxButton.OK, MessageBoxImage.Information);
            return;
        }
        foreach (var idx in indices)
            AgentCalculationEngine.SetRowKind(_currentResult, idx, rowKind);
        BindResult(_currentResult);
        StatusFooterText.Text = $"Classified {indices.Count} row(s) as {rowKind}.";
    }

    private void ApplyAgentGstRate_Click(object sender, RoutedEventArgs e)
    {
        if (!decimal.TryParse(AgentGstRateCombo.Text.Trim(), NumberStyles.Any, CultureInfo.InvariantCulture, out var rate) || rate < 0m)
        {
            System.Windows.MessageBox.Show(this, "Enter a valid non-negative GST rate (e.g. 0, 5, 12, 18, 28).", "GST %", MessageBoxButton.OK, MessageBoxImage.Warning);
            return;
        }
        var indices = GetSelectedRowIndices(AgentHsnGrid);
        if (indices.Count == 0 && _currentResult.Rows.Count > 0)
            indices.Add(0);
        if (indices.Count == 0) return;

        var lockRate = AgentLockRateCheck.IsChecked == true;
        foreach (var idx in indices)
            AgentCalculationEngine.SetRowGstRate(_currentResult, idx, rate, lockRate);
        BindResult(_currentResult);
        StatusFooterText.Text = $"Set {rate:0.##}% GST (locked={lockRate}) on {indices.Count} row(s) and recalculated from OCR base.";
    }

    private void ApplyDiscountBoxesToInvoiceAndRecalculate(decimal boxDiscAmt, string boxMode, decimal boxCnAmt, bool resetNettedOnEdit)
    {
        var invFmt = CultureInfo.InvariantCulture;
        var selBox = GetSelectedAgentBox();
        var discBoxes = _currentResult.AgentRegions
            .Where(b => b.AgentName.Equals("discount_charges", StringComparison.OrdinalIgnoreCase) && b.HasRegion)
            .ToList();

        if (selBox is not null && selBox.AgentName.Equals("discount_charges", StringComparison.OrdinalIgnoreCase))
        {
            selBox.Properties ??= new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            selBox.Properties["boxDiscountAmount"] = Math.Abs(boxDiscAmt).ToString("0.00", invFmt);
            selBox.Properties["boxDiscountMode"] = boxMode;
            selBox.Properties["boxDiscountModeUserSet"] = "true";
            selBox.Properties["boxCreditNoteAmount"] = Math.Abs(boxCnAmt).ToString("0.00", invFmt);
            if (resetNettedOnEdit)
                selBox.Properties["boxAlreadyNetted"] = "false";
        }

        var trackedBoxes = discBoxes
            .Where(b => b.Properties is not null &&
                        (b.Properties.ContainsKey("boxDiscountAmount") || b.Properties.ContainsKey("boxCreditNoteAmount")))
            .ToList();

        if (trackedBoxes.Count > 1)
        {
            decimal preNettable = 0m;
            decimal postTotal = 0m;
            decimal cnSum = 0m;
            foreach (var db in trackedBoxes)
            {
                var p = db.Properties!;
                var amt = p.TryGetValue("boxDiscountAmount", out var sa) && decimal.TryParse(sa, NumberStyles.Any, invFmt, out var da) ? Math.Abs(da) : 0m;
                var cn = p.TryGetValue("boxCreditNoteAmount", out var sc) && decimal.TryParse(sc, NumberStyles.Any, invFmt, out var dc) ? Math.Abs(dc) : 0m;
                var dm = p.TryGetValue("boxDiscountMode", out var sm) && sm.Equals("PostTax", StringComparison.OrdinalIgnoreCase) ? "PostTax" : "PreTax";
                var netted = p.TryGetValue("boxAlreadyNetted", out var sn) && sn.Equals("true", StringComparison.OrdinalIgnoreCase);
                if (dm == "PostTax")
                    postTotal += amt;
                else if (!netted)
                    preNettable += amt;
                cnSum += cn;
            }
            _currentResult.InvoiceDiscount = Math.Round(preNettable, 2, MidpointRounding.AwayFromZero);
            _currentResult.PostTaxDiscountTotal = Math.Round(postTotal, 2, MidpointRounding.AwayFromZero);
            _currentResult.DiscountMode = (postTotal > 0m && preNettable <= 0m) ? "PostTax" : "PreTax";
            _currentResult.CreditNoteTotal = Math.Round(cnSum, 2, MidpointRounding.AwayFromZero);
        }
        else
        {
            var prevDisc = _currentResult.InvoiceDiscount;
            _currentResult.InvoiceDiscount = Math.Abs(boxDiscAmt);
            _currentResult.DiscountMode = boxMode;
            _currentResult.PostTaxDiscountTotal = boxMode.Equals("PostTax", StringComparison.OrdinalIgnoreCase) ? Math.Abs(boxDiscAmt) : 0m;
            if (prevDisc > 0m && Math.Abs(boxDiscAmt) == 0m)
            {
                foreach (var r in _currentResult.Rows)
                    r.Discount = 0m;
            }
            _currentResult.CreditNoteTotal = Math.Abs(boxCnAmt);
        }

        AgentCalculationEngine.RecalculateFromOcrBase(_currentResult);
        BindResult(_currentResult);
    }

    private void AgentDiscountModeCombo_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppressAgentEvents || !IsLoaded) return;
        var mode = (AgentDiscountModeCombo.SelectedItem as ComboBoxItem)?.Content?.ToString() ?? "PreTax";
        var boxVal = Math.Abs(ParseDec(AgentInvDiscountBox.Text));
        var cnVal = Math.Abs(ParseDec(AgentCreditNoteBox.Text));
        ApplyDiscountBoxesToInvoiceAndRecalculate(boxVal, mode, cnVal, resetNettedOnEdit: true);
        StatusFooterText.Text = $"Switched box discount mode to {mode} (Discount={_currentResult.DiscountTotal:N2}, Taxable={_currentResult.TaxableTotal:N2}, Total={_currentResult.InvoiceTotal:N2}).";
    }

    private void ApplyAgentDiscount_Click(object sender, RoutedEventArgs e)
    {
        var newDisc = Math.Abs(ParseDec(AgentInvDiscountBox.Text));
        var mode = (AgentDiscountModeCombo.SelectedItem as ComboBoxItem)?.Content?.ToString() ?? "PreTax";
        var newCn = Math.Abs(ParseDec(AgentCreditNoteBox.Text));
        ApplyDiscountBoxesToInvoiceAndRecalculate(newDisc, mode, newCn, resetNettedOnEdit: true);
        StatusFooterText.Text = $"Applied {mode} discount ({_currentResult.DiscountTotal:N2}) & recalculated GST + totals.";
    }

    private void ApplyAgentRoundOff_Click(object sender, RoutedEventArgs e)
    {
        _currentResult.RoundOff = ParseDec(AgentRoundOffBox.Text);
        AgentCalculationEngine.RecalculateFromOcrBase(_currentResult);
        BindResult(_currentResult);
        StatusFooterText.Text = $"Updated Round Off = {_currentResult.RoundOff:+0.00;-0.00;0.00}.";
    }

    private void AutoSyncRoundOff_Click(object sender, RoutedEventArgs e)
    {
        AgentCalculationEngine.RecalculateFromOcrBase(_currentResult, syncRoundOff: true);
        BindResult(_currentResult);
        StatusFooterText.Text = $"Auto-synced Round Off = {_currentResult.RoundOff:+0.00;-0.00;0.00}.";
    }

    private void ApplyAgentFooter_Click(object sender, RoutedEventArgs e)
    {
        _currentResult.InvoiceTotal = ParseDec(AgentFooterTotalBox.Text);
        AgentCalculationEngine.RecalculateFromOcrBase(_currentResult);
        BindResult(_currentResult);
        StatusFooterText.Text = $"Updated Grand Total = {_currentResult.InvoiceTotal:N2}.";
    }

    private void ApplyAgentEinvoice_Click(object sender, RoutedEventArgs e)
    {
        var rawIrn = (AgentIrnBox.Text ?? string.Empty).Trim();
        var cleanedIrn = new string(rawIrn.Where(char.IsLetterOrDigit).ToArray());
        if (cleanedIrn.Length == 64)
        {
            cleanedIrn = cleanedIrn
                .Replace('O', '0')
                .Replace('o', '0')
                .Replace('I', '1')
                .Replace('l', '1')
                .ToLowerInvariant();
        }
        else if (!string.IsNullOrEmpty(rawIrn))
        {
            cleanedIrn = rawIrn.Replace("-", string.Empty).Replace(" ", string.Empty).ToLowerInvariant();
        }

        _currentResult.Irn = cleanedIrn;
        _currentResult.AckNo = new string((AgentAckNoBox.Text ?? string.Empty).Where(char.IsDigit).ToArray());
        if (string.IsNullOrWhiteSpace(_currentResult.AckNo))
            _currentResult.AckNo = (AgentAckNoBox.Text ?? string.Empty).Trim();
        _currentResult.AckDate = NormalizeIndianDateToIso(AgentAckDateBox.Text);

        AgentCalculationEngine.BuildOrRefreshAgentViews(_currentResult);
        BindResult(_currentResult);
        StatusFooterText.Text = string.IsNullOrWhiteSpace(_currentResult.Irn) && string.IsNullOrWhiteSpace(_currentResult.AckNo)
            ? "Cleared e-Invoice IRN / Ack fields."
            : $"Updated e-Invoice details (IRN={(string.IsNullOrWhiteSpace(_currentResult.Irn) ? "-" : _currentResult.Irn[..Math.Min(12, _currentResult.Irn.Length)] + "...")}, AckNo={_currentResult.AckNo}).";
    }

    private void ApplyQrTruth_Click(object sender, RoutedEventArgs e)
    {
        if (_currentResult.QrEvidence is not { Detected: true } qr) return;
        if (!string.IsNullOrWhiteSpace(qr.SellerGstin)) _currentResult.Seller.Gstin = qr.SellerGstin;
        if (!string.IsNullOrWhiteSpace(qr.BuyerGstin)) _currentResult.Buyer.Gstin = qr.BuyerGstin;
        if (!string.IsNullOrWhiteSpace(qr.DocNo)) _currentResult.InvoiceNumber = qr.DocNo;
        if (qr.TotalValue > 0m) _currentResult.InvoiceTotal = qr.TotalValue;
        AgentCalculationEngine.RecalculateFromOcrBase(_currentResult);
        BindResult(_currentResult);
        StatusFooterText.Text = "Applied e-Invoice QR authority.";
    }

    private async void ReocrThisRegion_Click(object sender, RoutedEventArgs e)
    {
        var box = GetSelectedAgentBox();
        if (box is null) return;
        box.UserHint = RegionHintBox.Text.Trim();
        var targets = box.AgentName.Equals("discount_charges", StringComparison.OrdinalIgnoreCase)
            ? new List<AgentRegionBox> { box }
            : _currentResult.AgentRegions
                .Where(b => b.AgentName.Equals(box.AgentName, StringComparison.OrdinalIgnoreCase) &&
                            b.HasRegion && (b.X2 - b.X1) > 0.005 && (b.Y2 - b.Y1) > 0.005)
                .ToList();
        if (targets.Count == 0) targets.Add(box);
        await ExecuteRegionReocrAsync(targets);
    }

    private async void ReocrAllChanged_Click(object sender, RoutedEventArgs e)
    {
        var cur = GetSelectedAgentBox();
        if (cur is not null) cur.UserHint = RegionHintBox.Text.Trim();
        var modAgents = _currentResult.AgentRegions
            .Where(b => b.IsModified)
            .Select(b => b.AgentName)
            .ToHashSet(StringComparer.OrdinalIgnoreCase);
        var targets = _currentResult.AgentRegions
            .Where(b => b.IsModified || (modAgents.Contains(b.AgentName) && b.HasRegion && (b.X2 - b.X1) > 0.005))
            .ToList();
        if (targets.Count == 0 && cur is not null) targets.Add(cur);
        if (targets.Count == 0) return;
        await ExecuteRegionReocrAsync(targets);
    }

    private async Task ExecuteRegionReocrAsync(IReadOnlyList<AgentRegionBox> boxes)
    {
        if (!_runtime.IsReady)
        {
            System.Windows.MessageBox.Show(this, _runtime.Summary, "Runtime Missing", MessageBoxButton.OK, MessageBoxImage.Error);
            return;
        }
        var validBoxes = boxes.Where(b => b.HasRegion && (b.X2 - b.X1) > 0.005 && (b.Y2 - b.Y1) > 0.005).ToList();
        if (validBoxes.Count == 0)
        {
            var firstTitle = boxes.FirstOrDefault()?.DisplayName ?? "this agent";
            System.Windows.MessageBox.Show(this,
                $"Click 'Draw Box' and drag a box on the photo for {firstTitle} before running Re-OCR.",
                "No Region Box Selected",
                MessageBoxButton.OK,
                MessageBoxImage.Information);
            return;
        }
        var activePage = Math.Max(0, InputSelector?.SelectedIndex ?? 0);
        var items = validBoxes.Select(b => new AgentRegionReocrItem
        {
            RegionId = b.RegionId,
            AgentName = b.AgentName,
            PageIndex = b.PageIndex,
            X1 = b.X1,
            Y1 = b.Y1,
            X2 = b.X2,
            Y2 = b.Y2,
            UserHint = b.UserHint ?? string.Empty,
            DiscountMode = b.Properties is not null &&
                           b.Properties.TryGetValue("boxDiscountModeUserSet", out var us) &&
                           us.Equals("true", StringComparison.OrdinalIgnoreCase) &&
                           b.Properties.TryGetValue("boxDiscountMode", out var bdm)
                ? bdm
                : string.Empty,
            // Drawn boxes live in P2 (preprocessed/rotated) coordinate space; prefer preprocessed page when rotated!
            ImagePath = b.PageIndex >= 0 && b.PageIndex < _currentResult.PreprocessedPageImages.Count &&
                        !string.IsNullOrWhiteSpace(_currentResult.PreprocessedPageImages[b.PageIndex]) &&
                        System.IO.File.Exists(_currentResult.PreprocessedPageImages[b.PageIndex])
                ? _currentResult.PreprocessedPageImages[b.PageIndex]
                : (b.PageIndex == activePage ? (_activeDisplayedImagePath ?? string.Empty) : string.Empty),
            DetectedOrientationDeg = b.DetectedOrientationDeg,
            PreprocessOrientationDeg = b.PreprocessOrientationDeg
        }).ToList();

        _runCts?.Cancel();
        _runCts = new CancellationTokenSource();
        SetBusy(true);
        try
        {
            var baseReq = new InvoiceExtractionRequest
            {
                RequestId = _currentResult.RequestId,
                ClientId = _launch.ClientId,
                ClientName = _launch.ClientName,
                ClientGstin = _launch.ClientGstin,
                FinancialYear = _launch.FinancialYear,
                ScanId = _launch.ScanId,
                DirectionHint = _currentResult.Direction,
                MemoryDbPath = ResolveDefaultMemoryDbPath(),
                OutputPath = _lastSavedResultPath ?? string.Empty
            };
            var updated = await InvoiceExtractionOrchestrator.ReocrRegionsAsync(
                _currentResult,
                items,
                baseReq,
                _runtime,
                (pct, msg) => Dispatcher.BeginInvoke(() =>
                {
                    WorkProgressBar.Value = Math.Clamp(pct, 0, 100);
                    StatusFooterText.Text = msg;
                }),
                _runCts.Token);
            BindResult(updated);
            var msgParts = new List<string>();
            if (updated.ReocrWarnings.Count > 0)
            {
                msgParts.Add("\u26A0 " + string.Join("; ", updated.ReocrWarnings));
            }
            if (updated.SkippedConflictLabels.Count > 0)
            {
                var firstSkip = updated.SkippedConflictLabels[0];
                msgParts.Add($"Skipped \"{firstSkip.LabelText}\" (owned by {firstSkip.OwnerAgent})");
            }
            if (updated.PendingLearnedLabels.Count > 0)
            {
                var lblList = string.Join(", ", updated.PendingLearnedLabels.Take(2).Select(l => $"\"{l.LabelText}\" → {l.AgentName}"));
                msgParts.Add($"Staged pending label(s) [saves after Confirm]: {lblList}");
            }
            StatusFooterText.Text = msgParts.Count > 0
                ? string.Join(" · ", msgParts)
                : $"Re-OCR'd {items.Count} region(s) only: {string.Join(", ", items.Select(i => i.AgentName))}.";
        }
        catch (OperationCanceledException)
        {
            StatusFooterText.Text = "Region Re-OCR cancelled.";
        }
        catch (Exception ex)
        {
            StatusFooterText.Text = "Region Re-OCR failed: " + ex.Message;
            System.Windows.MessageBox.Show(this, ex.Message, "Region Re-OCR Error", MessageBoxButton.OK, MessageBoxImage.Error);
        }
        finally
        {
            SetBusy(false);
        }
    }

    private int ActiveOriginalTransformDeg(int activePage) =>
        IsShowingPreprocessedPage(activePage) ? 0 : GetPagePreprocessOrientation(activePage);

    private static (double X1, double Y1, double X2, double Y2) TransformP2ToDisplay(double x1, double y1, double x2, double y2, int prepDeg)
    {
        // Inverse of preprocess.py rotation (90: 90°CCW, 180: 180°, 270: 90°CW) so p2 zone boxes align on Original view
        return prepDeg switch
        {
            90 => (1.0 - y2, x1, 1.0 - y1, x2),
            180 => (1.0 - x2, 1.0 - y2, 1.0 - x1, 1.0 - y1),
            270 => (y1, 1.0 - x2, y2, 1.0 - x1),
            _ => (x1, y1, x2, y2)
        };
    }

    private static (double X1, double Y1, double X2, double Y2) TransformDisplayToP2(double x1, double y1, double x2, double y2, int prepDeg)
    {
        return prepDeg switch
        {
            90 => (y1, 1.0 - x2, y2, 1.0 - x1),
            180 => (1.0 - x2, 1.0 - y2, 1.0 - x1, 1.0 - y1),
            270 => (1.0 - y2, x1, 1.0 - y1, x2),
            _ => (x1, y1, x2, y2)
        };
    }

    private void RenderAgentOverlays()
    {
        if (AgentOverlayCanvas is null || ShowAgentBoxesCheck is null) return;
        AgentOverlayCanvas.Children.Clear();
        if (ShowAgentBoxesCheck.IsChecked != true || PreviewImage?.Source is null)
            return;

        var w = AgentOverlayCanvas.ActualWidth > 4 ? AgentOverlayCanvas.ActualWidth : PreviewImage.ActualWidth;
        var h = AgentOverlayCanvas.ActualHeight > 4 ? AgentOverlayCanvas.ActualHeight : PreviewImage.ActualHeight;
        if (w <= 4 || h <= 4) return;

        var activePage = Math.Max(0, InputSelector?.SelectedIndex ?? 0);
        var displayPrepDeg = ActiveOriginalTransformDeg(activePage);
        var selectedOnly = SelectedOnlyBoxCheck?.IsChecked == true;
        var hasActivePageBox = _currentResult.AgentRegions.Any(r => r.HasRegion && r.PageIndex == activePage);
        var visibleBoxes = _currentResult.AgentRegions
            .Where(b => b.HasRegion && (b.X2 - b.X1) > 0.005 && (b.Y2 - b.Y1) > 0.005)
            .Where(b => !hasActivePageBox || b.PageIndex == activePage)
            .Where(b => !selectedOnly || b.AgentName.Equals(_selectedAgentName, StringComparison.OrdinalIgnoreCase))
            .OrderBy(b => b.AgentName.Equals(_selectedAgentName, StringComparison.OrdinalIgnoreCase) ? 1 : 0)
            .ThenByDescending(b => Math.Max(0.0, (b.X2 - b.X1) * (b.Y2 - b.Y1)))
            .ToList();

        var rotAngle = ImageRotateTransform?.Angle ?? 0.0;
        var placedPills = new List<Rect>();
        var countByAgent = visibleBoxes
            .GroupBy(b => b.AgentName, StringComparer.OrdinalIgnoreCase)
            .ToDictionary(g => g.Key, g => g.Count(), StringComparer.OrdinalIgnoreCase);
        var seenIdxByAgent = new Dictionary<string, int>(StringComparer.OrdinalIgnoreCase);
        foreach (var box in visibleBoxes)
        {
            var curIdx = seenIdxByAgent.TryGetValue(box.AgentName, out var prevI) ? prevI + 1 : 1;
            seenIdxByAgent[box.AgentName] = curIdx;
            var isSel = !string.IsNullOrWhiteSpace(_selectedRegionId) && !string.IsNullOrWhiteSpace(box.RegionId)
                ? box.RegionId.Equals(_selectedRegionId, StringComparison.OrdinalIgnoreCase)
                : box.AgentName.Equals(_selectedAgentName, StringComparison.OrdinalIgnoreCase);
            var (dx1, dy1, dx2, dy2) = TransformP2ToDisplay(box.X1, box.Y1, box.X2, box.Y2, displayPrepDeg);
            var rx1 = Math.Clamp(dx1, 0.0, 0.99) * w;
            var ry1 = Math.Clamp(dy1, 0.0, 0.99) * h;
            var rx2 = Math.Clamp(dx2, 0.01, 1.0) * w;
            var ry2 = Math.Clamp(dy2, 0.01, 1.0) * h;
            var rw = Math.Max(12.0, rx2 - rx1);
            var rh = Math.Max(12.0, ry2 - ry1);

            var strokeColor = isSel
                ? MediaColor.FromRgb(37, 99, 235)
                : box.IsModified
                    ? MediaColor.FromRgb(217, 119, 6)
                    : !box.Passed
                        ? MediaColor.FromRgb(220, 38, 38)
                        : box.AgentName.Equals("round_off", StringComparison.OrdinalIgnoreCase)
                            ? MediaColor.FromRgb(13, 148, 136)
                            : MediaColor.FromRgb(22, 163, 74);
            var fillAlpha = (byte)(isSel ? 28 : 12);

            var rect = new WpfShape.Rectangle
            {
                Width = rw,
                Height = rh,
                Stroke = new SolidColorBrush(strokeColor),
                StrokeThickness = isSel ? 2.6 : 1.5,
                Fill = new SolidColorBrush(MediaColor.FromArgb(fillAlpha, strokeColor.R, strokeColor.G, strokeColor.B)),
                Tag = box,
                Cursor = Cursors.SizeAll
            };
            Canvas.SetLeft(rect, rx1);
            Canvas.SetTop(rect, ry1);
            AgentOverlayCanvas.Children.Add(rect);

            var pillLabel = countByAgent.GetValueOrDefault(box.AgentName, 1) > 1
                ? $"{box.AgentName} #{curIdx}"
                : box.AgentName;
            var pill = new Border
            {
                Background = new SolidColorBrush(strokeColor),
                CornerRadius = new CornerRadius(3),
                Padding = new Thickness(4, 1, 4, 1),
                IsHitTestVisible = true,
                Cursor = Cursors.Hand,
                Tag = box,
                LayoutTransform = Math.Abs(rotAngle) > 0.1 ? new RotateTransform(-rotAngle) : Transform.Identity,
                Child = new TextBlock
                {
                    Text = pillLabel,
                    Foreground = Brushes.White,
                    FontSize = 9.5,
                    FontWeight = FontWeights.SemiBold,
                    IsHitTestVisible = false
                }
            };
            var rotNorm = (((int)Math.Round(rotAngle)) % 360 + 360) % 360;
            var textLenW = Math.Max(46.0, pillLabel.Length * 6.2 + 12.0);
            var pillW = (rotNorm == 90 || rotNorm == 270) ? 16.0 : textLenW;
            var pillH = (rotNorm == 90 || rotNorm == 270) ? textLenW : 16.0;
            double pl, pt;
            if (rotNorm == 270)
            {
                pl = Math.Min(Math.Max(0, w - pillW), Math.Max(0, rx2));
                pt = Math.Clamp(ry1 + 2, 0, Math.Max(0, h - pillH));
            }
            else if (rotNorm == 90)
            {
                pl = Math.Max(0, rx1 - pillW);
                pt = Math.Clamp(ry2 - pillH, 0, Math.Max(0, h - pillH));
            }
            else if (rotNorm == 180)
            {
                pl = Math.Clamp(rx2 - pillW, 0, Math.Max(0, w - pillW));
                pt = Math.Clamp(ry2 + 1, 0, Math.Max(0, h - pillH));
            }
            else
            {
                pl = Math.Clamp(rx1 + 2, 0, Math.Max(0, w - pillW));
                pt = Math.Max(0, ry1 - pillH);
            }
            for (var attempt = 0; attempt < 12; attempt++)
            {
                var cand = new Rect(pl, pt, pillW, pillH);
                var hits = false;
                foreach (var ex in placedPills)
                {
                    if (ex.IntersectsWith(cand)) { hits = true; break; }
                }
                if (!hits) break;
                if (rotNorm == 90 || rotNorm == 270)
                    pt = Math.Clamp(pt + (attempt % 2 == 0 ? 18 : -18), 0, Math.Max(0, h - pillH));
                else
                    pt = Math.Clamp(pt + 17, 0, Math.Max(0, h - pillH));
                if (attempt % 4 == 3)
                    pl = Math.Clamp(pl + (rotNorm == 180 ? -pillW * 0.55 : pillW * 0.55), 0, Math.Max(0, w - pillW));
            }
            placedPills.Add(new Rect(pl, pt, pillW, pillH));
            Canvas.SetLeft(pill, pl);
            Canvas.SetTop(pill, pt);
            AgentOverlayCanvas.Children.Add(pill);

            if (isSel)
            {
                void AddHandle(double hx, double hy, OverlayDragMode mode, Cursor cur)
                {
                    var handle = new WpfShape.Rectangle
                    {
                        Width = 9,
                        Height = 9,
                        Fill = Brushes.White,
                        Stroke = new SolidColorBrush(strokeColor),
                        StrokeThickness = 1.5,
                        Cursor = cur,
                        Tag = (box, mode)
                    };
                    Canvas.SetLeft(handle, hx - 4.5);
                    Canvas.SetTop(handle, hy - 4.5);
                    AgentOverlayCanvas.Children.Add(handle);
                }
                AddHandle(rx1, ry1, OverlayDragMode.ResizeTL, Cursors.SizeNWSE);
                AddHandle(rx1 + rw, ry1, OverlayDragMode.ResizeTR, Cursors.SizeNESW);
                AddHandle(rx1, ry1 + rh, OverlayDragMode.ResizeBL, Cursors.SizeNESW);
                AddHandle(rx1 + rw, ry1 + rh, OverlayDragMode.ResizeBR, Cursors.SizeNWSE);
            }
        }
    }

    private void AgentOverlayCanvas_MouseDown(object sender, MouseButtonEventArgs e)
    {
        if (ShowAgentBoxesCheck.IsChecked != true || PreviewImage?.Source is null) return;
        _dragStartPt = e.GetPosition(AgentOverlayCanvas);

        if (DrawAgentBoxBtn.IsChecked == true || AddExtraBoxBtn?.IsChecked == true)
        {
            var drawExtra = AddExtraBoxBtn?.IsChecked == true;
            var existingSel = GetSelectedAgentBox();
            AgentRegionBox? targetBox = existingSel;
            if (drawExtra && existingSel is not null && existingSel.HasRegion)
            {
                SnapshotPrimaryDiscountBoxIfMissing(existingSel);
                var peers = _currentResult.AgentRegions
                    .Where(b => b.AgentName.Equals(existingSel.AgentName, StringComparison.OrdinalIgnoreCase))
                    .ToList();
                var maxNum = peers.Count;
                foreach (var p in peers)
                {
                    var hIdx = p.RegionId?.LastIndexOf('#') ?? -1;
                    if (hIdx >= 0 && int.TryParse(p.RegionId![(hIdx + 1)..], NumberStyles.Integer, CultureInfo.InvariantCulture, out var parsedNum) && parsedNum > maxNum)
                        maxNum = parsedNum;
                }
                var nextNum = maxNum + 1;
                var baseDisp = existingSel.DisplayName;
                if (existingSel.AgentName.Equals("discount_charges", StringComparison.OrdinalIgnoreCase) &&
                    baseDisp.Contains("Round Off", StringComparison.OrdinalIgnoreCase))
                    baseDisp = "Discounts & Scheme";
                var hashIdx = baseDisp.IndexOf('#', StringComparison.Ordinal);
                if (hashIdx > 0) baseDisp = baseDisp[..hashIdx].Trim();
                targetBox = new AgentRegionBox
                {
                    RegionId = $"{existingSel.AgentName}#{nextNum}",
                    AgentName = existingSel.AgentName,
                    DisplayName = $"{baseDisp} #{nextNum}",
                    DetectedOrientationDeg = existingSel.DetectedOrientationDeg,
                    Passed = true,
                    SourceEngine = "User Region Re-OCR",
                    ExtractedBy = "User Region Re-OCR",
                    SubAgent = existingSel.SubAgent,
                    ChildAgent = existingSel.ChildAgent,
                };
            }
            if (targetBox is not null)
            {
                var isNewBox = !_currentResult.AgentRegions.Contains(targetBox);
                _pendingDragUndo = new AgentBoxUndoSnapshot(
                    targetBox, targetBox.PageIndex, targetBox.X1, targetBox.Y1, targetBox.X2, targetBox.Y2,
                    targetBox.HasRegion, targetBox.IsUserDrawn, targetBox.IsModified,
                    WasAddedNew: isNewBox, WasRemovedPeer: false, RemovedIndex: -1);
                _dragBox = targetBox;
                _dragMode = OverlayDragMode.DrawNew;
                _rubberBandRect = new WpfShape.Rectangle
                {
                    Stroke = new SolidColorBrush(MediaColor.FromRgb(37, 99, 235)),
                    StrokeThickness = 2,
                    StrokeDashArray = [4, 2],
                    Fill = new SolidColorBrush(MediaColor.FromArgb(40, 37, 99, 235))
                };
                Canvas.SetLeft(_rubberBandRect, _dragStartPt.X);
                Canvas.SetTop(_rubberBandRect, _dragStartPt.Y);
                AgentOverlayCanvas.Children.Add(_rubberBandRect);
                AgentOverlayCanvas.CaptureMouse();
                e.Handled = true;
                return;
            }
        }

        if (e.OriginalSource is FrameworkElement fe && fe.Tag is AgentRegionBox pillBox)
        {
            SelectAgentFromOverlay(pillBox);
            e.Handled = true;
            return;
        }

        if (e.OriginalSource is WpfShape.Rectangle hitRect)
        {
            if (hitRect.Tag is ValueTuple<AgentRegionBox, OverlayDragMode> handleInfo)
            {
                _dragBox = handleInfo.Item1;
                _dragMode = handleInfo.Item2;
                _pendingDragUndo = new AgentBoxUndoSnapshot(
                    _dragBox, _dragBox.PageIndex, _dragBox.X1, _dragBox.Y1, _dragBox.X2, _dragBox.Y2,
                    _dragBox.HasRegion, _dragBox.IsUserDrawn, _dragBox.IsModified,
                    WasAddedNew: false, WasRemovedPeer: false, RemovedIndex: -1);
                SelectAgentFromOverlay(_dragBox);
                var activePg = Math.Max(0, InputSelector?.SelectedIndex ?? 0);
                (_origX1, _origY1, _origX2, _origY2) = TransformP2ToDisplay(_dragBox.X1, _dragBox.Y1, _dragBox.X2, _dragBox.Y2, ActiveOriginalTransformDeg(activePg));
                AgentOverlayCanvas.CaptureMouse();
                e.Handled = true;
            }
            else if (hitRect.Tag is AgentRegionBox clickedBox)
            {
                _dragBox = clickedBox;
                _dragMode = OverlayDragMode.MoveBox;
                _pendingDragUndo = new AgentBoxUndoSnapshot(
                    clickedBox, clickedBox.PageIndex, clickedBox.X1, clickedBox.Y1, clickedBox.X2, clickedBox.Y2,
                    clickedBox.HasRegion, clickedBox.IsUserDrawn, clickedBox.IsModified,
                    WasAddedNew: false, WasRemovedPeer: false, RemovedIndex: -1);
                SelectAgentFromOverlay(clickedBox);
                var activePg = Math.Max(0, InputSelector?.SelectedIndex ?? 0);
                (_origX1, _origY1, _origX2, _origY2) = TransformP2ToDisplay(clickedBox.X1, clickedBox.Y1, clickedBox.X2, clickedBox.Y2, ActiveOriginalTransformDeg(activePg));
                AgentOverlayCanvas.CaptureMouse();
                e.Handled = true;
            }
        }
    }

    private void SelectAgentFromOverlay(AgentRegionBox box)
    {
        _selectedAgentName = box.AgentName;
        _selectedRegionId = box.RegionId;
        if (MainRightTabs is not null && AgentModeTab is not null)
            MainRightTabs.SelectedItem = AgentModeTab;
        RefreshAgentListAndSelection();
    }

    private void AgentOverlayCanvas_MouseMove(object sender, MouseEventArgs e)
    {
        if (_dragMode == OverlayDragMode.None || _dragBox is null || e.LeftButton != MouseButtonState.Pressed)
            return;

        var w = Math.Max(1.0, AgentOverlayCanvas.ActualWidth);
        var h = Math.Max(1.0, AgentOverlayCanvas.ActualHeight);
        var cur = e.GetPosition(AgentOverlayCanvas);

        if (_dragMode == OverlayDragMode.DrawNew && _rubberBandRect is not null)
        {
            var x = Math.Clamp(Math.Min(_dragStartPt.X, cur.X), 0, w);
            var y = Math.Clamp(Math.Min(_dragStartPt.Y, cur.Y), 0, h);
            var x2 = Math.Clamp(Math.Max(_dragStartPt.X, cur.X), 0, w);
            var y2 = Math.Clamp(Math.Max(_dragStartPt.Y, cur.Y), 0, h);
            Canvas.SetLeft(_rubberBandRect, x);
            Canvas.SetTop(_rubberBandRect, y);
            _rubberBandRect.Width = Math.Max(4, x2 - x);
            _rubberBandRect.Height = Math.Max(4, y2 - y);
            return;
        }

        var dx = (cur.X - _dragStartPt.X) / w;
        var dy = (cur.Y - _dragStartPt.Y) / h;
        const double minSpan = 0.025;
        var activePgMove = Math.Max(0, InputSelector?.SelectedIndex ?? 0);
        var prepDegMove = ActiveOriginalTransformDeg(activePgMove);
        double dispX1 = _origX1, dispY1 = _origY1, dispX2 = _origX2, dispY2 = _origY2;

        if (_dragMode == OverlayDragMode.MoveBox)
        {
            var bw = _origX2 - _origX1;
            var bh = _origY2 - _origY1;
            dispX1 = Math.Clamp(_origX1 + dx, 0.0, 1.0 - bw);
            dispY1 = Math.Clamp(_origY1 + dy, 0.0, 1.0 - bh);
            dispX2 = dispX1 + bw;
            dispY2 = dispY1 + bh;
        }
        else if (_dragMode == OverlayDragMode.ResizeTL)
        {
            dispX1 = Math.Clamp(_origX1 + dx, 0.0, _origX2 - minSpan);
            dispY1 = Math.Clamp(_origY1 + dy, 0.0, _origY2 - minSpan);
        }
        else if (_dragMode == OverlayDragMode.ResizeTR)
        {
            dispX2 = Math.Clamp(_origX2 + dx, _origX1 + minSpan, 1.0);
            dispY1 = Math.Clamp(_origY1 + dy, 0.0, _origY2 - minSpan);
        }
        else if (_dragMode == OverlayDragMode.ResizeBL)
        {
            dispX1 = Math.Clamp(_origX1 + dx, 0.0, _origX2 - minSpan);
            dispY2 = Math.Clamp(_origY2 + dy, _origY1 + minSpan, 1.0);
        }
        else if (_dragMode == OverlayDragMode.ResizeBR)
        {
            dispX2 = Math.Clamp(_origX2 + dx, _origX1 + minSpan, 1.0);
            dispY2 = Math.Clamp(_origY2 + dy, _origY1 + minSpan, 1.0);
        }
        (_dragBox.X1, _dragBox.Y1, _dragBox.X2, _dragBox.Y2) = TransformDisplayToP2(dispX1, dispY1, dispX2, dispY2, prepDegMove);

        if (Math.Abs(cur.X - _dragStartPt.X) > 3 || Math.Abs(cur.Y - _dragStartPt.Y) > 3)
            _dragBox.IsModified = true;
        RenderAgentOverlays();
    }

    private void AgentOverlayCanvas_MouseUp(object sender, MouseButtonEventArgs e)
    {
        if (_dragMode == OverlayDragMode.None) return;
        AgentOverlayCanvas.ReleaseMouseCapture();

        var w = Math.Max(1.0, AgentOverlayCanvas.ActualWidth);
        var h = Math.Max(1.0, AgentOverlayCanvas.ActualHeight);
        var cur = e.GetPosition(AgentOverlayCanvas);

        if (_dragMode == OverlayDragMode.DrawNew && _dragBox is not null)
        {
            if (_rubberBandRect is not null)
            {
                AgentOverlayCanvas.Children.Remove(_rubberBandRect);
                _rubberBandRect = null;
            }
            var x1 = Math.Clamp(Math.Min(_dragStartPt.X, cur.X) / w, 0.0, 0.98);
            var y1 = Math.Clamp(Math.Min(_dragStartPt.Y, cur.Y) / h, 0.0, 0.98);
            var x2 = Math.Clamp(Math.Max(_dragStartPt.X, cur.X) / w, x1 + 0.03, 1.0);
            var y2 = Math.Clamp(Math.Max(_dragStartPt.Y, cur.Y) / h, y1 + 0.03, 1.0);
            if (string.IsNullOrWhiteSpace(_dragBox.RegionId))
                _dragBox.RegionId = $"{_dragBox.AgentName}#1";
            var drawnPg = Math.Max(0, InputSelector?.SelectedIndex ?? 0);
            _dragBox.PageIndex = drawnPg;
            (_dragBox.X1, _dragBox.Y1, _dragBox.X2, _dragBox.Y2) = TransformDisplayToP2(x1, y1, x2, y2, ActiveOriginalTransformDeg(drawnPg));
            _dragBox.HasRegion = true;
            _dragBox.IsUserDrawn = true;
            _dragBox.IsModified = true;
            if (!_currentResult.AgentRegions.Contains(_dragBox))
            {
                var insertAfter = _currentResult.AgentRegions.FindLastIndex(b => b.AgentName.Equals(_dragBox.AgentName, StringComparison.OrdinalIgnoreCase));
                if (insertAfter >= 0 && insertAfter + 1 < _currentResult.AgentRegions.Count)
                    _currentResult.AgentRegions.Insert(insertAfter + 1, _dragBox);
                else
                    _currentResult.AgentRegions.Add(_dragBox);
            }
            _selectedAgentName = _dragBox.AgentName;
            _selectedRegionId = _dragBox.RegionId;
            _drawAsExtraBox = false;
            _suppressAgentEvents = true;
            try
            {
                DrawAgentBoxBtn.IsChecked = false;
                if (AddExtraBoxBtn is not null) AddExtraBoxBtn.IsChecked = false;
            }
            finally { _suppressAgentEvents = false; }
            AgentOverlayCanvas.Cursor = Cursors.Arrow;
            if (_pendingDragUndo is not null)
            {
                PushAgentBoxUndo(_pendingDragUndo);
                _pendingDragUndo = null;
            }
            StatusFooterText.Text = $"Marked box ({_dragBox.DisplayName}) for {FormatShortAgentTarget(_dragBox.AgentName)}. Click 'Re-OCR This Region' to extract (nothing saved to memory until Confirmed).";
        }
        else if (_pendingDragUndo is not null && _dragBox is not null)
        {
            var moved = Math.Abs(_dragBox.X1 - _pendingDragUndo.X1) > 0.001 ||
                        Math.Abs(_dragBox.Y1 - _pendingDragUndo.Y1) > 0.001 ||
                        Math.Abs(_dragBox.X2 - _pendingDragUndo.X2) > 0.001 ||
                        Math.Abs(_dragBox.Y2 - _pendingDragUndo.Y2) > 0.001;
            if (moved)
                PushAgentBoxUndo(_pendingDragUndo);
            _pendingDragUndo = null;
        }
        else
        {
            _pendingDragUndo = null;
        }

        _dragMode = OverlayDragMode.None;
        _dragBox = null;
        RefreshAgentListAndSelection();
        RenderAgentOverlays();
    }
}
