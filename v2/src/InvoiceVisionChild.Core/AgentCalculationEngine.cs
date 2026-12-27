using System.Globalization;
using System.Text;
using InvoiceVisionChild.Contracts;

namespace InvoiceVisionChild.Core;

/// <summary>
/// Deterministic per-agent formula inspector and user-override recalculation engine.
/// Keeps original OCR base amounts immutable so Exclusive/Inclusive toggles, GST% changes
/// (including explicit 0% lock), and row merges/classifications recompute without compounding drift.
/// </summary>
public static class AgentCalculationEngine
{
    private static string CanonicalAgentKey(string? agentName) =>
        (agentName ?? string.Empty).Trim().ToLowerInvariant() switch
        {
            "buyer_direction" or "buyer_identity" => "buyer_direction",
            "line_items" or "item_table" => "line_items",
            "discount_charges" or "discount_roundoff" => "discount_charges",
            "round_off" or "roundoff" or "rounding" => "round_off",
            "totals_words" or "footer_grand_total" => "totals_words",
            "qr_authority" or "qr_cross_check" or "einvoice_irn" or "einvoice_details" or "einvoice" => "qr_authority",
            var other => other
        };

    private static readonly (string Name, string DisplayName)[] DefaultAgents =
    [
        ("supplier_identity", "Supplier Identity (GSTIN, PAN, Address)"),
        ("buyer_direction", "Buyer & Direction (Bill-To GSTIN & Address)"),
        ("invoice_header", "Invoice Header (No, Date, POS)"),
        ("line_items", "Item Table & Row Structure"),
        ("hsn_classification", "HSN / SAC & GST % Rate"),
        ("tax_summary_slab", "Tax Summary & GST Slabs"),
        ("discount_charges", "Discounts & Scheme"),
        ("round_off", "Round Off"),
        ("totals_words", "Grand Total & Amount in Words"),
        ("qr_authority", "e-Invoice (IRN / Ack / QR)"),
    ];

    public static void BuildOrRefreshAgentViews(InvoiceExtractionResult result)
    {
        ArgumentNullException.ThrowIfNull(result);

        var existingByName = result.AgentRegions
            .Where(r => !string.IsNullOrWhiteSpace(r.AgentName))
            .GroupBy(r => CanonicalAgentKey(r.AgentName), StringComparer.OrdinalIgnoreCase)
            .ToDictionary(g => g.Key, g => g.ToList(), StringComparer.OrdinalIgnoreCase);

        // Migrate legacy combined v2.10.8 "Discounts & Round Off" box -> round_off when no discount exists
        if (existingByName.TryGetValue("discount_charges", out var legacyDiscList) &&
            legacyDiscList.Count == 1 &&
            legacyDiscList[0].HasRegion &&
            result.DiscountTotal == 0m &&
            result.InvoiceDiscount == 0m &&
            Math.Abs(result.RoundOff) > 0m &&
            (!existingByName.TryGetValue("round_off", out var existingRoList) || existingRoList.All(r => !r.HasRegion)))
        {
            var legacyDisc = legacyDiscList[0];
            var hasRoMarker = legacyDisc.DisplayName.Contains("Round Off", StringComparison.OrdinalIgnoreCase) ||
                (legacyDisc.Properties is not null &&
                 legacyDisc.Properties.TryGetValue("roundOff", out var roProp) &&
                 decimal.TryParse(roProp, NumberStyles.Any, CultureInfo.InvariantCulture, out var roPropDec) &&
                 Math.Abs(roPropDec) > 0m);
            if (hasRoMarker)
            {
                var migratedRo = new AgentRegionBox
                {
                    RegionId = "round_off#1",
                    AgentName = "round_off",
                    DisplayName = "Round Off",
                    PageIndex = legacyDisc.PageIndex,
                    X1 = legacyDisc.X1,
                    Y1 = legacyDisc.Y1,
                    X2 = legacyDisc.X2,
                    Y2 = legacyDisc.Y2,
                    HasRegion = true,
                    IsUserDrawn = legacyDisc.IsUserDrawn,
                    DetectedOrientationDeg = legacyDisc.DetectedOrientationDeg,
                    SourceEngine = legacyDisc.SourceEngine,
                    ExtractedBy = legacyDisc.ExtractedBy,
                    SubAgent = "round_off (Category Sub-Agent)",
                    ChildAgent = "audit_round_off",
                    ProvenanceChain = legacyDisc.ProvenanceChain,
                    IsModified = legacyDisc.IsModified,
                    UserHint = legacyDisc.UserHint,
                    Properties = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
                };
                if (legacyDisc.Properties is not null &&
                    legacyDisc.Properties.TryGetValue("zoneMethod", out var zm) &&
                    !string.IsNullOrWhiteSpace(zm))
                {
                    migratedRo.Properties["zoneMethod"] = zm;
                }
                existingByName["round_off"] = [migratedRo];

                legacyDisc.DisplayName = "Discounts & Scheme";
                legacyDisc.HasRegion = false;
                legacyDisc.IsUserDrawn = false;
                legacyDisc.IsModified = false;
                legacyDisc.X1 = 0.0;
                legacyDisc.Y1 = 0.0;
                legacyDisc.X2 = 0.0;
                legacyDisc.Y2 = 0.0;
            }
        }

        var ordered = new List<AgentRegionBox>(DefaultAgents.Length + 4);
        foreach (var (name, displayName) in DefaultAgents)
        {
            if (!existingByName.TryGetValue(name, out var boxesForAgent) || boxesForAgent.Count == 0)
            {
                var blankBox = new AgentRegionBox
                {
                    RegionId = $"{name}#1",
                    AgentName = name,
                    DisplayName = displayName,
                    PageIndex = 0,
                    HasRegion = false,
                    IsUserDrawn = false,
                    X1 = 0.0,
                    Y1 = 0.0,
                    X2 = 0.0,
                    Y2 = 0.0,
                    SourceEngine = string.IsNullOrWhiteSpace(result.EngineUsed) ? "Auto" : result.EngineUsed,
                };
                blankBox.Properties ??= new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
                PopulateAgentDetails(result, blankBox);
                ordered.Add(blankBox);
            }
            else
            {
                for (var bi = 0; bi < boxesForAgent.Count; bi++)
                {
                    var box = boxesForAgent[bi];
                    box.AgentName = name;
                    if (string.IsNullOrWhiteSpace(box.RegionId))
                        box.RegionId = $"{name}#{bi + 1}";
                    var baseDisp = string.IsNullOrWhiteSpace(box.DisplayName) ? displayName : box.DisplayName;
                    if (name == "discount_charges" && baseDisp.Contains("Round Off", StringComparison.OrdinalIgnoreCase))
                        baseDisp = displayName;
                    else if (name == "round_off" && baseDisp.Contains("Discount", StringComparison.OrdinalIgnoreCase))
                        baseDisp = displayName;
                    if (boxesForAgent.Count > 1 && !baseDisp.Contains('#', StringComparison.Ordinal))
                        baseDisp = $"{baseDisp} #{bi + 1}";
                    box.DisplayName = baseDisp;
                    box.Properties ??= new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
                    PopulateAgentDetails(result, box);
                    ordered.Add(box);
                }
            }
        }

        // Preserve any non-standard agent boxes if present
        foreach (var extra in result.AgentRegions)
        {
            var ck = CanonicalAgentKey(extra.AgentName);
            if (!string.IsNullOrWhiteSpace(ck) &&
                !ordered.Any(o => CanonicalAgentKey(o.AgentName).Equals(ck, StringComparison.OrdinalIgnoreCase)))
            {
                ordered.Add(extra);
            }
        }

        result.AgentRegions = ordered;
    }

