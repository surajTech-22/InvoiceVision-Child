using InvoiceVisionChild.Contracts;

namespace InvoiceVisionChild.Core;

/// <summary>
/// Deterministic GST accounting math, GSTIN checksum, HSN, and QR cross-check validator.
/// </summary>
public static class InvoiceMathVerifier
{
    public static void Verify(InvoiceExtractionResult result) => Verify(result, null, null, null);

    public static void Verify(InvoiceExtractionResult result, string? clientGstin, string? directionHint) =>
        Verify(result, clientGstin, directionHint, null);

    public static void Verify(
        InvoiceExtractionResult result,
        string? clientGstin,
        string? directionHint,
        IReadOnlyCollection<string>? clientAdditionalGstins)
    {
        ArgumentNullException.ThrowIfNull(result);

        var passed = new List<string>();
        var warnings = new List<string>();
        var errors = new List<string>();
        foreach (var wb in result.WorkerBlockingIssues)
        {
            if (!string.IsNullOrWhiteSpace(wb) && !errors.Contains(wb, StringComparer.OrdinalIgnoreCase))
                errors.Add(wb);
        }

        result.CreditNoteTotal = Math.Abs(result.CreditNoteTotal);
        result.PostTaxDiscountTotal = Math.Abs(result.PostTaxDiscountTotal);

        UpdatePartyStateAndValidity(result.Seller, "Seller", passed, warnings, errors);
        var allowUnregisteredBuyer = string.IsNullOrWhiteSpace(result.Buyer.Gstin) &&
            result.Seller.GstinValid &&
            (result.Direction.Equals("Purchase", StringComparison.OrdinalIgnoreCase) ||
             result.Direction.Equals("Sales", StringComparison.OrdinalIgnoreCase)) &&
            (!string.IsNullOrWhiteSpace(result.Buyer.Name) ||
             (result.SupplierMemory is { ProfileFound: true, ConfirmedCount: > 0 }));
        UpdatePartyStateAndValidity(result.Buyer, "Buyer", passed, warnings, errors, allowUnregisteredBuyer, result.Direction);

        if (result.Seller.Gstin.Length == 15 && result.Buyer.Gstin.Length == 15 &&
            result.Seller.Gstin.Equals(result.Buyer.Gstin, StringComparison.OrdinalIgnoreCase))
        {
            errors.Add($"Seller GSTIN and Buyer GSTIN cannot be identical ({result.Seller.Gstin}).");
        }

        var normClientGstins = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var normClientGstin = GstChecksumValidator.NormalizeGstin(clientGstin);
        if (normClientGstin.Length == 15 && GstChecksumValidator.IsValidGstin(normClientGstin))
            normClientGstins.Add(normClientGstin);
        if (clientAdditionalGstins is not null)
        {
            foreach (var ag in clientAdditionalGstins)
            {
                var ng = GstChecksumValidator.NormalizeGstin(ag);
                if (ng.Length == 15 && GstChecksumValidator.IsValidGstin(ng))
                    normClientGstins.Add(ng);
            }
        }
        var normDir = (directionHint ?? "Auto").Trim();
        if (normClientGstins.Count > 0)
        {
            if (!normDir.Equals("Sales", StringComparison.OrdinalIgnoreCase) &&
                normClientGstins.Contains(result.Seller.Gstin))
            {
                errors.Add($"Purchase invoice Seller GSTIN ({result.Seller.Gstin}) cannot be client's own GSTIN.");
            }
            if (normDir.Equals("Sales", StringComparison.OrdinalIgnoreCase) &&
                normClientGstins.Contains(result.Buyer.Gstin))
            {
                errors.Add($"Sales invoice Buyer GSTIN ({result.Buyer.Gstin}) cannot be client's own GSTIN.");
            }
        }

        var sellerCanonName = NormalizePartyNameForComparison(result.Seller.Name);
        var buyerCanonName = NormalizePartyNameForComparison(result.Buyer.Name);
        if (sellerCanonName.Length >= 4 && sellerCanonName.Equals(buyerCanonName, StringComparison.Ordinal))
        {
            errors.Add($"Counterparty name '{result.Seller.Name}' cannot match client/buyer name '{result.Buyer.Name}'.");
        }

        if (string.IsNullOrWhiteSpace(result.InvoiceNumber))
            errors.Add("Invoice number is missing.");
        else
            passed.Add($"Invoice number present ({result.InvoiceNumber}).");

        if (string.IsNullOrWhiteSpace(result.InvoiceDate))
        {
            warnings.Add("Invoice date is missing or could not be parsed.");
        }
        else if (DateOnly.TryParseExact(result.InvoiceDate.Trim(), "yyyy-MM-dd", System.Globalization.CultureInfo.InvariantCulture, System.Globalization.DateTimeStyles.None, out var parsedInvDate))
        {
            if (parsedInvDate.Year < 2017 || parsedInvDate.Year > 2035)
                errors.Add($"Invoice date '{result.InvoiceDate}' is outside valid GST years (2017-2035).");
            else if (!string.IsNullOrWhiteSpace(result.FinancialYear))
            {
                var fyMatch = System.Text.RegularExpressions.Regex.Match(result.FinancialYear, @"(20\d{2})\s*[-/]\s*(\d{2,4})");
                if (fyMatch.Success && int.TryParse(fyMatch.Groups[1].Value, out var fyStartYear))
                {
                    var fyStart = new DateOnly(fyStartYear, 4, 1);
                    var fyEnd = new DateOnly(fyStartYear + 1, 3, 31);
                    if (parsedInvDate < fyStart || parsedInvDate > fyEnd)
                        warnings.Add($"Invoice date '{result.InvoiceDate}' is outside selected FY {result.FinancialYear} ({fyStart:yyyy-MM-dd} to {fyEnd:yyyy-MM-dd}).");
                }
            }
        }
        if (Math.Abs(result.RoundOff) > 2.00m)
            warnings.Add($"Round Off ({result.RoundOff:+0.00;-0.00}) exceeds Rs 2.00 — verify if a Credit Note or Post-Tax Discount leaked into Round Off.");

        // Recompute missing line totals / validate each line item
        var rowIndex = 0;
        var rowMismatchCount = 0;
        foreach (var row in result.Rows)
        {
            rowIndex++;
            row.LineNumber = rowIndex;
            row.HsnSac = (row.HsnSac ?? string.Empty).Trim();
            if (string.Equals(row.RowKind, "IgnoredSummary", StringComparison.OrdinalIgnoreCase))
            {
                row.MathStatus = "Ignored";
                row.MathNote = "Excluded summary/non-item row";
                continue;
            }
            if (string.Equals(row.RowKind, "FreeZeroValue", StringComparison.OrdinalIgnoreCase) &&
                row.Taxable == 0m && (row.Cgst + row.Sgst + row.Igst) == 0m && row.LineTotal == 0m)
            {
                row.MathStatus = "OK";
                row.MathNote = "Free / zero-value promotional item";
                continue;
            }
            if (row.HsnSac.Length > 0 && !GstChecksumValidator.IsValidHsnSac(row.HsnSac))
                warnings.Add($"Row {rowIndex}: HSN/SAC '{row.HsnSac}' is not 4, 6, or 8 digits.");

            var rowIssues = new List<string>();
            var taxSum = row.Cgst + row.Sgst + row.Igst;
            if (row.Igst == 0m && (row.Cgst > 0m || row.Sgst > 0m) && Math.Abs(row.Cgst - row.Sgst) > 0.005m)
                rowIssues.Add($"CGST ({row.Cgst:N2}) != SGST ({row.Sgst:N2})");

            if (row.GstRate <= 0m && taxSum > 0.05m)
                rowIssues.Add($"Tax {taxSum:N2} present on 0% GST rate");

            if (row.GstRate > 0m && row.Taxable > 0m)
            {
                var expectedTax = Math.Round(row.Taxable * row.GstRate / 100m, 2, MidpointRounding.AwayFromZero);
                if (taxSum > 0m)
                {
                    var taxDiff = Math.Abs(expectedTax - taxSum);
                    var taxTol = Math.Max(1.00m, row.Taxable * 0.005m);
                    if (taxDiff > taxTol)
                        rowIssues.Add($"Tax {taxSum:N2} != {row.GstRate:0.##}% of {row.Taxable:N2} ({expectedTax:N2})");
                }
            }

            if (row.Taxable > 0m && taxSum > (row.Taxable * 0.42m + 1.00m))
            {
                var capMsg = $"Row {rowIndex}: Tax ({taxSum:N2}) exceeds 42% cap of taxable value ({row.Taxable:N2}).";
                rowIssues.Add(capMsg);
                errors.Add(capMsg);
            }

            if (row.Quantity > 0m && row.Rate > 0m)
            {
                var expectedTaxable = Math.Round((row.Quantity * row.Rate) - row.Discount, 2, MidpointRounding.AwayFromZero);
                if (row.Taxable <= 0m)
                {
                    row.Taxable = expectedTaxable;
                }
                else
                {
                    var diff = Math.Abs(expectedTaxable - row.Taxable);
                    var tol = Math.Max(1.00m, row.Taxable * 0.005m);
                    var isInclusiveUnit = row.LineTotal > 0m && row.GstRate > 0m &&
                        Math.Abs(expectedTaxable - row.LineTotal) <= Math.Max(1.50m, row.LineTotal * 0.01m);
                    var lineSumOk = row.LineTotal > 0m && Math.Abs((row.Taxable + taxSum + row.Cess) - row.LineTotal) <= 0.25m;
                    if (diff > tol && !isInclusiveUnit && !(lineSumOk && rowIssues.Count == 0))
                        rowIssues.Add($"Qty*Rate-Disc ({expectedTaxable:N2}) != Taxable ({row.Taxable:N2})");
                }
            }

            if (row.LineTotal <= 0m && row.Taxable > 0m)
                row.LineTotal = row.Taxable + taxSum + row.Cess;

            if (rowIssues.Count > 0)
            {
                row.MathStatus = "Mismatch";
                row.MathNote = string.Join("; ", rowIssues);
                rowMismatchCount++;
                var rowMsg = $"Row {rowIndex}: {row.MathNote}";
                var isCriticalRowTaxError =
                    (row.Igst == 0m && (row.Cgst > 0m || row.Sgst > 0m) && Math.Abs(row.Cgst - row.Sgst) > 0.005m) ||
                    (row.GstRate <= 0m && taxSum > 0.05m) ||
                    (row.GstRate > 0m && row.Taxable > 0m && taxSum > 0m &&
                     Math.Abs(Math.Round(row.Taxable * row.GstRate / 100m, 2, MidpointRounding.AwayFromZero) - taxSum) > Math.Max(1.00m, row.Taxable * 0.005m));
                if (isCriticalRowTaxError)
                {
                    if (!errors.Contains(rowMsg, StringComparer.OrdinalIgnoreCase))
                        errors.Add(rowMsg);
                }
                else
                {
                    warnings.Add(rowMsg);
                }
            }
            else if (row.Taxable > 0m || row.LineTotal > 0m)
            {
                row.MathStatus = "OK";
                row.MathNote = "Balanced";
            }
            else if (row.Taxable == 0m && taxSum == 0m && row.Cess == 0m && row.LineTotal == 0m &&
                     !string.IsNullOrWhiteSpace(row.Description) &&
                     (row.Quantity == 0m || row.Rate == 0m || (row.Discount > 0m && row.Discount >= row.Quantity * row.Rate - 0.50m)))
            {
                row.MathStatus = "OK";
                row.MathNote = "Free / zero-value promotional item";
            }
            else
            {
                row.MathStatus = "Incomplete";
                row.MathNote = "Missing taxable amount";
                warnings.Add($"Row {rowIndex}: Missing taxable amount.");
            }
        }

        if (result.Rows.Count > 0 && rowMismatchCount == 0)
            passed.Add($"All {result.Rows.Count} item row(s) passed line-level arithmetic.");
        else if (result.Rows.Count == 0 && result.InvoiceTotal > 0m)
            warnings.Add("No line items were extracted.");

        // Derive summary totals from rows if missing (exclude IgnoredSummary rows)
        var activeRows = result.Rows
            .Where(r => !string.Equals(r.RowKind, "IgnoredSummary", StringComparison.OrdinalIgnoreCase))
            .ToList();
        if (activeRows.Count > 0)
        {
            var sumTaxable = activeRows.Sum(r => r.Taxable);
            var sumCgst = activeRows.Sum(r => r.Cgst);
            var sumSgst = activeRows.Sum(r => r.Sgst);
            var sumIgst = activeRows.Sum(r => r.Igst);
            var sumCess = activeRows.Sum(r => r.Cess);

            if (result.TaxableTotal <= 0m && sumTaxable > 0m) result.TaxableTotal = sumTaxable;
            if (result.CgstTotal <= 0m && sumCgst > 0m) result.CgstTotal = sumCgst;
            if (result.SgstTotal <= 0m && sumSgst > 0m) result.SgstTotal = sumSgst;
            if (result.IgstTotal <= 0m && sumIgst > 0m) result.IgstTotal = sumIgst;
            if (result.CessTotal <= 0m && sumCess > 0m) result.CessTotal = sumCess;

            if (result.TaxableTotal > 0m && sumTaxable > 0m && Math.Abs(result.TaxableTotal - sumTaxable) > 1.00m)
                errors.Add($"Row taxable sum ({sumTaxable:N2}) differs from invoice taxable total ({result.TaxableTotal:N2}).");

            var rowTaxSum = sumCgst + sumSgst + sumIgst;
            var hdrTaxSum = result.CgstTotal + result.SgstTotal + result.IgstTotal;
            if (rowTaxSum > 0m && hdrTaxSum > 0m &&
                (Math.Abs(sumCgst - result.CgstTotal) > 1.00m ||
                 Math.Abs(sumSgst - result.SgstTotal) > 1.00m ||
                 Math.Abs(sumIgst - result.IgstTotal) > 1.00m))
            {
                errors.Add($"Row tax sum (CGST {sumCgst:N2}, SGST {sumSgst:N2}, IGST {sumIgst:N2}) mismatches header totals (CGST {result.CgstTotal:N2}, SGST {result.SgstTotal:N2}, IGST {result.IgstTotal:N2}).");
            }
            if (activeRows.Any(r => r.GstRate <= 0m && (r.Cgst + r.Sgst + r.Igst) > 0.05m))
            {
                errors.Add("One or more rows carry non-zero GST tax on a 0% GST rate.");
            }

            RebuildGstSlabs(result);
        }

        var postTaxDiscount = result.PostTaxDiscountTotal > 0m
            ? Math.Abs(result.PostTaxDiscountTotal)
            : (result.DiscountMode.Equals("PostTax", StringComparison.OrdinalIgnoreCase)
                ? Math.Abs(result.InvoiceDiscount)
                : 0m);
        var hdrTaxTotalAll = result.CgstTotal + result.SgstTotal + result.IgstTotal;
        if (result.TaxableTotal > 0m && hdrTaxTotalAll > (result.TaxableTotal * 0.42m + 2.00m))
        {
            errors.Add($"Header GST tax ({hdrTaxTotalAll:N2}) exceeds 42% cap of taxable value ({result.TaxableTotal:N2}).");
        }
        if (hdrTaxTotalAll > 0.05m && result.TaxableTotal > 0m && result.InvoiceTotal > 0m &&
            Math.Abs(result.TaxableTotal - result.InvoiceTotal) <= 1.00m && result.CreditNoteTotal == 0m && postTaxDiscount == 0m)
        {
            errors.Add($"Taxable total ({result.TaxableTotal:N2}) equals invoice total ({result.InvoiceTotal:N2}) despite non-zero GST ({hdrTaxTotalAll:N2}).");
        }

        foreach (var slab in result.GstSlabs)
        {
            var slabTax = slab.Cgst + slab.Sgst + slab.Igst;
            if (slab.GstRate > 0m && slab.Taxable > 0m)
            {
                var expSlabTax = Math.Round(slab.Taxable * slab.GstRate / 100m, 2, MidpointRounding.AwayFromZero);
                var slabTol = Math.Max(1.00m, slab.Taxable * 0.005m);
                if (Math.Abs(expSlabTax - slabTax) > slabTol)
                    errors.Add($"GST slab {slab.GstRate:0.##}% tax ({slabTax:N2}) does not match expected {expSlabTax:N2} on taxable {slab.Taxable:N2}.");
            }
            else if (slab.GstRate <= 0m && slabTax > 0.05m)
            {
                errors.Add($"GST slab 0% carries non-zero tax ({slabTax:N2}).");
            }
        }

        if (result.IgstTotal == 0m && (result.CgstTotal > 0m || result.SgstTotal > 0m) && Math.Abs(result.CgstTotal - result.SgstTotal) > 0.005m)
            errors.Add($"CGST total ({result.CgstTotal:N2}) does not equal SGST total ({result.SgstTotal:N2}).");

        var normSellerGstin = GstChecksumValidator.NormalizeGstin(result.Seller.Gstin);
        var normBuyerGstin = GstChecksumValidator.NormalizeGstin(result.Buyer.Gstin);
        if (result.Seller.GstinValid && result.Buyer.GstinValid &&
            normSellerGstin.Length == 15 && normBuyerGstin.Length == 15 &&
            !normSellerGstin[..2].Equals(normBuyerGstin[..2], StringComparison.OrdinalIgnoreCase) &&
            (result.CgstTotal > 0.01m || result.SgstTotal > 0.01m) &&
            result.IgstTotal <= 0.01m)
        {
            errors.Add($"Inter-state invoice (Seller state {normSellerGstin[..2]} != Buyer state {normBuyerGstin[..2]}) cannot book CGST+SGST instead of IGST.");
        }

        var computedGrandTotal = result.TaxableTotal + result.CgstTotal + result.SgstTotal + result.IgstTotal + result.CessTotal + result.OtherCharges - result.CreditNoteTotal - postTaxDiscount + result.RoundOff;
        if (result.InvoiceTotal <= 0m)
        {
            errors.Add("Invoice grand total is missing or zero.");
        }
        else if (result.TaxableTotal <= 0m)
        {
            errors.Add("Taxable total is missing or zero while invoice total is positive.");
        }
        else
        {
            var grandDiff = Math.Abs(computedGrandTotal - result.InvoiceTotal);
            if (grandDiff > 1.00m)
            {
                var otherPart = result.OtherCharges != 0m ? " + OtherCharges" : string.Empty;
                errors.Add(postTaxDiscount > 0m
                    ? $"Taxable + Taxes{otherPart} - CreditNote - PostTaxDiscount + RoundOff ({computedGrandTotal:N2}) does not equal Invoice Total ({result.InvoiceTotal:N2}, diff {grandDiff:N2})."
                    : $"Taxable + Taxes{otherPart} - CreditNote + RoundOff ({computedGrandTotal:N2}) does not equal Invoice Total ({result.InvoiceTotal:N2}, diff {grandDiff:N2}).");
            }
            else
                passed.Add($"Invoice header total balanced ({result.InvoiceTotal:N2}).");
        }

        // Cross-check NIC e-Invoice QR truth if present
        if (result.QrEvidence is { Detected: true } qr)
        {
            passed.Add("NIC e-Invoice QR payload decoded.");
            if (qr.TotalValue > 0m && result.InvoiceTotal > 0m && Math.Abs(qr.TotalValue - result.InvoiceTotal) > 1.00m)
                errors.Add($"QR total ({qr.TotalValue:N2}) mismatches extracted invoice total ({result.InvoiceTotal:N2}).");
            if (!string.IsNullOrWhiteSpace(qr.SellerGstin) &&
                !string.IsNullOrWhiteSpace(result.Seller.Gstin) &&
                !qr.SellerGstin.Equals(result.Seller.Gstin, StringComparison.OrdinalIgnoreCase))
                errors.Add($"QR Seller GSTIN ({qr.SellerGstin}) mismatches extracted ({result.Seller.Gstin}).");
            if (!string.IsNullOrWhiteSpace(qr.BuyerGstin) &&
                !string.IsNullOrWhiteSpace(result.Buyer.Gstin) &&
                !qr.BuyerGstin.Equals(result.Buyer.Gstin, StringComparison.OrdinalIgnoreCase))
                errors.Add($"QR Buyer GSTIN ({qr.BuyerGstin}) mismatches extracted ({result.Buyer.Gstin}).");
            if (!string.IsNullOrWhiteSpace(qr.DocNo) &&
                !string.IsNullOrWhiteSpace(result.InvoiceNumber) &&
                !qr.DocNo.Equals(result.InvoiceNumber, StringComparison.OrdinalIgnoreCase))
                warnings.Add($"QR invoice number ({qr.DocNo}) differs from extracted ({result.InvoiceNumber}).");
            if (qr.ItemCount > 0 && result.Rows.Count > 0 && qr.ItemCount != result.Rows.Count)
            {
                var qrTotalsExact = (qr.TotalValue <= 0m || Math.Abs(qr.TotalValue - result.InvoiceTotal) <= 1.00m) &&
                                    result.InvoiceTotal > 0m &&
                                    Math.Abs(computedGrandTotal - result.InvoiceTotal) <= 1.00m &&
                                    result.Rows.Count < qr.ItemCount;
                if (qrTotalsExact && errors.Count == 0)
                {
                    passed.Add($"QR reports {qr.ItemCount} item(s); {result.Rows.Count} priced row(s) reconciled exact QR total ({result.InvoiceTotal:N2}; {qr.ItemCount - result.Rows.Count} zero-value/free item line(s)).");
                }
                else
                {
                    warnings.Add($"QR reports {qr.ItemCount} item(s), extracted {result.Rows.Count} row(s).");
                }
            }
        }

        var totalChecks = passed.Count + warnings.Count + errors.Count;
        var score = totalChecks == 0
            ? 0
            : Math.Clamp((int)Math.Round(100.0 * passed.Count / (passed.Count + warnings.Count + errors.Count * 2)), 0, 100);

        result.Verification = new InvoiceVerificationReport
        {
            IsBalanced = errors.Count == 0 && warnings.Count == 0 && result.InvoiceTotal > 0m,
            Score = score,
            PassedChecks = passed,
            Warnings = warnings,
            Errors = errors
        };

        if (result.Status != "Failed" && !(result.SeparateInvoicesDetected && result.Status == "ActionRequired"))
        {
            result.Status = (errors.Count == 0 && warnings.Count == 0 && result.InvoiceTotal > 0m &&
                             !string.IsNullOrWhiteSpace(result.InvoiceNumber))
                ? "Verified"
                : "ReviewRequired";
        }
    }