    public static void RecalculateFromOcrBase(
        InvoiceExtractionResult result,
        string? newTaxBasis = null,
        bool syncRoundOff = false)
    {
        ArgumentNullException.ThrowIfNull(result);

        if (!string.IsNullOrWhiteSpace(newTaxBasis))
        {
            result.TaxBasis = newTaxBasis.Trim().Equals("Inclusive", StringComparison.OrdinalIgnoreCase)
                ? "Inclusive"
                : "Exclusive";
        }
        else if (string.IsNullOrWhiteSpace(result.TaxBasis))
        {
            result.TaxBasis = "Exclusive";
        }

        var isInclusive = result.TaxBasis.Equals("Inclusive", StringComparison.OrdinalIgnoreCase);
        var isInterstate = IsInterstateTransaction(result);
        var dMode = result.DiscountMode.Trim().Equals("PostTax", StringComparison.OrdinalIgnoreCase)
            ? "PostTax"
            : "PreTax";
        result.DiscountMode = dMode;
        var invDiscount = Math.Abs(result.InvoiceDiscount);
        var postTaxDed = dMode == "PostTax"
            ? Math.Max(Math.Abs(result.PostTaxDiscountTotal), invDiscount)
            : Math.Abs(result.PostTaxDiscountTotal);
        if (dMode == "PostTax" && result.PostTaxDiscountTotal <= 0m && invDiscount > 0m)
            result.PostTaxDiscountTotal = Round2(invDiscount);

        foreach (var row in result.Rows)
        {
            var kind = NormalizeRowKind(row.RowKind);
            row.RowKind = kind;

            if (kind == "IgnoredSummary" || kind == "FreeZeroValue")
            {
                if (row.OcrBaseAmount <= 0m)
                {
                    var fallback = row.Taxable > 0m ? row.Taxable : row.LineTotal;
                    if (fallback > 0m) row.OcrBaseAmount = fallback;
                }
                row.Taxable = 0m;
                row.Cgst = 0m;
                row.Sgst = 0m;
                row.Igst = 0m;
                row.Cess = 0m;
                row.LineTotal = 0m;
                continue;
            }

            if (row.OcrBaseAmount <= 0m)
            {
                var inferredBase = isInclusive
                    ? (row.LineTotal > 0m ? row.LineTotal : row.Taxable)
                    : (row.Taxable > 0m
                        ? (invDiscount > 0m ? Round2(row.Taxable + row.Discount) : row.Taxable)
                        : (row.Quantity > 0m && row.Rate > 0m
                            ? Round2(row.Quantity * row.Rate - (invDiscount > 0m ? 0m : row.Discount))
                            : row.LineTotal));
                if (inferredBase > 0m) row.OcrBaseAmount = inferredBase;
            }
        }

        // Pro-rata map InvoiceDiscount across active Item rows when DiscountMode is PreTax (or clear row discounts under PostTax)
        var discountAlloc = new Dictionary<InvoiceLineItem, decimal>();
        if (invDiscount > 0m)
        {
            var discTargets = result.Rows
                .Where(r => (r.RowKind == "Item" || r.RowKind == "AccountingSlabSummary") && r.OcrBaseAmount > 0m)
                .ToList();
            if (dMode == "PreTax" && discTargets.Count > 0)
            {
                var existingRowDiscSum = Round2(discTargets.Sum(r => Math.Max(0m, r.Discount)));
                var hasDistinctPerRowDisc = existingRowDiscSum > 0m && Math.Abs(existingRowDiscSum - invDiscount) <= 0.10m;
                if (hasDistinctPerRowDisc)
                {
                    foreach (var r in discTargets)
                        discountAlloc[r] = Math.Max(0m, r.Discount);
                }
                else
                {
                    var sumBase = Round2(discTargets.Sum(r => r.OcrBaseAmount));
                    if (sumBase > invDiscount)
                    {
                        var remD = invDiscount;
                        for (var i = 0; i < discTargets.Count; i++)
                        {
                            var r = discTargets[i];
                            var part = i == discTargets.Count - 1
                                ? Round2(remD)
                                : Round2(invDiscount * r.OcrBaseAmount / sumBase);
                            if (i < discTargets.Count - 1) remD = Round2(remD - part);
                            r.Discount = part;
                            discountAlloc[r] = part;
                        }
                    }
                }
            }
            else if (dMode == "PostTax")
            {
                foreach (var r in discTargets)
                    r.Discount = 0m;
            }
        }

        foreach (var row in result.Rows)
        {
            if (row.RowKind is "IgnoredSummary" or "FreeZeroValue")
                continue;

            var rowDisc = discountAlloc.TryGetValue(row, out var allocD) ? allocD : 0m;
            var baseAmt = invDiscount > 0m && dMode == "PreTax"
                ? Math.Max(0m, Round2(row.OcrBaseAmount - rowDisc))
                : row.OcrBaseAmount;
            if (baseAmt <= 0m && row.Taxable == 0m && row.LineTotal == 0m)
                continue;

            if (row.GstRate <= 0m)
            {
                row.GstRate = 0m;
                row.Taxable = baseAmt;
                row.Cgst = 0m;
                row.Sgst = 0m;
                row.Igst = 0m;
                row.LineTotal = Round2(baseAmt + row.Cess);
                continue;
            }

            if (isInclusive)
            {
                var gross = baseAmt > 0m ? baseAmt : row.LineTotal;
                if (isInterstate)
                {
                    var taxable = Round2((gross - row.Cess) / (1m + row.GstRate / 100m));
                    var igst = Round2(gross - row.Cess - taxable);
                    row.Taxable = taxable;
                    row.Cgst = 0m;
                    row.Sgst = 0m;
                    row.Igst = igst;
                    row.LineTotal = Round2(taxable + igst + row.Cess);
                }
                else
                {
                    var halfTax = Round2(((gross - row.Cess) * (row.GstRate / 200m)) / (1m + row.GstRate / 100m));
                    var taxable = Round2(gross - row.Cess - (2m * halfTax));
                    row.Taxable = taxable;
                    row.Cgst = halfTax;
                    row.Sgst = halfTax;
                    row.Igst = 0m;
                    row.LineTotal = Round2(taxable + halfTax + halfTax + row.Cess);
                }
            }
            else
            {
                var taxable = baseAmt > 0m ? baseAmt : row.Taxable;
                if (isInterstate)
                {
                    var igst = Round2(taxable * row.GstRate / 100m);
                    row.Taxable = taxable;
                    row.Cgst = 0m;
                    row.Sgst = 0m;
                    row.Igst = igst;
                    row.LineTotal = Round2(taxable + igst + row.Cess);
                }
                else
                {
                    var halfTax = Round2(taxable * row.GstRate / 200m);
                    row.Taxable = taxable;
                    row.Cgst = halfTax;
                    row.Sgst = halfTax;
                    row.Igst = 0m;
                    row.LineTotal = Round2(taxable + halfTax + halfTax + row.Cess);
                }
            }
        }

        var itemRows = result.Rows.Where(r => !NormalizeRowKind(r.RowKind).Equals("IgnoredSummary", StringComparison.OrdinalIgnoreCase)).ToList();
        if (itemRows.Count > 0)
        {
            result.TaxableTotal = Round2(itemRows.Sum(r => r.Taxable));
            result.CgstTotal = Round2(itemRows.Sum(r => r.Cgst));
            result.SgstTotal = Round2(itemRows.Sum(r => r.Sgst));
            result.IgstTotal = Round2(itemRows.Sum(r => r.Igst));
            result.CessTotal = Round2(itemRows.Sum(r => r.Cess));
            decimal nettedBoxSum = 0m;
            foreach (var dBox in result.AgentRegions.Where(b => CanonicalAgentKey(b.AgentName) == "discount_charges" && b.HasRegion))
            {
                if (dBox.Properties is not null &&
                    dBox.Properties.TryGetValue("boxAlreadyNetted", out var bn) &&
                    bn.Equals("true", StringComparison.OrdinalIgnoreCase) &&
                    dBox.Properties.TryGetValue("boxDiscountAmount", out var ba) &&
                    decimal.TryParse(ba, NumberStyles.Any, CultureInfo.InvariantCulture, out var baVal) &&
                    baVal > 0m)
                {
                    nettedBoxSum += baVal;
                }
            }
            var rowDiscSum = Round2(itemRows.Sum(r => r.Discount));
            result.DiscountTotal = dMode == "PostTax"
                ? Round2(postTaxDed + rowDiscSum)
                : Round2(Math.Max(rowDiscSum, nettedBoxSum) + postTaxDed);
            result.GstSlabs = itemRows
                .GroupBy(r => r.GstRate)
                .OrderBy(g => g.Key)
                .Select(g =>
                {
                    var cg = Round2(g.Sum(x => x.Cgst));
                    var sg = Round2(g.Sum(x => x.Sgst));
                    var ig = Round2(g.Sum(x => x.Igst));
                    var cs = Round2(g.Sum(x => x.Cess));
                    return new InvoiceGstSlab
                    {
                        GstRate = g.Key,
                        Taxable = Round2(g.Sum(x => x.Taxable)),
                        Cgst = cg,
                        Sgst = sg,
                        Igst = ig,
                        Cess = cs,
                        CombinedTax = Round2(cg + sg + ig + cs)
                    };
                })
                .ToList();
        }

        if (syncRoundOff && result.InvoiceTotal > 0m)
        {
            var taxSum = result.CgstTotal + result.SgstTotal + result.IgstTotal + result.CessTotal;
            result.RoundOff = Round2(result.InvoiceTotal - (result.TaxableTotal + taxSum + result.OtherCharges - result.CreditNoteTotal - postTaxDed));
        }
        else if (result.InvoiceTotal <= 0m)
        {
            var taxSum = result.CgstTotal + result.SgstTotal + result.IgstTotal + result.CessTotal;
            result.InvoiceTotal = Round2(result.TaxableTotal + taxSum + result.OtherCharges - result.CreditNoteTotal - postTaxDed + result.RoundOff);
        }

        // Clear ONLY stale Python worker math blockers once user recalculation balances the invoice (keep GSTIN/QR/date blockers!)
        var calcGrand = Round2(result.TaxableTotal + result.CgstTotal + result.SgstTotal + result.IgstTotal + result.CessTotal + result.OtherCharges - result.CreditNoteTotal - postTaxDed + result.RoundOff);
        if (result.InvoiceTotal > 0m && Math.Abs(calcGrand - result.InvoiceTotal) <= 1.00m)
        {
            result.WorkerBlockingIssues.RemoveAll(msg =>
                !msg.Contains("GSTIN", StringComparison.OrdinalIgnoreCase) &&
                !msg.Contains("QR", StringComparison.OrdinalIgnoreCase) &&
                !msg.Contains("date", StringComparison.OrdinalIgnoreCase) &&
                !msg.Contains("separate invoice", StringComparison.OrdinalIgnoreCase));
        }

        InvoiceMathVerifier.Verify(result);
        BuildOrRefreshAgentViews(result);
    }

    public static void SetRowGstRate(InvoiceExtractionResult result, int rowIndex, decimal newRate, bool lockRate = true)
    {
        ArgumentNullException.ThrowIfNull(result);
        if (rowIndex < 0 || rowIndex >= result.Rows.Count) return;

        var row = result.Rows[rowIndex];
        row.GstRate = Math.Max(0m, newRate);
        row.LockGstRate = lockRate;
        row.GstRateSource = newRate <= 0m ? "explicit_zero" : "user_override";
        MarkUserOverrideProvenance(result, "hsn_classification");
        RecalculateFromOcrBase(result);
    }

    private static void MarkUserOverrideProvenance(InvoiceExtractionResult result, string agentName)
    {
        var box = result.AgentRegions.FirstOrDefault(b => CanonicalAgentKey(b.AgentName).Equals(agentName, StringComparison.OrdinalIgnoreCase));
        if (box is null) return;
        if (string.IsNullOrWhiteSpace(box.ExtractedBy))
            box.ExtractedBy = string.IsNullOrWhiteSpace(box.SourceEngine) ? "User Override" : box.SourceEngine;
        if (!box.ExtractedBy.Contains("User Override", StringComparison.OrdinalIgnoreCase))
            box.ExtractedBy = $"{box.ExtractedBy} + User Override";
        box.ProvenanceChain = $"Engine: {box.ExtractedBy} -> Sub-Agent: {box.SubAgent} -> Child Audit: {box.ChildAgent}";
    }