    private static void UpdatePartyStateAndValidity(
        InvoicePartyInfo party,
        string role,
        List<string> passed,
        List<string> warnings,
        List<string> errors,
        bool allowMissingGstin = false,
        string resolvedDirection = "")
    {
        party.Gstin = GstChecksumValidator.NormalizeGstin(party.Gstin);
        if (party.Gstin.Length == 0)
        {
            party.GstinValid = false;
            if (allowMissingGstin)
                passed.Add($"{role} unregistered / URP (no {role} GSTIN printed; direction resolved as {resolvedDirection}).");
            else
                warnings.Add($"{role} GSTIN not detected.");
            return;
        }

        party.GstinValid = GstChecksumValidator.IsValidGstin(party.Gstin);
        party.StateCode = GstChecksumValidator.TryGetStateCode(party.Gstin);
        if (string.IsNullOrWhiteSpace(party.StateName) && party.StateCode.Length > 0)
            party.StateName = GstChecksumValidator.TryGetStateName(party.StateCode);
        if (string.IsNullOrWhiteSpace(party.Pan) && party.Gstin.Length == 15 && party.GstinValid)
            party.Pan = party.Gstin.Substring(2, 10);

        if (party.GstinValid)
            passed.Add($"{role} GSTIN checksum valid ({party.Gstin}).");
        else
            errors.Add($"{role} GSTIN '{party.Gstin}' failed mod-36 checksum verification.");
    }