    public static bool MergeRows(InvoiceExtractionResult result, IReadOnlyList<int> rowIndices)
    {
        ArgumentNullException.ThrowIfNull(result);
        if (rowIndices is null || rowIndices.Count < 2) return false;

        var valid = rowIndices
            .Where(i => i >= 0 && i < result.Rows.Count)
            .Distinct()
            .OrderBy(i => i)
            .ToList();
        if (valid.Count < 2) return false;

        var primary = result.Rows[valid[0]];
        var mergedDesc = new List<string>();
        foreach (var idx in valid)
        {
            var d = (result.Rows[idx].Description ?? string.Empty).Trim();
            if (!string.IsNullOrWhiteSpace(d)) mergedDesc.Add(d);
        }

        primary.Description = string.Join(" ", mergedDesc).Trim();
        if (string.IsNullOrWhiteSpace(primary.HsnSac))
            primary.HsnSac = valid.Select(i => result.Rows[i].HsnSac?.Trim() ?? string.Empty).FirstOrDefault(s => s.Length > 0) ?? string.Empty;
        if (string.IsNullOrWhiteSpace(primary.Unit))
            primary.Unit = valid.Select(i => result.Rows[i].Unit?.Trim() ?? string.Empty).FirstOrDefault(s => s.Length > 0) ?? string.Empty;

        decimal sumQty = 0m, sumDisc = 0m, sumTaxable = 0m, sumBase = 0m, sumCgst = 0m, sumSgst = 0m, sumIgst = 0m, sumCess = 0m, sumLine = 0m;
        decimal bestRate = primary.Rate;
        decimal bestGstRate = primary.GstRate;
        var anyLocked = primary.LockGstRate;
        var anyExplicitZero = string.Equals(primary.GstRateSource, "explicit_zero", StringComparison.OrdinalIgnoreCase);

        foreach (var idx in valid)
        {
            var r = result.Rows[idx];
            sumQty += r.Quantity;
            sumDisc += r.Discount;
            sumTaxable += r.Taxable;
            sumBase += r.OcrBaseAmount > 0m ? r.OcrBaseAmount : (result.TaxBasis.Equals("Inclusive", StringComparison.OrdinalIgnoreCase) ? r.LineTotal : r.Taxable);
            sumCgst += r.Cgst;
            sumSgst += r.Sgst;
            sumIgst += r.Igst;
            sumCess += r.Cess;
            sumLine += r.LineTotal;
            if (bestRate <= 0m && r.Rate > 0m) bestRate = r.Rate;
            if (bestGstRate <= 0m && r.GstRate > 0m && !anyExplicitZero) bestGstRate = r.GstRate;
            anyLocked |= r.LockGstRate;
        }

        primary.Quantity = sumQty;
        primary.Rate = bestRate;
        primary.Discount = Round2(sumDisc);
        primary.Taxable = Round2(sumTaxable);
        primary.OcrBaseAmount = Round2(sumBase);
        primary.GstRate = anyExplicitZero ? 0m : bestGstRate;
        primary.LockGstRate = anyLocked;
        primary.Cgst = Round2(sumCgst);
        primary.Sgst = Round2(sumSgst);
        primary.Igst = Round2(sumIgst);
        primary.Cess = Round2(sumCess);
        primary.LineTotal = Round2(sumLine);
        primary.RowKind = (primary.Taxable == 0m && primary.LineTotal == 0m) ? "FreeZeroValue" : "Item";

        for (var k = valid.Count - 1; k >= 1; k--)
            result.Rows.RemoveAt(valid[k]);

        for (var i = 0; i < result.Rows.Count; i++)
            result.Rows[i].LineNumber = i + 1;

        MarkUserOverrideProvenance(result, "line_items");
        RecalculateFromOcrBase(result);
        return true;
    }

    public static void SetRowKind(InvoiceExtractionResult result, int rowIndex, string rowKind)
    {
        ArgumentNullException.ThrowIfNull(result);
        if (rowIndex < 0 || rowIndex >= result.Rows.Count) return;

        var row = result.Rows[rowIndex];
        var normalized = NormalizeRowKind(rowKind);
        if (normalized == "Item" && row.OcrBaseAmount > 0m && row.Taxable == 0m && row.LineTotal == 0m)
        {
            row.Taxable = row.OcrBaseAmount;
        }
        row.RowKind = normalized;
        MarkUserOverrideProvenance(result, "line_items");
        RecalculateFromOcrBase(result);
    }

    private static string NormalizeRowKind(string? rowKind) =>
        (rowKind ?? string.Empty).Trim() switch
        {
            var s when s.Equals("FreeZeroValue", StringComparison.OrdinalIgnoreCase) => "FreeZeroValue",
            var s when s.Equals("IgnoredSummary", StringComparison.OrdinalIgnoreCase) => "IgnoredSummary",
            var s when s.Equals("AccountingSlabSummary", StringComparison.OrdinalIgnoreCase) => "AccountingSlabSummary",
            _ => "Item"
        };

    private static bool IsInterstateTransaction(InvoiceExtractionResult result)
    {
        if (result.IgstTotal > 0m && result.CgstTotal == 0m && result.SgstTotal == 0m)
            return true;
        var sg = result.Seller.Gstin;
        var bg = result.Buyer.Gstin;
        if (sg.Length >= 2 && bg.Length >= 2 && sg[..2].All(char.IsDigit) && bg[..2].All(char.IsDigit))
            return !sg[..2].Equals(bg[..2], StringComparison.Ordinal);
        return result.Rows.Any(r => r.Igst > 0m && r.Cgst == 0m && r.Sgst == 0m);
    }

    private static decimal Round2(decimal value) => Math.Round(value, 2, MidpointRounding.AwayFromZero);

    private static decimal GetPostTaxDiscount(InvoiceExtractionResult result) =>
        result.PostTaxDiscountTotal > 0m
            ? Math.Abs(result.PostTaxDiscountTotal)
            : (result.DiscountMode.Equals("PostTax", StringComparison.OrdinalIgnoreCase)
                ? Math.Abs(result.InvoiceDiscount)
                : 0m);

    private static readonly string[] PreservedBoxPropertyKeys =
    [
        "zoneMethod",
        "boxDiscountAmount",
        "boxDiscountMode",
        "boxDiscountModeUserSet",
        "boxCreditNoteAmount",
        "boxAlreadyNetted",
        "boxLabels"
    ];