    private static void RebuildGstSlabs(InvoiceExtractionResult result)
    {
        var grouped = result.Rows
            .Where(r => !string.Equals(r.RowKind, "IgnoredSummary", StringComparison.OrdinalIgnoreCase) &&
                        (r.Taxable > 0m || r.Cgst > 0m || r.Sgst > 0m || r.Igst > 0m))
            .GroupBy(r => r.GstRate)
            .OrderBy(g => g.Key)
            .Select(g => new InvoiceGstSlab
            {
                GstRate = g.Key,
                Taxable = g.Sum(x => x.Taxable),
                Cgst = g.Sum(x => x.Cgst),
                Sgst = g.Sum(x => x.Sgst),
                Igst = g.Sum(x => x.Igst),
                Cess = g.Sum(x => x.Cess),
                CombinedTax = g.Sum(x => x.Cgst + x.Sgst + x.Igst + x.Cess)
            })
            .ToList();

        if (grouped.Count > 0)
            result.GstSlabs = grouped;
    }

    private static string NormalizePartyNameForComparison(string? name)
    {
        if (string.IsNullOrWhiteSpace(name))
            return string.Empty;
        var tokens = System.Text.RegularExpressions.Regex
            .Matches(name.ToLowerInvariant(), "[a-z0-9]+")
            .Select(m => m.Value)
            .Where(t => t is not ("m" or "s" or "ms" or "co" or "pvt" or "private" or "ltd" or "limited" or "llp" or "inc" or "and" or "the"));
        return string.Concat(tokens);
    }
}