    private static void PopulateAgentDetails(InvoiceExtractionResult result, AgentRegionBox box)
    {
        var inv = CultureInfo.InvariantCulture;
        var preservedProps = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        foreach (var pKey in PreservedBoxPropertyKeys)
        {
            if (box.Properties.TryGetValue(pKey, out var pVal) && pVal is not null)
                preservedProps[pKey] = pVal;
        }
        box.Properties.Clear();
        foreach (var kv in preservedProps)
            box.Properties[kv.Key] = kv.Value;
        switch (CanonicalAgentKey(box.AgentName))
        {
            case "supplier_identity":
                box.Passed = !string.IsNullOrWhiteSpace(result.Seller.Name) && result.Seller.GstinValid;
                box.Summary = $"{result.Seller.Name} | GSTIN: {(string.IsNullOrWhiteSpace(result.Seller.Gstin) ? "missing" : result.Seller.Gstin)}";
                box.IssueText = result.Seller.GstinValid
                    ? (string.IsNullOrWhiteSpace(result.Seller.Address) ? "Address not extracted (optional — enter or Re-OCR box)" : string.Empty)
                    : "Seller GSTIN missing or invalid checksum";
                var sellerPan = string.IsNullOrWhiteSpace(result.Seller.Pan) && result.Seller.Gstin.Length == 15
                    ? result.Seller.Gstin.Substring(2, 10)
                    : result.Seller.Pan;
                if (string.IsNullOrWhiteSpace(result.Seller.Pan) && sellerPan.Length == 10 && GstChecksumValidator.IsValidGstin(result.Seller.Gstin))
                    result.Seller.Pan = sellerPan;
                box.FormulaText = $"Passed -> Name='{result.Seller.Name}' | GSTIN='{result.Seller.Gstin}' (valid={result.Seller.GstinValid}) | PAN='{sellerPan}' | PIN='{result.Seller.Pincode}' | State='{result.Seller.StateName}'\nAddress: {result.Seller.Address}";
                box.Properties["sellerName"] = result.Seller.Name;
                box.Properties["sellerGstin"] = result.Seller.Gstin;
                box.Properties["sellerPan"] = sellerPan;
                box.Properties["sellerAddress"] = result.Seller.Address;
                box.Properties["sellerPincode"] = result.Seller.Pincode;
                box.Properties["sellerState"] = result.Seller.StateName;
                break;

            case "buyer_direction":
                box.Passed = result.Buyer.GstinValid || !string.IsNullOrWhiteSpace(result.Buyer.Name);
                box.Summary = $"{result.Buyer.Name} | GSTIN: {(string.IsNullOrWhiteSpace(result.Buyer.Gstin) ? "missing" : result.Buyer.Gstin)}";
                box.IssueText = result.Buyer.Gstin.Length > 0 && !result.Buyer.GstinValid
                    ? $"Buyer GSTIN '{result.Buyer.Gstin}' checksum invalid"
                    : (result.Buyer.Gstin.Length == 0 ? "Buyer GSTIN not detected" : string.Empty);
                var buyerPan = string.IsNullOrWhiteSpace(result.Buyer.Pan) && result.Buyer.Gstin.Length == 15
                    ? result.Buyer.Gstin.Substring(2, 10)
                    : result.Buyer.Pan;
                if (string.IsNullOrWhiteSpace(result.Buyer.Pan) && buyerPan.Length == 10 && GstChecksumValidator.IsValidGstin(result.Buyer.Gstin))
                    result.Buyer.Pan = buyerPan;
                box.FormulaText = $"Passed -> Name='{result.Buyer.Name}' | GSTIN='{result.Buyer.Gstin}' (valid={result.Buyer.GstinValid}) | PAN='{buyerPan}' | Direction='{result.Direction}' | State='{result.Buyer.StateName}'\nAddress: {result.Buyer.Address}";
                box.Properties["buyerName"] = result.Buyer.Name;
                box.Properties["buyerGstin"] = result.Buyer.Gstin;
                box.Properties["buyerPan"] = buyerPan;
                box.Properties["buyerAddress"] = result.Buyer.Address;
                break;

            case "invoice_header":
                box.Passed = !string.IsNullOrWhiteSpace(result.InvoiceNumber) && !string.IsNullOrWhiteSpace(result.InvoiceDate);
                box.Summary = $"Inv# {result.InvoiceNumber} | Date: {result.InvoiceDate}";
                box.IssueText = string.IsNullOrWhiteSpace(result.InvoiceNumber)
                    ? "Invoice number missing"
                    : (string.IsNullOrWhiteSpace(result.InvoiceDate) ? "Invoice date missing" : string.Empty);
                box.FormulaText = $"Passed -> InvoiceNumber='{result.InvoiceNumber}' | InvoiceDate='{result.InvoiceDate}' | Type='{result.DocumentType}' | POS='{result.PlaceOfSupply}' | RCM={result.ReverseCharge}";
                box.Properties["invoiceNumber"] = result.InvoiceNumber;
                box.Properties["invoiceDate"] = result.InvoiceDate;
                box.Properties["placeOfSupply"] = result.PlaceOfSupply;
                box.Properties["documentType"] = result.DocumentType;
                box.Properties["reverseCharge"] = result.ReverseCharge ? "true" : "false";
                break;

            case "line_items":
                var activeCount = result.Rows.Count(r => NormalizeRowKind(r.RowKind) == "Item");
                var freeCount = result.Rows.Count(r => NormalizeRowKind(r.RowKind) == "FreeZeroValue");
                var ignoredCount = result.Rows.Count(r => NormalizeRowKind(r.RowKind) == "IgnoredSummary");
                var mismatchCount = result.Rows.Count(r => r.MathStatus.Equals("Mismatch", StringComparison.OrdinalIgnoreCase));
                box.Passed = activeCount > 0 && mismatchCount == 0;
                box.Summary = $"{activeCount} item(s) ({freeCount} free, {ignoredCount} ignored) · TaxBasis={result.TaxBasis}";
                box.IssueText = activeCount == 0
                    ? "No active item rows extracted"
                    : (mismatchCount > 0 ? $"{mismatchCount} row(s) have math mismatches" : string.Empty);
                var sbRows = new StringBuilder();
                sbRows.AppendLine(CultureInfo.InvariantCulture, $"Mode: TaxBasis={result.TaxBasis} | Intrastate/Interstate={(IsInterstateTransaction(result) ? "IGST" : "CGST+SGST")}");
                foreach (var r in result.Rows.Take(8))
                {
                    var taxR = r.Cgst + r.Sgst + r.Igst;
                    sbRows.AppendLine(CultureInfo.InvariantCulture,
                        $"#{r.LineNumber} [{r.RowKind}] '{(r.Description.Length > 28 ? r.Description[..28] + "…" : r.Description)}': Base={r.OcrBaseAmount:N2} | Taxable={r.Taxable:N2} + GST({r.GstRate:0.##}%)={taxR:N2} => Line={r.LineTotal:N2}");
                }
                if (result.Rows.Count > 8)
                    sbRows.AppendLine(CultureInfo.InvariantCulture, $"... +{result.Rows.Count - 8} more row(s)");
                box.FormulaText = sbRows.ToString().TrimEnd();
                box.Properties["taxBasis"] = result.TaxBasis;
                box.Properties["rowCount"] = result.Rows.Count.ToString(inv);
                break;

            case "hsn_classification":
                var hsnInvalid = result.Rows.Count(r => r.HsnSac.Length > 0 && !GstChecksumValidator.IsValidHsnSac(r.HsnSac));
                var zeroTaxErr = result.Rows.Count(r => r.GstRate <= 0m && (r.Cgst + r.Sgst + r.Igst) > 0.05m);
                box.Passed = result.Rows.Count > 0 && zeroTaxErr == 0 && hsnInvalid == 0;
                var rateGroups = string.Join(", ", result.Rows
                    .Where(r => NormalizeRowKind(r.RowKind) == "Item")
                    .Select(r => $"{r.GstRate:0.##}%")
                    .Distinct());
                box.Summary = $"Rates: {(string.IsNullOrEmpty(rateGroups) ? "none" : rateGroups)}";
                box.IssueText = zeroTaxErr > 0 ? "Tax present on 0% row(s)" : (hsnInvalid > 0 ? $"{hsnInvalid} HSN(s) not 4/6/8 digits" : string.Empty);
                var sbHsn = new StringBuilder();
                foreach (var r in result.Rows.Take(10))
                {
                    sbHsn.AppendLine(CultureInfo.InvariantCulture,
                        $"#{r.LineNumber} HSN='{r.HsnSac}' -> Rate={r.GstRate:0.##}% (OCR={r.OcrRawGstRate:0.##}%, src={r.GstRateSource}, locked={r.LockGstRate})");
                }
                box.FormulaText = sbHsn.ToString().TrimEnd();
                box.Properties["rates"] = rateGroups;
                break;

            case "tax_summary_slab":
                var rowTaxTotal = result.Rows.Where(r => NormalizeRowKind(r.RowKind) != "IgnoredSummary").Sum(r => r.Cgst + r.Sgst + r.Igst);
                var hdrTaxTotal = result.CgstTotal + result.SgstTotal + result.IgstTotal;
                var slabOk = Math.Abs(rowTaxTotal - hdrTaxTotal) <= 1.00m || result.Rows.Count == 0;
                box.Passed = slabOk;
                box.Summary = $"Taxable {result.TaxableTotal:N2} | CGST {result.CgstTotal:N2} + SGST {result.SgstTotal:N2} + IGST {result.IgstTotal:N2}";
                box.IssueText = slabOk ? string.Empty : $"Row tax sum ({rowTaxTotal:N2}) != header tax ({hdrTaxTotal:N2})";
                var sbSlab = new StringBuilder();
                sbSlab.AppendLine(CultureInfo.InvariantCulture, $"TaxBasis={result.TaxBasis} | Type={(IsInterstateTransaction(result) ? "Interstate (IGST)" : "Intrastate (CGST+SGST)")}");
                foreach (var s in result.GstSlabs)
                {
                    sbSlab.AppendLine(CultureInfo.InvariantCulture,
                        $"Slab {s.GstRate:0.##}%: Taxable {s.Taxable:N2} -> CGST {s.Cgst:N2} + SGST {s.Sgst:N2} + IGST {s.Igst:N2} + Cess {s.Cess:N2}");
                }
                box.FormulaText = sbSlab.ToString().TrimEnd();
                box.Properties["taxBasis"] = result.TaxBasis;
                box.Properties["taxableTotal"] = result.TaxableTotal.ToString("0.00", inv);
                box.Properties["cgstTotal"] = result.CgstTotal.ToString("0.00", inv);
                box.Properties["sgstTotal"] = result.SgstTotal.ToString("0.00", inv);
                box.Properties["igstTotal"] = result.IgstTotal.ToString("0.00", inv);
                break;

            case "discount_charges":
                box.Passed = true;
                decimal boxDiscVal = 0m;
                var hasBoxDisc = box.Properties.TryGetValue("boxDiscountAmount", out var rawBoxDisc) &&
                    decimal.TryParse(rawBoxDisc, NumberStyles.Any, inv, out boxDiscVal);
                decimal boxCnVal = 0m;
                var hasBoxCn = box.Properties.TryGetValue("boxCreditNoteAmount", out var rawBoxCn) &&
                    decimal.TryParse(rawBoxCn, NumberStyles.Any, inv, out boxCnVal);
                if (hasBoxDisc || hasBoxCn)
                {
                    var bDisc = hasBoxDisc ? Math.Abs(boxDiscVal) : 0m;
                    var bCn = hasBoxCn ? Math.Abs(boxCnVal) : 0m;
                    var bMode = box.Properties.TryGetValue("boxDiscountMode", out var rawBoxMode) && !string.IsNullOrWhiteSpace(rawBoxMode)
                        ? rawBoxMode.Trim()
                        : result.DiscountMode;
                    var bNetted = box.Properties.TryGetValue("boxAlreadyNetted", out var rawNet) &&
                        rawNet.Equals("true", StringComparison.OrdinalIgnoreCase);
                    var netTag = bNetted ? " · in Taxable" : string.Empty;
                    box.Summary = (bDisc > 0m, bCn > 0m) switch
                    {
                        (true, true) => $"Disc: {bDisc:N2} ({bMode}{netTag}) · CN: {bCn:N2}",
                        (false, true) => $"CN: {bCn:N2}",
                        _ => $"Disc: {bDisc:N2} ({bMode}{netTag})"
                    };
                    box.FormulaText = $"This Box: Amount={bDisc:N2} (Mode={bMode}{(bNetted ? ", already deducted in printed Taxable" : string.Empty)}) | CN={bCn:N2}\n" +
                        $"Invoice Totals -> LineDisc={result.DiscountTotal:N2} | PreTaxInvDisc={result.InvoiceDiscount:N2} | PostTaxDisc={result.PostTaxDiscountTotal:N2} | CreditNote={result.CreditNoteTotal:N2}";
                }
                else
                {
                    var postDiscHdr = GetPostTaxDiscount(result);
                    box.Summary = $"Disc: {result.DiscountTotal:N2} ({result.DiscountMode})" + (result.CreditNoteTotal > 0m ? $" | CN: {result.CreditNoteTotal:N2}" : string.Empty);
                    box.FormulaText = $"LineDiscountSum={result.DiscountTotal:N2} | PreTaxInvDisc={result.InvoiceDiscount:N2} | PostTaxDisc={postDiscHdr:N2} (Mode={result.DiscountMode}) | CreditNote={result.CreditNoteTotal:N2}";
                }
                box.IssueText = string.Empty;
                box.Properties["discountTotal"] = result.DiscountTotal.ToString("0.00", inv);
                box.Properties["invoiceDiscount"] = result.InvoiceDiscount.ToString("0.00", inv);
                box.Properties["postTaxDiscountTotal"] = result.PostTaxDiscountTotal.ToString("0.00", inv);
                box.Properties["discountMode"] = result.DiscountMode;
                box.Properties["creditNoteTotal"] = result.CreditNoteTotal.ToString("0.00", inv);
                break;

            case "round_off":
                var roPass = Math.Abs(result.RoundOff) <= 5.0m;
                var roPostTax = GetPostTaxDiscount(result);
                var beforeRo = Round2(result.TaxableTotal + result.CgstTotal + result.SgstTotal + result.IgstTotal + result.CessTotal + result.OtherCharges - result.CreditNoteTotal - roPostTax);
                box.Passed = roPass;
                box.Summary = $"Round Off: {result.RoundOff:+0.00;-0.00;0.00}";
                box.IssueText = roPass ? string.Empty : $"Large round-off ({result.RoundOff:+0.00;-0.00;0.00})";
                box.FormulaText = $"CalcBeforeRO={beforeRo:N2} + RoundOff={result.RoundOff:+0.00;-0.00;0.00} = {Round2(beforeRo + result.RoundOff):N2}" + (result.InvoiceTotal > 0m ? $" vs Printed={result.InvoiceTotal:N2}" : string.Empty);
                box.Properties["roundOff"] = result.RoundOff.ToString("0.00", inv);
                break;

            case "totals_words":
                var twPostTax = GetPostTaxDiscount(result);
                var calc = Round2(result.TaxableTotal + result.CgstTotal + result.SgstTotal + result.IgstTotal + result.CessTotal + result.OtherCharges - result.CreditNoteTotal - twPostTax + result.RoundOff);
                var diff = Round2(calc - result.InvoiceTotal);
                box.Passed = result.InvoiceTotal > 0m && Math.Abs(diff) <= 1.00m;
                box.Summary = $"Calc {calc:N2} vs Printed {result.InvoiceTotal:N2} (diff {diff:+0.00;-0.00;0.00})";
                box.IssueText = result.InvoiceTotal <= 0m ? "Grand Total is zero/missing" : (Math.Abs(diff) > 1.00m ? $"Grand total diff {diff:N2}" : string.Empty);
                var otherSeg = result.OtherCharges != 0m ? $" + OtherCharges ({result.OtherCharges:N2})" : string.Empty;
                box.FormulaText = twPostTax > 0m
                    ? $"Taxable ({result.TaxableTotal:N2}) + CGST ({result.CgstTotal:N2}) + SGST ({result.SgstTotal:N2}) + IGST ({result.IgstTotal:N2}) + Cess ({result.CessTotal:N2}){otherSeg} - CreditNote ({result.CreditNoteTotal:N2}) - PostTaxDisc ({twPostTax:N2}) + RoundOff ({result.RoundOff:+0.00;-0.00;0.00}) = {calc:N2} vs Printed InvoiceTotal ({result.InvoiceTotal:N2}) [diff {diff:+0.00;-0.00;0.00}]"
                    : $"Taxable ({result.TaxableTotal:N2}) + CGST ({result.CgstTotal:N2}) + SGST ({result.SgstTotal:N2}) + IGST ({result.IgstTotal:N2}) + Cess ({result.CessTotal:N2}){otherSeg} - CreditNote ({result.CreditNoteTotal:N2}) + RoundOff ({result.RoundOff:+0.00;-0.00;0.00}) = {calc:N2} vs Printed InvoiceTotal ({result.InvoiceTotal:N2}) [diff {diff:+0.00;-0.00;0.00}]";
                box.Properties["calculatedTotal"] = calc.ToString("0.00", inv);
                box.Properties["invoiceTotal"] = result.InvoiceTotal.ToString("0.00", inv);
                box.Properties["otherCharges"] = result.OtherCharges.ToString("0.00", inv);
                box.Properties["diff"] = diff.ToString("0.00", inv);
                break;

            case "qr_authority":
                if (result.QrEvidence is { Detected: true } qr)
                {
                    var totalOk = qr.TotalValue <= 0m || Math.Abs(qr.TotalValue - result.InvoiceTotal) <= 1.00m;
                    var sgOk = string.IsNullOrWhiteSpace(qr.SellerGstin) || qr.SellerGstin.Equals(result.Seller.Gstin, StringComparison.OrdinalIgnoreCase);
                    var irnEff = !string.IsNullOrWhiteSpace(result.Irn) ? result.Irn : qr.Irn;
                    var ackNoEff = !string.IsNullOrWhiteSpace(result.AckNo) ? result.AckNo : qr.AckNo;
                    var ackDateEff = !string.IsNullOrWhiteSpace(result.AckDate) ? result.AckDate : qr.AckDate;
                    box.Passed = totalOk && sgOk;
                    box.Summary = $"QR Detected · Doc={qr.DocNo} · Total={qr.TotalValue:N2}";
                    box.IssueText = !totalOk ? $"QR total {qr.TotalValue:N2} != {result.InvoiceTotal:N2}" : (!sgOk ? $"QR Seller {qr.SellerGstin} != {result.Seller.Gstin}" : string.Empty);
                    box.FormulaText = $"IRN={irnEff}\nAckNo={ackNoEff} | AckDate={ackDateEff}\nSellerGSTIN={qr.SellerGstin} | BuyerGSTIN={qr.BuyerGstin} | DocNo={qr.DocNo} | DocDate={qr.DocDate} | Total={qr.TotalValue:N2} | ItemCount={qr.ItemCount}";
                    box.Properties["detected"] = "true";
                    box.Properties["irn"] = irnEff;
                    box.Properties["ackNo"] = ackNoEff;
                    box.Properties["ackDate"] = ackDateEff;
                    box.Properties["qrTotal"] = qr.TotalValue.ToString("0.00", inv);
                    box.Properties["qrSellerGstin"] = qr.SellerGstin;
                    box.Properties["qrBuyerGstin"] = qr.BuyerGstin;
                    box.Properties["qrDocNo"] = qr.DocNo;
                }
                else if (!string.IsNullOrWhiteSpace(result.Irn) ||
                         !string.IsNullOrWhiteSpace(result.AckNo) ||
                         !string.IsNullOrWhiteSpace(result.AckDate))
                {
                    var parts = new List<string>();
                    if (!string.IsNullOrWhiteSpace(result.Irn))
                        parts.Add($"IRN: {result.Irn[..Math.Min(12, result.Irn.Length)]}...");
                    if (!string.IsNullOrWhiteSpace(result.AckNo))
                        parts.Add($"Ack# {result.AckNo}");
                    if (!string.IsNullOrWhiteSpace(result.AckDate))
                        parts.Add(string.IsNullOrWhiteSpace(result.AckNo) && string.IsNullOrWhiteSpace(result.Irn)
                            ? $"Ack Date {result.AckDate}"
                            : result.AckDate);
                    box.Passed = true;
                    box.Summary = $"e-Invoice: {string.Join(" · ", parts)}";
                    box.IssueText = string.Empty;
                    box.FormulaText = $"IRN={result.Irn}\nAckNo={result.AckNo} | AckDate={result.AckDate} (extracted from printed e-Invoice section)";
                    box.Properties["detected"] = "false";
                    box.Properties["irn"] = result.Irn;
                    box.Properties["ackNo"] = result.AckNo;
                    box.Properties["ackDate"] = result.AckDate;
                }
                else
                {
                    box.Passed = true;
                    box.Summary = "No e-Invoice IRN/QR on invoice";
                    box.IssueText = string.Empty;
                    box.FormulaText = "No NIC e-Invoice QR or IRN detected in document.";
                    box.Properties["detected"] = "false";
                    box.Properties["irn"] = string.Empty;
                    box.Properties["ackNo"] = string.Empty;
                    box.Properties["ackDate"] = string.Empty;
                }
                break;
        }

        // Preserve real Python provenance; fill truthful defaults only when absent
        var canonKey = CanonicalAgentKey(box.AgentName);
        if (string.IsNullOrWhiteSpace(box.ExtractedBy))
        {
            if (canonKey == "qr_authority" &&
                result.QrEvidence is not { Detected: true } &&
                string.IsNullOrWhiteSpace(result.Irn) &&
                string.IsNullOrWhiteSpace(result.AckNo) &&
                string.IsNullOrWhiteSpace(result.AckDate))
                box.ExtractedBy = "Not Detected";
            else
                box.ExtractedBy = !string.IsNullOrWhiteSpace(box.SourceEngine) && !box.SourceEngine.Equals("Auto", StringComparison.OrdinalIgnoreCase)
                    ? box.SourceEngine
                    : (string.IsNullOrWhiteSpace(result.EngineUsed) ? "OCR Engine" : result.EngineUsed);
        }
        if (string.IsNullOrWhiteSpace(box.SourceEngine) || box.SourceEngine.Equals("Auto", StringComparison.OrdinalIgnoreCase))
            box.SourceEngine = box.ExtractedBy;
        if (string.IsNullOrWhiteSpace(box.SubAgent))
            box.SubAgent = $"{canonKey} (Category Sub-Agent)";
        if (string.IsNullOrWhiteSpace(box.ChildAgent))
            box.ChildAgent = $"audit_{canonKey} [{(box.Passed ? "PASS" : "ISSUE")}]";
        if (string.IsNullOrWhiteSpace(box.ProvenanceChain))
            box.ProvenanceChain = $"Engine: {box.ExtractedBy} -> Sub-Agent: {box.SubAgent} -> Child Audit: {box.ChildAgent}";
    }
}
