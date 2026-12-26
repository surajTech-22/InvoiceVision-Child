using System.IO;
using System.Text.Json;
using InvoiceVisionChild.App;
using InvoiceVisionChild.Contracts;
using InvoiceVisionChild.Core;

namespace InvoiceVisionChild.Tests;

internal static class Program
{
    private static int Main()
    {
        var tests = new (string Name, Action Run)[]
        {
            ("GstChecksumValidator valid synthetic GSTIN check digit", TestGstinChecksum),
            ("EInvoiceQrDecoder decodes signed JWT and JSON payload", TestQrDecoder),
            ("InvoiceMathVerifier reconciles rows, GST slabs, credit note, and grand total", TestMathVerifierAndCreditNote),
            ("InvoiceExtractionOrchestrator converts Python worker payload to Canonical result", TestWorkerPayloadConversion),
            ("InvoiceMathVerifier verifies 0%-GST exempt and case-rate invoices", TestExemptAndCaseRateInvoices),
            ("App ParseArgs handles --extract, --analyze and --source --result CLI options", TestCliParsing),
            ("SupplierMemory & Request contracts round-trip cleanly", TestSupplierMemoryAndAnalysisContracts),
            ("InvoiceMathVerifier requires exact CGST == SGST on intra-state invoices", TestCgstSgstEqualityGate),
            ("InvoiceMathVerifier & Orchestrator enforce 0%-tax, row-vs-header tax, inclusive units, and worker blocking issues", TestStrictAuditAndWorkerBlockingGates),
            ("InvoiceMathVerifier accepts balanced QR total when unpriced free lines account for extra QR item count", TestQrFreeItemCountTolerance),
            ("InvoiceLineItem raises INotifyPropertyChanged for UI edits and MathStatus updates", TestInvoiceLineItemNotifyPropertyChanged),
            ("AgentCalculationEngine supports Exclusive/Inclusive toggle, 0% lock, row merge, free/ignored classification & address/PAN mapping", TestAgentCalculationEngineAndAddressPanMapping),
            ("URP supplier-memory direction, dual-title Bill of Supply upgrade, and GSTIN-PAN sync", TestV21011AuditFixes),
            ("v2.10.12 Invoice+GST upgrade, URP verified status/score=100, ReocrWarnings & ForceFreshOcr", TestV21012AuditFixes),
            ("v2.10.13 multi-box discount isolation, e-Invoice category aliases, and inter-state IGST blocking check", TestV21013MultiBoxDiscountEinvoiceAndInterstateIgst),
            ("v2.10.14 multi-box snapshot isolation & UPI QR GST breakdown verification", TestV21014MultiBoxAndUpiBreakdown),
            ("v2.10.23 AgentCalculationEngine preserves distinct per-row discounts instead of flat pro-rata clobber", TestV21023PreserveDistinctPerRowDiscounts),
            ("v2.10.25 Verification error promotion, PostTaxDiscount reconciliation, and ForceDeepRerun request contract", TestV21025ErrorPromotionPostTaxDiscountAndForceDeepRerun),
            ("v2.10.56 InvoiceVisionSettingsStore BOM-free GPU config round-trip and InvoiceVisionUpdateService checks", TestV21056SettingsStoreAndUpdateService)
        };

        var passed = 0;
        foreach (var (name, run) in tests)
        {
            run();
            passed++;
            Console.WriteLine($"[PASS] {name}");
        }
        Console.WriteLine($"ALL {passed}/{tests.Length} TESTS PASSED");
        return 0;
    }

    private static void Check(bool cond, string msg)
    {
        if (!cond) throw new InvalidOperationException("ASSERTION FAILED: " + msg);
    }

    private static void TestGstinChecksum()
    {
        const string prefix = "29ABCDE1234F1Z";
        var check = GstChecksumValidator.ComputeCheckDigit(prefix);
        var synthetic = prefix + check;
        Check(GstChecksumValidator.IsValidGstin(synthetic), "Computed synthetic GSTIN must validate");
        Check(GstChecksumValidator.TryGetStateName(synthetic) == "Karnataka", "State 29 must map to Karnataka");

        var corrupted = synthetic[..14] + (check == 'A' ? 'B' : 'A');
        Check(!GstChecksumValidator.IsValidGstin(corrupted), "Corrupted check digit must fail validation");
    }

    private static void TestQrDecoder()
    {
        var seller = "29ABCDE1234F1Z" + GstChecksumValidator.ComputeCheckDigit("29ABCDE1234F1Z");
        var buyer = "27FGHIJ5678K1Z" + GstChecksumValidator.ComputeCheckDigit("27FGHIJ5678K1Z");
        var innerJson = JsonSerializer.Serialize(new
        {
            SellerGstin = seller,
            BuyerGstin = buyer,
            DocNo = "INV-2026-001",
            DocDt = "15/09/2026",
            DocTyp = "INV",
            TotInvVal = 1180.00m,
            ItemCnt = 1,
            Irn = "abc123irn"
        });
        var payloadObj = JsonSerializer.Serialize(new { data = innerJson });
        var b64Header = Convert.ToBase64String(System.Text.Encoding.UTF8.GetBytes("{\"alg\":\"RS256\"}")).TrimEnd('=').Replace('+', '-').Replace('/', '_');
        var b64Payload = Convert.ToBase64String(System.Text.Encoding.UTF8.GetBytes(payloadObj)).TrimEnd('=').Replace('+', '-').Replace('/', '_');
        var jwt = $"{b64Header}.{b64Payload}.sig";

        var qr = EInvoiceQrDecoder.TryDecode(["upi://pay?pa=test@upi", jwt]);
        Check(qr is { Detected: true }, "JWT QR must decode while ignoring upi://");
        Check(qr!.SellerGstin == seller && qr.BuyerGstin == buyer, "QR seller/buyer GSTIN mismatch");
        Check(qr.DocNo == "INV-2026-001" && qr.TotalValue == 1180.00m, "QR docNo/total mismatch");
    }

    private static void TestMathVerifierAndCreditNote()
    {
        var seller = "29ABCDE1234F1Z" + GstChecksumValidator.ComputeCheckDigit("29ABCDE1234F1Z");
        var buyer = "29KLMNO9876P1Z" + GstChecksumValidator.ComputeCheckDigit("29KLMNO9876P1Z");

        var res = new InvoiceExtractionResult
        {
            InvoiceNumber = "B-1001",
            InvoiceDate = "2026-09-17",
            Seller = new InvoicePartyInfo { Name = "Sample Supplier", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "Sample Buyer", Gstin = buyer },
            TaxableTotal = 1000m,
            CgstTotal = 90m,
            SgstTotal = 90m,
            CreditNoteTotal = 50m,
            RoundOff = 0m,
            InvoiceTotal = 1130m,
            Rows =
            [
                new InvoiceLineItem
                {
                    Description = "Test SKU",
                    HsnSac = "19053100",
                    Quantity = 10,
                    Rate = 100,
                    Taxable = 1000,
                    GstRate = 18,
                    Cgst = 90,
                    Sgst = 90,
                    LineTotal = 1180
                }
            ]
        };

        InvoiceMathVerifier.Verify(res);
        Check(res.Verification.IsBalanced, "Invoice with CreditNoteTotal must verify as balanced: " +
            string.Join("; ", res.Verification.Errors.Concat(res.Verification.Warnings)));
        Check(res.Status == "Verified", "Status should be Verified");
        Check(res.GstSlabs.Count == 1 && res.GstSlabs[0].GstRate == 18m, "Slab aggregation mismatch");
    }

    private static void TestWorkerPayloadConversion()
    {
        var seller = "29ABCDE1234F1Z" + GstChecksumValidator.ComputeCheckDigit("29ABCDE1234F1Z");
        var buyer = "29KLMNO9876P1Z" + GstChecksumValidator.ComputeCheckDigit("29KLMNO9876P1Z");

        var workerJson = JsonSerializer.Serialize(new
        {
            schema = "AAH-INVOICEVISION-WORKER-V1",
            engineUsed = "LightOnOCR-2-1B-P2",
            elapsedSec = 12.5,
            rawOcrText = "SAMPLE RAW TEXT",
            rawTablesHtml = new[] { "<table></table>" },
            renderedPageImages = Array.Empty<string>(),
            preprocessedImages = Array.Empty<string>(),
            canonical = new
            {
                seller = new { name = "Demo Seller", gstin = seller },
                buyer = new { name = "Demo Buyer", gstin = buyer },
                invoiceNumber = "INV-42",
                invoiceDate = "2026-10-01",
                documentType = "Tax Invoice",
                placeOfSupply = "Karnataka",
                reverseCharge = false,
                taxableTotal = 500.0,
                discountTotal = 0.0,
                cgstTotal = 45.0,
                sgstTotal = 45.0,
                igstTotal = 0.0,
                cessTotal = 0.0,
                creditNoteTotal = 0.0,
                roundOff = 0.0,
                invoiceTotal = 590.0,
                rows = new[]
                {
                    new
                    {
                        description = "Product One",
                        hsnSac = "3004",
                        quantity = 5.0,
                        unit = "PCS",
                        rate = 100.0,
                        discount = 0.0,
                        taxable = 500.0,
                        gstRate = 18.0,
                        cgst = 45.0,
                        sgst = 45.0,
                        igst = 0.0,
                        cess = 0.0,
                        lineTotal = 590.0
                    }
                },
                gstSlabs = new[]
                {
                    new { gstRate = 18.0, taxable = 500.0, cgst = 45.0, sgst = 45.0, igst = 0.0, cess = 0.0, combinedTax = 90.0 }
                }
            }
        });

        var req = new InvoiceExtractionRequest
        {
            RequestId = "req-1",
            ClientId = 9,
            ClientName = "Demo Buyer",
            ClientGstin = buyer,
            FinancialYear = "2026-27",
            DirectionHint = "Auto"
        };

        var res = InvoiceExtractionOrchestrator.ConvertWorkerPayloadToResult(
            workerJson,
            req,
            [
                new SourceFileDigest { Path = "page-001.jpg", Sha256 = "AAA", FileBytes = 10 },
                new SourceFileDigest { Path = "page-002.jpg", Sha256 = "BBB", FileBytes = 12 }
            ]);
        InvoiceMathVerifier.Verify(res);
        Check(res.Direction == "Purchase", $"Expected Direction=Purchase when ClientGstin==Buyer, got {res.Direction}");
        Check(res.Verification.IsBalanced && res.Rows.Count == 1, "Converted worker result should balance with 1 row");
        Check(res.SourceFiles.Count == 2 && res.SourceFiles[1].Sha256 == "BBB", "Expected multi-page SourceFiles preserved");
    }

    private static void TestExemptAndCaseRateInvoices()
    {
        var seller = "29ABCDE1234F1Z" + GstChecksumValidator.ComputeCheckDigit("29ABCDE1234F1Z");
        var buyer = "29KLMNO9876P1Z" + GstChecksumValidator.ComputeCheckDigit("29KLMNO9876P1Z");

        var exempt = new InvoiceExtractionResult
        {
            InvoiceNumber = "2948/26-27",
            InvoiceDate = "2026-11-02",
            Seller = new InvoicePartyInfo { Name = "Adarsh Papad Private Limited", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "Balaji Trading Co.", Gstin = buyer },
            TaxableTotal = 4200m,
            InvoiceTotal = 4200m,
            Rows =
            [
                new InvoiceLineItem
                {
                    Description = "Adarsh No 5 Plain Appalam",
                    HsnSac = "19059040",
                    Quantity = 150m,
                    Unit = "Packet",
                    Rate = 28.00m,
                    Taxable = 4200m,
                    GstRate = 0m,
                    LineTotal = 4200m
                }
            ]
        };
        InvoiceMathVerifier.Verify(exempt);
        Check(exempt.Verification.IsBalanced && exempt.Status == "Verified" && exempt.Verification.Score == 100,
            "0%-GST exempt bill should verify cleanly: " + string.Join("; ", exempt.Verification.Errors.Concat(exempt.Verification.Warnings)));

        var caseRate = new InvoiceExtractionResult
        {
            InvoiceNumber = "CKBIL260009771",
            InvoiceDate = "2026-11-07",
            Seller = new InvoicePartyInfo { Name = "VEERABHADRESHWARA ENTERPRISES", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "BALAJI TRADING CO", Gstin = buyer },
            TaxableTotal = 665.76m,
            CgstTotal = 16.64m,
            SgstTotal = 16.64m,
            RoundOff = -0.04m,
            InvoiceTotal = 699.00m,
            Rows =
            [
                new InvoiceLineItem
                {
                    Description = "CHIK EGG WH",
                    HsnSac = "33051090",
                    Quantity = 1m,
                    Unit = "CS",
                    Rate = 831.16m,
                    Discount = 165.40m,
                    Taxable = 665.76m,
                    GstRate = 5m,
                    Cgst = 16.64m,
                    Sgst = 16.64m,
                    LineTotal = 699.04m
                }
            ]
        };
        InvoiceMathVerifier.Verify(caseRate);
        Check(caseRate.Verification.IsBalanced && caseRate.Status == "Verified" && caseRate.Verification.Score == 100,
            "Case-unit effective rate invoice should verify cleanly: " + string.Join("; ", caseRate.Verification.Errors.Concat(caseRate.Verification.Warnings)));
    }

    private static void TestCliParsing()
    {
        var ext = LaunchOptions.Parse(["--extract", "C:\\temp\\req.json"]);
        Check(ext.ExtractRequestPath == "C:\\temp\\req.json", "Extract request path parse mismatch");

        var self = LaunchOptions.Parse(["--self-test", "--self-test-output", "C:\\temp\\out.txt"]);
        Check(self.SelfTest && self.SelfTestOutputPath == "C:\\temp\\out.txt", "Self-test parse mismatch");

        var review = LaunchOptions.Parse(["--client-id", "12", "--fy", "2026-27", "--scan-id", "SCAN-1", "--result", "C:\\temp\\res.json"]);
        Check(review.ClientId == 12 && review.FinancialYear == "2026-27" && review.ScanId == "SCAN-1" && review.ResultPath == "C:\\temp\\res.json",
            "Review options parse mismatch");

        var analyze = LaunchOptions.Parse(["--analyze", "C:\\temp\\analyze.json"]);
        Check(analyze.AnalyzeRequestPath == "C:\\temp\\analyze.json", "Analyze request path parse mismatch");
    }

    private static void TestSupplierMemoryAndAnalysisContracts()
    {
        var seller = "29ABCDE1234F1Z" + GstChecksumValidator.ComputeCheckDigit("29ABCDE1234F1Z");
        var buyer = "29KLMNO9876P1Z" + GstChecksumValidator.ComputeCheckDigit("29KLMNO9876P1Z");

        var workerJson = JsonSerializer.Serialize(new
        {
            schema = "AAH-INVOICEVISION-WORKER-V1",
            engineUsed = "LightOnOCR-2-1B-P2",
            elapsedSec = 8.4,
            rawOcrText = "TEST",
            rawTablesHtml = Array.Empty<string>(),
            renderedPageImages = Array.Empty<string>(),
            preprocessedImages = Array.Empty<string>(),
            supplierMemory = new
            {
                profileFound = true,
                gstin = seller,
                canonicalName = "LEARNED SUPPLIER PVT LTD",
                confirmedCount = 3,
                preferredDirection = "Purchase",
                preferredRecognitionMode = "Accounting Invoice",
                appliedRules = new[] { "Applied learned seller name 'LEARNED SUPPLIER PVT LTD'" }
            },
            canonical = new
            {
                seller = new { name = "LEARNED SUPPLIER PVT LTD", gstin = seller },
                buyer = new { name = "Demo Buyer", gstin = buyer },
                invoiceNumber = "INV-MEM-1",
                invoiceDate = "2026-11-26",
                documentType = "Tax Invoice",
                placeOfSupply = "Karnataka",
                reverseCharge = false,
                taxableTotal = 100.0,
                discountTotal = 0.0,
                cgstTotal = 9.0,
                sgstTotal = 9.0,
                igstTotal = 0.0,
                cessTotal = 0.0,
                creditNoteTotal = 0.0,
                roundOff = 0.0,
                invoiceTotal = 118.0,
                rows = new[]
                {
                    new
                    {
                        description = "Service",
                        hsnSac = "9983",
                        quantity = 1.0,
                        unit = "NOS",
                        rate = 100.0,
                        discount = 0.0,
                        taxable = 100.0,
                        gstRate = 18.0,
                        cgst = 9.0,
                        sgst = 9.0,
                        igst = 0.0,
                        cess = 0.0,
                        lineTotal = 118.0
                    }
                },
                gstSlabs = new[]
                {
                    new { gstRate = 18.0, taxable = 100.0, cgst = 9.0, sgst = 9.0, igst = 0.0, cess = 0.0, combinedTax = 18.0 }
                }
            }
        });

        var req = new InvoiceExtractionRequest
        {
            ClientId = 18,
            ClientGstin = buyer,
            FinancialYear = "2026-27",
            MemoryDbPath = "C:\\temp\\supplier_memory.db"
        };
        var roundTripReq = JsonSerializer.Deserialize<InvoiceExtractionRequest>(JsonSerializer.Serialize(req))!;
        Check(roundTripReq.MemoryDbPath == "C:\\temp\\supplier_memory.db", "MemoryDbPath round-trip mismatch");

        var res = InvoiceExtractionOrchestrator.ConvertWorkerPayloadToResult(workerJson, req, []);
        Check(res.SupplierMemory is { ProfileFound: true, ConfirmedCount: 3 } &&
              res.SupplierMemory.CanonicalName == "LEARNED SUPPLIER PVT LTD" &&
              res.SupplierMemory.AppliedRules.Count == 1,
            "SupplierMemory summary conversion mismatch");
    }

    private static void TestCgstSgstEqualityGate()
    {
        var seller = "29ABCDE1234F1Z" + GstChecksumValidator.ComputeCheckDigit("29ABCDE1234F1Z");
        var buyer = "29KLMNO9876P1Z" + GstChecksumValidator.ComputeCheckDigit("29KLMNO9876P1Z");

        var unequal = new InvoiceExtractionResult
        {
            InvoiceNumber = "A001532",
            InvoiceDate = "2026-10-29",
            Seller = new InvoicePartyInfo { Name = "SRI RAMA ENTERPRISES", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "BALAJI TRADING CO", Gstin = buyer },
            TaxableTotal = 2619.05m,
            CgstTotal = 65.48m,
            SgstTotal = 65.47m,
            InvoiceTotal = 2750.00m,
            Rows =
            [
                new InvoiceLineItem
                {
                    Description = "CHILLY PW", HsnSac = "090422", Quantity = 10m, Rate = 261.90m,
                    Taxable = 2619.05m, GstRate = 5m, Cgst = 65.48m, Sgst = 65.47m, LineTotal = 2750.00m
                }
            ]
        };
        InvoiceMathVerifier.Verify(unequal);
        Check(!unequal.Verification.IsBalanced && unequal.Status == "ReviewRequired",
            "Expected unequal CGST (65.48) vs SGST (65.47) to fail strict equality gate.");

        unequal.CgstTotal = 65.48m;
        unequal.SgstTotal = 65.48m;
        unequal.RoundOff = -0.01m;
        unequal.Rows[0].Cgst = 65.48m;
        unequal.Rows[0].Sgst = 65.48m;
        unequal.Rows[0].LineTotal = 2750.01m;
        InvoiceMathVerifier.Verify(unequal);
        Check(unequal.Verification.IsBalanced && unequal.Status == "Verified",
            "Expected equal CGST (65.48) == SGST (65.48) to verify cleanly.");
    }

    private static void TestStrictAuditAndWorkerBlockingGates()
    {
        var seller = "29ABCDE1234F1Z" + GstChecksumValidator.ComputeCheckDigit("29ABCDE1234F1Z");
        var buyer = "29KLMNO9876P1Z" + GstChecksumValidator.ComputeCheckDigit("29KLMNO9876P1Z");

        // 1. Inclusive Qty*Rate-Disc == LineTotal (e.g. Metro 0% + 5%) must balance cleanly
        var metroLike = new InvoiceExtractionResult
        {
            InvoiceNumber = "29M3100003173160",
            InvoiceDate = "2026-11-03",
            Seller = new InvoicePartyInfo { Name = "Metro Cash and Carry India Limited", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "BALAJI TRADING CO.", Gstin = buyer },
            TaxableTotal = 13393.80m,
            CgstTotal = 236.52m,
            SgstTotal = 236.52m,
            InvoiceTotal = 13866.84m,
            Rows =
            [
                new InvoiceLineItem { Description = "Atta 1kg", HsnSac = "11010000", Quantity = 30m, Rate = 75m, Discount = 341.70m, Taxable = 1817.42m, GstRate = 5m, Cgst = 45.44m, Sgst = 45.44m, LineTotal = 1908.30m },
                new InvoiceLineItem { Description = "Atta 10kg", HsnSac = "11010000", Quantity = 15m, Rate = 666m, Discount = 1964.55m, Taxable = 7643.29m, GstRate = 5m, Cgst = 191.08m, Sgst = 191.08m, LineTotal = 8025.45m },
                new InvoiceLineItem { Description = "Maida 30kg", HsnSac = "11010000", Quantity = 3m, Rate = 1620m, Discount = 926.91m, Taxable = 3933.09m, GstRate = 0m, Cgst = 0m, Sgst = 0m, LineTotal = 3933.09m }
            ]
        };
        InvoiceMathVerifier.Verify(metroLike);
        Check(metroLike.Verification.IsBalanced && !metroLike.Rows.Any(r => r.MathStatus == "Mismatch"),
            "Tax-inclusive Metro-like rows must balance cleanly: " + string.Join("; ", metroLike.Verification.Errors.Concat(metroLike.Verification.Warnings)));

        // 2. Non-zero tax on 0% GST rate must fail
        var zeroRateWithTax = new InvoiceExtractionResult
        {
            InvoiceNumber = "BAD-01",
            InvoiceDate = "2026-11-03",
            Seller = new InvoicePartyInfo { Name = "Bad Supplier", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "Buyer", Gstin = buyer },
            TaxableTotal = 100m,
            CgstTotal = 2.50m,
            SgstTotal = 2.50m,
            InvoiceTotal = 105.00m,
            Rows = [new InvoiceLineItem { Description = "Item", Quantity = 1m, Rate = 100m, Taxable = 100m, GstRate = 0m, Cgst = 2.50m, Sgst = 2.50m, LineTotal = 105m }]
        };
        InvoiceMathVerifier.Verify(zeroRateWithTax);
        Check(!zeroRateWithTax.Verification.IsBalanced && zeroRateWithTax.Status == "ReviewRequired",
            "0% GST rate carrying non-zero tax must fail strict verification.");

        // 3. Row tax sum mismatching header tax total must fail
        var rowHeaderMismatch = new InvoiceExtractionResult
        {
            InvoiceNumber = "BAD-02",
            InvoiceDate = "2026-11-03",
            Seller = new InvoicePartyInfo { Name = "Bad Supplier", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "Buyer", Gstin = buyer },
            TaxableTotal = 100m,
            CgstTotal = 9.00m,
            SgstTotal = 9.00m,
            InvoiceTotal = 118.00m,
            Rows = [new InvoiceLineItem { Description = "Item", Quantity = 1m, Rate = 100m, Taxable = 100m, GstRate = 5m, Cgst = 2.50m, Sgst = 2.50m, LineTotal = 105m }]
        };
        InvoiceMathVerifier.Verify(rowHeaderMismatch);
        Check(!rowHeaderMismatch.Verification.IsBalanced && rowHeaderMismatch.Status == "ReviewRequired",
            "Row CGST/SGST sum mismatch against header totals must fail strict verification.");

        // 4. Worker audit.blocking_issues must block even if numeric fields look internally consistent
        var blockingPayload = JsonSerializer.Serialize(new
        {
            schema = "AAH-INVOICEVISION-WORKER-V1",
            engineUsed = "LightOnOCR-2-1B-P2",
            elapsedSec = 10.0,
            canonical = new
            {
                seller = new { name = "Truncated Seller", gstin = seller },
                buyer = new { name = "Buyer", gstin = buyer },
                invoiceNumber = "TR-01",
                invoiceDate = "2026-11-03",
                documentType = "Tax Invoice",
                taxableTotal = 100.0,
                cgstTotal = 9.0,
                sgstTotal = 9.0,
                invoiceTotal = 118.0,
                rows = new[] { new { description = "Item", hsnSac = "19053100", quantity = 1.0, unit = "PCS", rate = 100.0, discount = 0.0, taxable = 100.0, gstRate = 18.0, cgst = 9.0, sgst = 9.0, igst = 0.0, cess = 0.0, lineTotal = 118.0 } }
            },
            audit = new
            {
                fully_balanced = false,
                blocking_issues = new[] { "OCR output was truncated mid-table before end of invoice." }
            }
        });
        var conv = InvoiceExtractionOrchestrator.ConvertWorkerPayloadToResult(
            blockingPayload,
            new InvoiceExtractionRequest { ClientId = 18, ClientGstin = buyer, FinancialYear = "2026-27" },
            []);
        Check(!conv.Verification.IsBalanced && conv.Status == "ReviewRequired",
            "Worker audit.blocking_issues must force Status=ReviewRequired and IsBalanced=false.");
        InvoiceMathVerifier.Verify(conv);
        Check(!conv.Verification.IsBalanced && conv.Status == "ReviewRequired",
            "InvoiceMathVerifier.Verify must preserve WorkerBlockingIssues.");

        // 5. Row where unit rate OCR differs (e.g. Nandi 5.28 vs 8.28) but Taxable+Tax==LineTotal and 5% GST math passes must balance
        var nandiRateSlip = new InvoiceExtractionResult
        {
            InvoiceNumber = "E75422",
            InvoiceDate = "2026-10-30",
            Seller = new InvoicePartyInfo { Name = "NANDI MARKETING", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "BALAJI TRADING CO.", Gstin = buyer },
            TaxableTotal = 491.95m,
            CgstTotal = 12.30m,
            SgstTotal = 12.30m,
            InvoiceTotal = 516.55m,
            Rows =
            [
                new InvoiceLineItem
                {
                    Description = "RED LAB LEAF E BLEND",
                    HsnSac = "09023010",
                    Quantity = 60m,
                    Rate = 5.28m,
                    Discount = 4.97m,
                    Taxable = 491.95m,
                    GstRate = 5m,
                    Cgst = 12.30m,
                    Sgst = 12.30m,
                    LineTotal = 516.55m
                }
            ]
        };
        InvoiceMathVerifier.Verify(nandiRateSlip);
        Check(nandiRateSlip.Verification.IsBalanced && nandiRateSlip.Status == "Verified",
            "Line-sum and GST-rate balanced row must not fail on unit-rate slip alone: " +
            string.Join("; ", nandiRateSlip.Verification.Errors.Concat(nandiRateSlip.Verification.Warnings)));

        // 6. Zero-value promotional/free row (Qty=0 or Rate=0, Taxable=0, LineTotal=0) must verify cleanly without 'Missing taxable amount'
        var freePromoBill = new InvoiceExtractionResult
        {
            InvoiceNumber = "I/26-27/047899",
            InvoiceDate = "2026-10-31",
            Seller = new InvoicePartyInfo { Name = "SRI GANGADHARESHWARA ENTERPRISE", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "BALAJI TRADING CO", Gstin = buyer },
            TaxableTotal = 1516.46m,
            CgstTotal = 37.91m,
            SgstTotal = 37.91m,
            InvoiceTotal = 1592.28m,
            Rows =
            [
                new InvoiceLineItem
                {
                    Description = "AASHIRVAAD ATTA 2KG",
                    HsnSac = "11010000",
                    Quantity = 1m,
                    Rate = 1516.46m,
                    Taxable = 1516.46m,
                    GstRate = 5m,
                    Cgst = 37.91m,
                    Sgst = 37.91m,
                    LineTotal = 1592.28m
                },
                new InvoiceLineItem
                {
                    Description = "AASHIVD SALT 1KG (FREE SCHEME)",
                    HsnSac = "25010010",
                    Quantity = 0m,
                    Rate = 0m,
                    Taxable = 0m,
                    GstRate = 0m,
                    Cgst = 0m,
                    Sgst = 0m,
                    LineTotal = 0m
                }
            ]
        };
        InvoiceMathVerifier.Verify(freePromoBill);
        Check(freePromoBill.Verification.IsBalanced && freePromoBill.Status == "Verified" && freePromoBill.Rows[1].MathStatus == "OK",
            "Zero-value free promotional row must verify cleanly: " +
            string.Join("; ", freePromoBill.Verification.Errors.Concat(freePromoBill.Verification.Warnings)));
    }

    private static void TestQrFreeItemCountTolerance()
    {
        var seller = "29ABCDE1234F1Z" + GstChecksumValidator.ComputeCheckDigit("29ABCDE1234F1Z");
        var buyer = "29KLMNO9876P1Z" + GstChecksumValidator.ComputeCheckDigit("29KLMNO9876P1Z");

        var res = new InvoiceExtractionResult
        {
            InvoiceNumber = "SR4A512077",
            InvoiceDate = "2026-10-15",
            Seller = new InvoicePartyInfo { Name = "ANVI MARKETING", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "BALAJI TRADING CO", Gstin = buyer },
            TaxableTotal = 9435.23m,
            CgstTotal = 235.89m,
            SgstTotal = 235.89m,
            RoundOff = -0.01m,
            InvoiceTotal = 9907.00m,
            QrEvidence = new EInvoiceQrInfo
            {
                Detected = true,
                SellerGstin = seller,
                BuyerGstin = buyer,
                DocNo = "SR4A512077",
                TotalValue = 9907.01m,
                ItemCount = 9
            },
            Rows =
            [
                new InvoiceLineItem
                {
                    Description = "Colgate Dental Cream",
                    HsnSac = "33061020",
                    Quantity = 10m,
                    Rate = 943.523m,
                    Taxable = 9435.23m,
                    GstRate = 5m,
                    Cgst = 235.89m,
                    Sgst = 235.89m,
                    LineTotal = 9907.01m
                }
            ]
        };

        InvoiceMathVerifier.Verify(res);
        Check(res.Verification.IsBalanced && res.Status == "Verified" && res.Verification.Warnings.Count == 0,
            "Balanced invoice with extra zero-value free QR items must verify cleanly: " +
            string.Join("; ", res.Verification.Errors.Concat(res.Verification.Warnings)));
    }

    private static void TestInvoiceLineItemNotifyPropertyChanged()
    {
        var item = new InvoiceLineItem
        {
            LineNumber = 1,
            Description = "Old Item",
            Taxable = 100m,
            GstRate = 18m,
            Cgst = 9m,
            Sgst = 9m,
            LineTotal = 118m
        };
        var changed = new List<string>();
        item.PropertyChanged += (_, args) =>
        {
            if (!string.IsNullOrEmpty(args.PropertyName))
                changed.Add(args.PropertyName);
        };
        item.Taxable = 200m;
        item.Cgst = 18m;
        item.Sgst = 18m;
        item.LineTotal = 236m;
        item.MathStatus = "OK";
        Check(changed.Contains(nameof(InvoiceLineItem.Taxable)) &&
              changed.Contains(nameof(InvoiceLineItem.Cgst)) &&
              changed.Contains(nameof(InvoiceLineItem.Sgst)) &&
              changed.Contains(nameof(InvoiceLineItem.LineTotal)) &&
              changed.Contains(nameof(InvoiceLineItem.MathStatus)),
            "Expected INotifyPropertyChanged notifications on editable InvoiceLineItem properties.");
    }

    private static void TestAgentCalculationEngineAndAddressPanMapping()
    {
        var seller = "29ABCDE1234F1Z" + GstChecksumValidator.ComputeCheckDigit("29ABCDE1234F1Z");
        var buyer = "29KLMNO9876P1Z" + GstChecksumValidator.ComputeCheckDigit("29KLMNO9876P1Z");

        // 1. Nilgiri scenario: Exclusive <-> Inclusive round-trip from OcrBaseAmount without compounding
        var res = new InvoiceExtractionResult
        {
            InvoiceNumber = "NIL-100",
            InvoiceDate = "2026-11-30",
            TaxBasis = "Exclusive",
            Seller = new InvoicePartyInfo { Name = "Nilgiri Distributors", Gstin = seller, Address = "12 MG Road, Bengaluru 560001", Pincode = "560001" },
            Buyer = new InvoicePartyInfo { Name = "Balaji Trading Co.", Gstin = buyer },
            InvoiceTotal = 1180m,
            Rows =
            [
                new InvoiceLineItem
                {
                    LineNumber = 1,
                    Description = "Sample Item",
                    HsnSac = "1905",
                    Taxable = 1000m,
                    OcrBaseAmount = 1000m,
                    GstRate = 18m,
                    Cgst = 90m,
                    Sgst = 90m,
                    LineTotal = 1180m
                }
            ]
        };
        AgentCalculationEngine.BuildOrRefreshAgentViews(res);
        Check(res.AgentRegions.Count == 10, $"Expected 10 agent views, got {res.AgentRegions.Count}");
        Check(!string.IsNullOrWhiteSpace(res.Seller.Pan) && res.Seller.Pan == "ABCDE1234F", "Seller PAN should be derived from GSTIN");

        // Switch to Inclusive then back to Exclusive -> must return cleanly to 1000 + 90 + 90 = 1180
        AgentCalculationEngine.RecalculateFromOcrBase(res, "Inclusive");
        Check(res.TaxBasis == "Inclusive" && Math.Abs(res.Rows[0].LineTotal - 1000m) <= 0.01m, "Inclusive mode should treat OcrBaseAmount 1000 as gross");
        AgentCalculationEngine.RecalculateFromOcrBase(res, "Exclusive");
        Check(res.TaxBasis == "Exclusive" && res.TaxableTotal == 1000m && res.CgstTotal == 90m && res.SgstTotal == 90m && res.Verification.IsBalanced,
            "Switching back to Exclusive must restore exact 1000 taxable + 180 GST without drift");

        // 2. Explicit 0% override locks rate and zeroes tax
        AgentCalculationEngine.SetRowGstRate(res, 0, 0m, lockRate: true);
        res.InvoiceTotal = 1000m;
        AgentCalculationEngine.RecalculateFromOcrBase(res);
        Check(res.Rows[0].GstRate == 0m && res.Rows[0].LockGstRate && res.CgstTotal == 0m && res.SgstTotal == 0m && res.Verification.IsBalanced,
            "0% locked rate must keep tax at 0.00 and pass verification");

        // 3. Multi-row merge + FreeZeroValue / IgnoredSummary classification
        var mergeRes = new InvoiceExtractionResult
        {
            InvoiceNumber = "MRG-1",
            InvoiceDate = "2026-11-30",
            TaxBasis = "Exclusive",
            Seller = new InvoicePartyInfo { Name = "Seller", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "Buyer", Gstin = buyer },
            InvoiceTotal = 1050m,
            Rows =
            [
                new InvoiceLineItem { LineNumber = 1, Description = "Ragi", HsnSac = "1102", Taxable = 1000m, OcrBaseAmount = 1000m, GstRate = 5m, Cgst = 25m, Sgst = 25m, LineTotal = 1050m },
                new InvoiceLineItem { LineNumber = 2, Description = "Flour 5kg", Taxable = 0m, OcrBaseAmount = 0m, GstRate = 0m, LineTotal = 0m },
                new InvoiceLineItem { LineNumber = 3, Description = "Scheme Promo", Taxable = 10m, OcrBaseAmount = 10m, GstRate = 0m, LineTotal = 10m },
                new InvoiceLineItem { LineNumber = 4, Description = "SubTotal Junk", Taxable = 1000m, OcrBaseAmount = 1000m, GstRate = 0m, LineTotal = 1000m }
            ]
        };
        Check(AgentCalculationEngine.MergeRows(mergeRes, [0, 1]), "MergeRows should merge continuation row");
        Check(mergeRes.Rows.Count == 3 && mergeRes.Rows[0].Description.Contains("Flour 5kg", StringComparison.Ordinal), "Merged description must combine lines");
        AgentCalculationEngine.SetRowKind(mergeRes, 1, "FreeZeroValue");
        AgentCalculationEngine.SetRowKind(mergeRes, 2, "IgnoredSummary");
        Check(mergeRes.Verification.IsBalanced && mergeRes.TaxableTotal == 1000m && mergeRes.InvoiceTotal == 1050m,
            "FreeZeroValue + IgnoredSummary must balance invoice at 1050: " + string.Join("; ", mergeRes.Verification.Errors.Concat(mergeRes.Verification.Warnings)));

        // 4. Worker payload round-trip maps seller address/pan/pincode & agentRegions
        var wJson = JsonSerializer.Serialize(new
        {
            engineUsed = "LightOnOCR-2-1B-P2",
            elapsedSec = 1.5,
            qrInfo = new { },
            agentRegions = new[]
            {
                new { agentName = "supplier_identity", displayName = "Supplier", pageIndex = 0, x1 = 0.05, y1 = 0.05, x2 = 0.50, y2 = 0.25, passed = true, summary = "OK" }
            },
            canonical = new
            {
                documentType = "Tax Invoice",
                invoiceNumber = "INV-99",
                invoiceDate = "2026-11-30",
                taxBasis = "Exclusive",
                seller = new { name = "ABC FOODS", gstin = seller, address = "44 Bazaar St, Mysuru 570001", pan = "ABCDE1234F", pincode = "570001" },
                buyer = new { name = "BALAJI", gstin = buyer },
                taxableTotal = 100m,
                cgstTotal = 0m,
                sgstTotal = 0m,
                igstTotal = 0m,
                invoiceTotal = 100m,
                rows = new[]
                {
                    new { description = "GRAIN", hsnSac = "1001", taxable = 100m, ocrBaseAmount = 100m, gstRate = 0m, ocrRawGstRate = 0m, gstRateSource = "explicit_zero", lockGstRate = true, rowKind = "Item", lineTotal = 100m }
                }
            }
        });
        var conv = InvoiceExtractionOrchestrator.ConvertWorkerPayloadToResult(wJson, new InvoiceExtractionRequest { ClientGstin = buyer }, []);
        InvoiceMathVerifier.Verify(conv);
        AgentCalculationEngine.BuildOrRefreshAgentViews(conv);
        Check(conv.Seller.Address == "44 Bazaar St, Mysuru 570001" && conv.Seller.Pincode == "570001" && conv.Seller.Pan == "ABCDE1234F", "Converted Seller Address/PIN/PAN mismatch");
        Check(conv.Rows[0].LockGstRate && conv.Rows[0].GstRateSource == "explicit_zero", "Explicit 0% metadata must round-trip");
        Check(conv.AgentRegions.Any(r => r.AgentName == "supplier_identity" && Math.Abs(r.X1 - 0.05) < 0.001 && r.HasRegion), "AgentRegion coordinates & HasRegion must round-trip");
        Check(conv.AgentRegions.Where(r => r.AgentName != "supplier_identity").All(r => !r.HasRegion && r.X1 == 0.0 && r.X2 == 0.0),
            "Unlocated agents created by BuildOrRefreshAgentViews must have HasRegion=false and zero fabricated box coordinates");

        // 5. Real Engine/Sub-Agent/Child-Agent provenance fields + HasRegion/IsUserDrawn round-trip cleanly
        var provJson = JsonSerializer.Serialize(new
        {
            engineUsed = "LightOnOCR-2-1B-P2",
            elapsedSec = 2.1,
            qrInfo = new { },
            agentRegions = new object[]
            {
                new
                {
                    agentName = "line_items",
                    displayName = "Line Items & Table",
                    pageIndex = 0,
                    x1 = 0.05,
                    y1 = 0.30,
                    x2 = 0.90,
                    y2 = 0.60,
                    hasRegion = true,
                    isUserDrawn = true,
                    passed = true,
                    summary = "1 item",
                    sourceEngine = "LightOnOCR-2-1B-P2",
                    extractedBy = "LightOnOCR-2-1B-P2",
                    subAgent = "line_items (Category Sub-Agent)",
                    childAgent = "audit_line_items [PASS · 0.05ms]",
                    provenanceChain = "Engine: LightOnOCR-2-1B-P2 -> Sub-Agent: line_items (Category Sub-Agent) -> Child Audit: audit_line_items [PASS · 0.05ms]",
                    detectedOrientationDeg = 270
                },
                new
                {
                    agentName = "qr_authority",
                    displayName = "NIC e-Invoice QR",
                    pageIndex = 0,
                    x1 = 0.0,
                    y1 = 0.0,
                    x2 = 0.0,
                    y2 = 0.0,
                    hasRegion = false,
                    isUserDrawn = false,
                    passed = true,
                    summary = "No QR",
                    sourceEngine = "Not Detected",
                    extractedBy = "Not Detected",
                    subAgent = "qr_authority (Parser Fallback)",
                    childAgent = "audit_qr_authority [Not Run]",
                    provenanceChain = string.Empty
                }
            },
            canonical = new
            {
                documentType = "Tax Invoice",
                invoiceNumber = "INV-100",
                invoiceDate = "2026-12-01",
                taxBasis = "Exclusive",
                seller = new { name = "ABC FOODS", gstin = seller },
                buyer = new { name = "BALAJI", gstin = buyer },
                taxableTotal = 100m,
                invoiceTotal = 100m,
                rows = new[] { new { description = "ITEM", hsnSac = "1001", taxable = 100m, gstRate = 0m, lineTotal = 100m } }
            }
        });
        var provConv = InvoiceExtractionOrchestrator.ConvertWorkerPayloadToResult(provJson, new InvoiceExtractionRequest { ClientGstin = buyer }, []);
        AgentCalculationEngine.BuildOrRefreshAgentViews(provConv);
        var liBox = provConv.AgentRegions.First(r => r.AgentName == "line_items");
        var qrBox = provConv.AgentRegions.First(r => r.AgentName == "qr_authority");
        Check(liBox.HasRegion && liBox.IsUserDrawn, "line_items HasRegion/IsUserDrawn must round-trip");
        Check(liBox.ExtractedBy == "LightOnOCR-2-1B-P2" && liBox.SubAgent.Contains("Category Sub-Agent") && liBox.ChildAgent.Contains("audit_line_items [PASS"),
            "Real provenance fields must be preserved without overwriting");
        Check(liBox.DetectedOrientationDeg == 270, "DetectedOrientationDeg must round-trip cleanly");
        Check(!qrBox.HasRegion && qrBox.ExtractedBy == "Not Detected", "Absent QR must stay HasRegion=false and Not Detected");

        // 6. e-Invoice IRN, AckNo, and AckDate map cleanly both from QR+OCR and from OCR fallback alone
        var ocrOnlyIrnJson = JsonSerializer.Serialize(new
        {
            engineUsed = "LightOnOCR-2-1B-P2",
            elapsedSec = 1.9,
            qrInfo = new { },
            canonical = new
            {
                documentType = "Tax Invoice",
                invoiceNumber = "CF/26-27/1681",
                invoiceDate = "2026-10-09",
                irn = "08e18bddcda8294c0a2dc5122dbd5c5b05e2ba37246e3cb53e8726529a2e91a1",
                ackNo = "112632897763375",
                ackDate = "2026-10-09",
                taxBasis = "Inclusive",
                seller = new { name = "NILGIRI COFFEE", gstin = seller },
                buyer = new { name = "BALAJI", gstin = buyer },
                taxableTotal = 100m,
                invoiceTotal = 100m,
                rows = new[] { new { description = "COFFEE", hsnSac = "090111", taxable = 100m, gstRate = 0m, lineTotal = 100m } }
            }
        });
        var einvOcrOnly = InvoiceExtractionOrchestrator.ConvertWorkerPayloadToResult(ocrOnlyIrnJson, new InvoiceExtractionRequest { ClientGstin = buyer }, []);
        AgentCalculationEngine.BuildOrRefreshAgentViews(einvOcrOnly);
        Check(einvOcrOnly.Irn == "08e18bddcda8294c0a2dc5122dbd5c5b05e2ba37246e3cb53e8726529a2e91a1", "Top-level OCR-only IRN must round-trip");
        Check(einvOcrOnly.AckNo == "112632897763375" && einvOcrOnly.AckDate == "2026-10-09", "AckNo and AckDate must round-trip");
        var qrAgentOcrOnly = einvOcrOnly.AgentRegions.First(r => r.AgentName == "qr_authority");
        Check(qrAgentOcrOnly.Properties.TryGetValue("irn", out var propIrn) && propIrn == einvOcrOnly.Irn, "qr_authority agent properties must include OCR-fallback IRN");

        // 7. Confirmation-staged PendingLearnedLabels & SkippedConflictLabels round-trip cleanly
        var pendingJson = JsonSerializer.Serialize(new
        {
            engineUsed = "LightOnOCR-2-1B-P2+UserRegionReOCR",
            elapsedSec = 2.5,
            qrInfo = new { },
            pendingLearnedLabels = new[]
            {
                new
                {
                    agentName = "discount_charges",
                    fieldRole = "disc",
                    labelText = "Total Sch(INR)",
                    labelNorm = "totalschinr",
                    userHint = "Scheme discount",
                    discountMode = "PreTax",
                    source = "user_region_reocr"
                }
            },
            skippedConflictLabels = new[]
            {
                new
                {
                    labelText = "Net Payable Amt (INR)",
                    requestedAgent = "discount_charges",
                    ownerAgent = "totals_words",
                    reason = "genuine_peer_owner_conflict"
                }
            },
            canonical = new
            {
                documentType = "Tax Invoice",
                invoiceNumber = "2603004307",
                invoiceDate = "2026-10-08",
                taxBasis = "Exclusive",
                seller = new { name = "SIDDAGANGA AGENCIES", gstin = seller },
                buyer = new { name = "BALAJI", gstin = buyer },
                taxableTotal = 538.06m,
                cgstTotal = 48.43m,
                sgstTotal = 48.43m,
                roundOff = 0.08m,
                invoiceTotal = 635.00m,
                rows = new[] { new { description = "SAH MEN", hsnSac = "33049910", discount = 16.64m, taxable = 538.06m, gstRate = 18m, cgst = 48.43m, sgst = 48.43m, lineTotal = 635.00m } }
            }
        });
        var pendingConv = InvoiceExtractionOrchestrator.ConvertWorkerPayloadToResult(pendingJson, new InvoiceExtractionRequest { ClientGstin = buyer }, []);
        Check(pendingConv.PendingLearnedLabels.Count == 1 && pendingConv.PendingLearnedLabels[0].LabelText == "Total Sch(INR)",
            "PendingLearnedLabels must round-trip cleanly from worker JSON");
        Check(pendingConv.SkippedConflictLabels.Count == 1 && pendingConv.SkippedConflictLabels[0].OwnerAgent == "totals_words",
            "SkippedConflictLabels must round-trip cleanly from worker JSON");

        // 8. v2.10.9: Separate discount_charges & round_off (10 default agents), PreTax vs PostTax DiscountMode recalculation, and multi-box preservation
        var sepRes = new InvoiceExtractionResult
        {
            DocumentType = "Tax Invoice",
            InvoiceNumber = "SID-2603004307",
            InvoiceDate = "2026-10-08",
            TaxBasis = "Exclusive",
            DiscountMode = "PreTax",
            InvoiceDiscount = 16.64m,
            RoundOff = 0.08m,
            InvoiceTotal = 635.00m,
            Seller = new InvoicePartyInfo { Name = "SIDDAGANGA AGENCIES", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "BALAJI TRADING CO", Gstin = buyer },
            Rows =
            [
                new InvoiceLineItem
                {
                    LineNumber = 1,
                    Description = "SAH MEN BR.CHARGE",
                    HsnSac = "33049910",
                    Quantity = 72m,
                    Rate = 7.70m,
                    OcrBaseAmount = 554.70m,
                    Taxable = 554.70m,
                    GstRate = 18m,
                    LockGstRate = true,
                    Cgst = 49.92m,
                    Sgst = 49.92m,
                    LineTotal = 654.54m
                }
            ]
        };
        AgentCalculationEngine.RecalculateFromOcrBase(sepRes);
        Check(sepRes.AgentRegions.Count == 10, $"Expected 10 separated agent views, got {sepRes.AgentRegions.Count}");
        Check(sepRes.AgentRegions.Any(r => r.AgentName == "discount_charges") && sepRes.AgentRegions.Any(r => r.AgentName == "round_off"),
            "Both discount_charges and round_off agents must exist separately");
        Check(Math.Abs(sepRes.TaxableTotal - 538.06m) <= 0.02m && Math.Abs(sepRes.CgstTotal - 48.43m) <= 0.02m && Math.Abs(sepRes.SgstTotal - 48.43m) <= 0.02m,
            $"PreTax InvoiceDiscount 16.64 should reduce Taxable=538.06, CGST=48.43, SGST=48.43 (got Tax={sepRes.TaxableTotal}, CGST={sepRes.CgstTotal})");
        var twPre = sepRes.AgentRegions.First(r => r.AgentName == "totals_words");
        Check(twPre.Passed, $"PreTax totals_words must PASS at printed 635.00, got Issue={twPre.IssueText}");

        sepRes.DiscountMode = "PostTax";
        AgentCalculationEngine.RecalculateFromOcrBase(sepRes);
        Check(Math.Abs(sepRes.TaxableTotal - 554.70m) <= 0.02m && Math.Abs(sepRes.CgstTotal - 49.92m) <= 0.02m,
            $"PostTax InvoiceDiscount must leave Taxable=554.70 and CGST=49.92 untouched (got Tax={sepRes.TaxableTotal}, CGST={sepRes.CgstTotal})");
        var twPost = sepRes.AgentRegions.First(r => r.AgentName == "totals_words");
        Check(twPost.Properties["calculatedTotal"] == "637.98",
            $"PostTax calculatedTotal must reflect Taxable+Tax-PostTaxDisc+RO=637.98, got {twPost.Properties["calculatedTotal"]}");

        sepRes.AgentRegions.Add(new AgentRegionBox
        {
            AgentName = "discount_charges",
            DisplayName = "Discounts & Scheme",
            RegionId = "dc_box_extra",
            PageIndex = 0,
            X1 = 0.25,
            Y1 = 0.55,
            X2 = 0.45,
            Y2 = 0.65,
            HasRegion = true,
            IsUserDrawn = true
        });
        AgentCalculationEngine.BuildOrRefreshAgentViews(sepRes);
        Check(sepRes.AgentRegions.Count(r => r.AgentName == "discount_charges") == 2,
            $"Multi-box BuildOrRefreshAgentViews must preserve multiple boxes per agent (got {sepRes.AgentRegions.Count(r => r.AgentName == "discount_charges")})");

        // 9. v2.10.10: Legacy combined v2.10.8 "Discounts & Round Off" box migrates cleanly to round_off when only RoundOff exists
        var migRes = new InvoiceExtractionResult
        {
            DocumentType = "Tax Invoice",
            InvoiceNumber = "MIG-01",
            TaxBasis = "Exclusive",
            DiscountTotal = 0m,
            InvoiceDiscount = 0m,
            RoundOff = 0.08m,
            InvoiceTotal = 100.08m,
            Seller = new InvoicePartyInfo { Name = "S", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "B", Gstin = buyer },
            AgentRegions =
            [
                new AgentRegionBox
                {
                    RegionId = "discount_charges#1",
                    AgentName = "discount_charges",
                    DisplayName = "Discounts & Round Off",
                    PageIndex = 0,
                    X1 = 0.426,
                    Y1 = 0.596,
                    X2 = 0.458,
                    Y2 = 0.902,
                    HasRegion = true,
                    Properties = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
                    {
                        ["invoiceDiscount"] = "0.00",
                        ["roundOff"] = "0.08",
                        ["zoneMethod"] = "agent_emitted"
                    }
                }
            ]
        };
        AgentCalculationEngine.BuildOrRefreshAgentViews(migRes);
        var migDisc = migRes.AgentRegions.First(r => r.AgentName == "discount_charges");
        var migRo = migRes.AgentRegions.First(r => r.AgentName == "round_off");
        Check(!migDisc.HasRegion && migDisc.DisplayName == "Discounts & Scheme",
            $"Legacy combined discount box with 0 discount must clear and normalize title, got Has={migDisc.HasRegion}, Name={migDisc.DisplayName}");
        Check(migRo.HasRegion && Math.Abs(migRo.X1 - 0.426) < 0.001 && migRo.DisplayName == "Round Off",
            $"Legacy combined Round Off box must migrate onto round_off agent, got Has={migRo.HasRegion}, X1={migRo.X1}");
    }

    private static void TestV21011AuditFixes()
    {
        var seller = "29AEIPK0028E1Z" + GstChecksumValidator.ComputeCheckDigit("29AEIPK0028E1Z");
        var client = "29ABZPB5530G1Z" + GstChecksumValidator.ComputeCheckDigit("29ABZPB5530G1Z");

        var workerJson = JsonSerializer.Serialize(new
        {
            engineUsed = "LightOnOCR-2-1B-P2",
            elapsedSec = 1.5,
            qrInfo = new { },
            supplierMemory = new
            {
                profileFound = true,
                gstin = seller,
                canonicalName = "Sree General Agencies",
                confirmedCount = 11,
                preferredDirection = "Purchase",
                preferredRecognitionMode = "Accounting Invoice",
                appliedRules = Array.Empty<string>()
            },
            canonical = new
            {
                documentType = "Bill of Supply",
                invoiceNumber = "IN14461427005156",
                invoiceDate = "2026-09-08",
                taxBasis = "Exclusive",
                seller = new { name = "Sree General Agencies", gstin = seller, pan = "" },
                buyer = new { name = "BALAJI TRADERS BH", gstin = "", pan = seller[2..12] },
                taxableTotal = 884.52m,
                cgstTotal = 22.11m,
                sgstTotal = 22.11m,
                roundOff = 0.26m,
                invoiceTotal = 929.00m,
                rows = new[] { new { description = "KD Green", quantity = 12m, rate = 73.71m, taxable = 884.52m, gstRate = 5m, cgst = 22.11m, sgst = 22.11m, lineTotal = 928.75m } }
            }
        });
        var conv = InvoiceExtractionOrchestrator.ConvertWorkerPayloadToResult(workerJson, new InvoiceExtractionRequest { ClientGstin = client }, []);
        Check(conv.DocumentType == "Tax Invoice", $"Bill of Supply with CGST/SGST > 0 must upgrade to Tax Invoice (got {conv.DocumentType})");
        Check(conv.Direction == "Purchase", $"URP buyer with confirmed supplierMemory must infer Purchase (got {conv.Direction})");
        Check(conv.Seller.Pan == seller[2..12], $"Seller PAN must sync to valid seller GSTIN PAN (got {conv.Seller.Pan})");
        Check(string.IsNullOrEmpty(conv.Buyer.Pan), $"URP buyer must not inherit seller PAN (got {conv.Buyer.Pan})");
    }

    private static void TestV21012AuditFixes()
    {
        var seller = "29AEIPK0028E1Z" + GstChecksumValidator.ComputeCheckDigit("29AEIPK0028E1Z");
        var client = "29ABZPB5530G1Z" + GstChecksumValidator.ComputeCheckDigit("29ABZPB5530G1Z");

        // 1. Generic "Invoice" + GST > 0 upgrades to "Tax Invoice", while "Credit Note" stays "Credit Note"
        var invWithGst = new InvoiceExtractionResult
        {
            DocumentType = "Invoice",
            InvoiceNumber = "4054",
            InvoiceDate = "2026-10-05",
            Direction = "Purchase",
            Seller = new InvoicePartyInfo { Name = "ROOPA BALAJI DATES", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "BALAJI TRADING CO", Gstin = client },
            TaxableTotal = 1000m,
            CgstTotal = 25m,
            SgstTotal = 25m,
            InvoiceTotal = 1050m,
            Rows = [new InvoiceLineItem { Description = "DATES", Quantity = 10m, Rate = 100m, Taxable = 1000m, GstRate = 5m, Cgst = 25m, Sgst = 25m, LineTotal = 1050m }]
        };
        var workerInvJson = JsonSerializer.Serialize(new
        {
            engineUsed = "Hybrid",
            elapsedSec = 2.0,
            qrInfo = new { },
            reocrWarnings = new[] { "line_items: sample warning" },
            canonical = new
            {
                documentType = "Invoice",
                invoiceNumber = "4054",
                invoiceDate = "2026-10-05",
                seller = new { name = "ROOPA BALAJI DATES", gstin = seller },
                buyer = new { name = "BALAJI TRADING CO", gstin = client },
                taxableTotal = 1000m,
                cgstTotal = 25m,
                sgstTotal = 25m,
                invoiceTotal = 1050m,
                rows = new[] { new { description = "DATES", quantity = 10m, rate = 100m, taxable = 1000m, gstRate = 5m, cgst = 25m, sgst = 25m, lineTotal = 1050m } }
            }
        });
        var convInv = InvoiceExtractionOrchestrator.ConvertWorkerPayloadToResult(workerInvJson, new InvoiceExtractionRequest { ClientGstin = client, ForceFreshOcr = true }, []);
        Check(convInv.DocumentType == "Tax Invoice", $"Expected generic 'Invoice' with GST > 0 to upgrade to 'Tax Invoice', got '{convInv.DocumentType}'");
        Check(convInv.ReocrWarnings.Count == 1 && convInv.ReocrWarnings[0] == "line_items: sample warning", "ReocrWarnings must deserialize cleanly");

        var workerCnJson = JsonSerializer.Serialize(new
        {
            engineUsed = "LightOnOCR-2-1B-P2",
            elapsedSec = 1.0,
            qrInfo = new { },
            canonical = new
            {
                documentType = "Credit Note",
                invoiceNumber = "CN-10",
                seller = new { name = "ROOPA BALAJI DATES", gstin = seller },
                buyer = new { name = "BALAJI TRADING CO", gstin = client },
                taxableTotal = 100m,
                cgstTotal = 2.5m,
                sgstTotal = 2.5m,
                invoiceTotal = 105m
            }
        });
        var convCn = InvoiceExtractionOrchestrator.ConvertWorkerPayloadToResult(workerCnJson, new InvoiceExtractionRequest { ClientGstin = client }, []);
        Check(convCn.DocumentType == "Credit Note", $"Credit Note with GST must remain Credit Note, got '{convCn.DocumentType}'");

        // 2. URP buyer (empty GSTIN) with valid Seller GSTIN, resolved Purchase direction & balanced math verifies cleanly (Score 100, Verified)
        var urpRes = new InvoiceExtractionResult
        {
            DocumentType = "Tax Invoice",
            InvoiceNumber = "IN14461427005156",
            InvoiceDate = "2026-09-08",
            Direction = "Purchase",
            Seller = new InvoicePartyInfo { Name = "Sree General Agencies", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "BALAJI TRADERS BH", Gstin = string.Empty },
            SupplierMemory = new SupplierMemorySummary { ProfileFound = true, Gstin = seller, ConfirmedCount = 11, PreferredDirection = "Purchase" },
            TaxableTotal = 884.52m,
            CgstTotal = 22.11m,
            SgstTotal = 22.11m,
            RoundOff = 0.26m,
            InvoiceTotal = 929.00m,
            Rows = [new InvoiceLineItem { Description = "KD Green", HsnSac = "09023020", Quantity = 12m, Rate = 73.71m, Taxable = 884.52m, GstRate = 5m, Cgst = 22.11m, Sgst = 22.11m, LineTotal = 928.74m }]
        };
        InvoiceMathVerifier.Verify(urpRes, client, "Purchase");
        Check(urpRes.Status == "Verified" && urpRes.Verification.IsBalanced && urpRes.Verification.Score == 100,
            $"Balanced URP invoice with resolved Purchase direction must verify cleanly: Status={urpRes.Status}, Score={urpRes.Verification.Score}, Warnings={string.Join("; ", urpRes.Verification.Warnings)}");

        // 3. Blank buyer + Unknown direction still flags ReviewRequired with Buyer GSTIN warning
        var unkUrp = new InvoiceExtractionResult
        {
            DocumentType = "Tax Invoice",
            InvoiceNumber = "INV-UNK",
            InvoiceDate = "2026-09-08",
            Direction = "Unknown",
            Seller = new InvoicePartyInfo { Name = "Unknown Supplier", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = string.Empty, Gstin = string.Empty },
            TaxableTotal = 100m,
            CgstTotal = 2.5m,
            SgstTotal = 2.5m,
            InvoiceTotal = 105m
        };
        InvoiceMathVerifier.Verify(unkUrp, client, "Auto");
        Check(unkUrp.Status == "ReviewRequired" && !unkUrp.Verification.IsBalanced && unkUrp.Verification.Warnings.Any(w => w.Contains("Buyer GSTIN not detected")),
            "Unknown direction with blank Buyer must still remain ReviewRequired with Buyer GSTIN warning");

        // 4. ForceFreshOcr round-trip on InvoiceExtractionRequest
        var reqRound = JsonSerializer.Deserialize<InvoiceExtractionRequest>(
            JsonSerializer.Serialize(new InvoiceExtractionRequest { ClientGstin = client, ForceFreshOcr = true }));
        Check(reqRound is { ForceFreshOcr: true }, "ForceFreshOcr must round-trip cleanly");
        _ = invWithGst;
    }

    private static void TestV21013MultiBoxDiscountEinvoiceAndInterstateIgst()
    {
        const string client = "29ABZPB5530G1ZE";
        const string intraSeller = "29ABCDE1234F1Z";
        var validIntraSeller = intraSeller + GstChecksumValidator.ComputeCheckDigit(intraSeller);
        const string interPrefix = "37ABCDE1234F1Z";
        var validInterSeller = interPrefix + GstChecksumValidator.ComputeCheckDigit(interPrefix);

        // 1. Mixed PreTax (already netted) + PostTaxDiscountTotal + per-box isolated summaries
        var mixedRes = new InvoiceExtractionResult
        {
            DocumentType = "Tax Invoice",
            InvoiceNumber = "MIX-21013",
            InvoiceDate = "2026-12-03",
            Direction = "Purchase",
            Seller = new InvoicePartyInfo { Name = "Seller Ltd", Gstin = validIntraSeller },
            Buyer = new InvoicePartyInfo { Name = "Balaji Trading Co", Gstin = client },
            TaxBasis = "Exclusive",
            DiscountMode = "PreTax",
            InvoiceDiscount = 0m,
            PostTaxDiscountTotal = 50.00m,
            TaxableTotal = 1000.00m,
            CgstTotal = 25.00m,
            SgstTotal = 25.00m,
            InvoiceTotal = 1000.00m,
            Rows =
            [
                new InvoiceLineItem
                {
                    Description = "Item 1",
                    HsnSac = "19053100",
                    Quantity = 10m,
                    Rate = 110.00m,
                    Discount = 100.00m,
                    Taxable = 1000.00m,
                    OcrBaseAmount = 1000.00m,
                    GstRate = 5m,
                    Cgst = 25.00m,
                    Sgst = 25.00m,
                    LineTotal = 1050.00m
                }
            ],
            AgentRegions =
            [
                new AgentRegionBox
                {
                    RegionId = "discount_charges#1",
                    AgentName = "discount_charges",
                    HasRegion = true,
                    Properties = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
                    {
                        ["boxDiscountAmount"] = "100.00",
                        ["boxDiscountMode"] = "PreTax",
                        ["boxAlreadyNetted"] = "true"
                    }
                },
                new AgentRegionBox
                {
                    RegionId = "discount_charges#2",
                    AgentName = "discount_charges",
                    HasRegion = true,
                    Properties = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
                    {
                        ["boxDiscountAmount"] = "50.00",
                        ["boxDiscountMode"] = "PostTax",
                        ["boxAlreadyNetted"] = "false"
                    }
                },
                new AgentRegionBox
                {
                    RegionId = "qr_authority#1",
                    AgentName = "einvoice_irn",
                    HasRegion = false
                }
            ]
        };

        mixedRes.AckNo = "112233445566778";
        mixedRes.AckDate = "2026-12-03";
        AgentCalculationEngine.RecalculateFromOcrBase(mixedRes);
        AgentCalculationEngine.BuildOrRefreshAgentViews(mixedRes);
        InvoiceMathVerifier.Verify(mixedRes, client, "Purchase");

        Check(mixedRes.Verification.IsBalanced && mixedRes.Status == "Verified",
            $"Expected mixed PreTax+PostTax invoice to verify cleanly, got Errors={string.Join("; ", mixedRes.Verification.Errors)}");
        Check(mixedRes.DiscountTotal == 150.00m, $"Expected DiscountTotal=150.00, got {mixedRes.DiscountTotal}");

        var b1 = mixedRes.AgentRegions.First(b => b.RegionId == "discount_charges#1");
        var b2 = mixedRes.AgentRegions.First(b => b.RegionId == "discount_charges#2");
        Check(b1.Summary.Contains("100.00") && b1.Summary.Contains("PreTax") && b1.Summary.Contains("in Taxable"),
            $"Unexpected Box #1 summary: {b1.Summary}");
        Check(b2.Summary.Contains("50.00") && b2.Summary.Contains("PostTax"),
            $"Unexpected Box #2 summary: {b2.Summary}");

        // 2. e-Invoice category alias + Ack-only summary formatting
        var qrBox = mixedRes.AgentRegions.First(b => b.AgentName.Equals("qr_authority", StringComparison.OrdinalIgnoreCase) || b.AgentName.Equals("einvoice_irn", StringComparison.OrdinalIgnoreCase));
        Check(qrBox.DisplayName == "e-Invoice (IRN / Ack / QR)", $"Unexpected QR display name: {qrBox.DisplayName}");
        Check(qrBox.Summary.Contains("112233445566778"), $"Expected Ack No in QR summary, got: {qrBox.Summary}");

        // 3. Inter-state CGST+SGST blocking error
        var badInterstate = new InvoiceExtractionResult
        {
            DocumentType = "Tax Invoice",
            InvoiceNumber = "IS-ERR",
            InvoiceDate = "2026-12-03",
            Direction = "Purchase",
            Seller = new InvoicePartyInfo { Name = "Andhra Seller", Gstin = validInterSeller },
            Buyer = new InvoicePartyInfo { Name = "Balaji Trading Co", Gstin = client },
            TaxableTotal = 1000.00m,
            CgstTotal = 25.00m,
            SgstTotal = 25.00m,
            IgstTotal = 0m,
            InvoiceTotal = 1050.00m,
            Rows =
            [
                new InvoiceLineItem
                {
                    Description = "Item",
                    HsnSac = "15121910",
                    Quantity = 10m,
                    Rate = 100m,
                    Taxable = 1000m,
                    GstRate = 5m,
                    Cgst = 25m,
                    Sgst = 25m,
                    Igst = 0m,
                    LineTotal = 1050m
                }
            ]
        };
        InvoiceMathVerifier.Verify(badInterstate, client, "Purchase");
        Check(!badInterstate.Verification.IsBalanced && badInterstate.Verification.Errors.Any(e => e.Contains("Inter-state invoice") && e.Contains("IGST")),
            $"Expected inter-state CGST+SGST blocking error, got: {string.Join("; ", badInterstate.Verification.Errors)}");
    }

    private static void TestV21014MultiBoxAndUpiBreakdown()
    {
        const string client = "29ABZPB5530G1ZE";
        const string intraSeller = "29ABCDE1234F1Z";
        var validSeller = intraSeller + GstChecksumValidator.ComputeCheckDigit(intraSeller);

        // Two-box Credit Note + Scheme Discount recalculation keeps PreTax/CreditNote independent
        var res = new InvoiceExtractionResult
        {
            DocumentType = "Tax Invoice",
            InvoiceNumber = "ABTMK-26-I029055",
            InvoiceDate = "2026-09-25",
            Direction = "Purchase",
            Seller = new InvoicePartyInfo { Name = "Amazon Distributors Pvt Ltd", Gstin = validSeller },
            Buyer = new InvoicePartyInfo { Name = "Balaji Trading Co", Gstin = client },
            TaxBasis = "Exclusive",
            DiscountMode = "PreTax",
            InvoiceDiscount = 0m,
            CreditNoteTotal = 250.00m,
            TaxableTotal = 6621.25m,
            CgstTotal = 565.06m,
            SgstTotal = 565.06m,
            RoundOff = -0.37m,
            InvoiceTotal = 7501.00m,
            Rows =
            [
                new InvoiceLineItem
                {
                    Description = "OB Cav Def",
                    HsnSac = "96032100",
                    Quantity = 3m,
                    Rate = 178.57m,
                    Discount = 61.04m,
                    Taxable = 474.67m,
                    OcrBaseAmount = 474.67m,
                    GstRate = 5m,
                    Cgst = 11.87m,
                    Sgst = 11.87m,
                    LineTotal = 498.41m
                },
                new InvoiceLineItem
                {
                    Description = "Tide JR",
                    HsnSac = "34025000",
                    Quantity = 10m,
                    Rate = 614.66m,
                    Taxable = 6146.58m,
                    OcrBaseAmount = 6146.58m,
                    GstRate = 18m,
                    Cgst = 553.19m,
                    Sgst = 553.19m,
                    LineTotal = 7252.96m
                }
            ],
            AgentRegions =
            [
                new AgentRegionBox
                {
                    RegionId = "discount_charges#1",
                    AgentName = "discount_charges",
                    HasRegion = true,
                    Properties = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
                    {
                        ["boxDiscountAmount"] = "635.21",
                        ["boxCreditNoteAmount"] = "0.00",
                        ["boxDiscountMode"] = "PreTax",
                        ["boxAlreadyNetted"] = "true"
                    }
                },
                new AgentRegionBox
                {
                    RegionId = "discount_charges#2",
                    AgentName = "discount_charges",
                    HasRegion = true,
                    Properties = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
                    {
                        ["boxDiscountAmount"] = "0.00",
                        ["boxCreditNoteAmount"] = "250.00",
                        ["boxDiscountMode"] = "PreTax",
                        ["boxAlreadyNetted"] = "false"
                    }
                }
            ]
        };

        AgentCalculationEngine.BuildOrRefreshAgentViews(res);
        InvoiceMathVerifier.Verify(res, client, "Purchase");
        Check(res.Verification.IsBalanced && res.Status == "Verified",
            $"Expected v2.10.14 Amazon CN=250 invoice verified, got: {string.Join("; ", res.Verification.Errors)}");
        var b1 = res.AgentRegions.First(b => b.RegionId == "discount_charges#1");
        var b2 = res.AgentRegions.First(b => b.RegionId == "discount_charges#2");
        Check(b1.Summary.Contains("635.21") && !b1.Summary.Contains("250.00"), $"Unexpected Box #1 summary: {b1.Summary}");
        Check(b2.Summary.Contains("250.00"), $"Unexpected Box #2 summary: {b2.Summary}");
    }

    private static void TestV21023PreserveDistinctPerRowDiscounts()
    {
        var res = new InvoiceExtractionResult
        {
            InvoiceNumber = "2603002996",
            InvoiceDate = "2026-08-13",
            Direction = "Purchase",
            TaxBasis = "Exclusive",
            DiscountMode = "PreTax",
            InvoiceDiscount = 87.98m,
            DiscountTotal = 87.98m,
            RoundOff = 0.37m,
            InvoiceTotal = 1988.00m,
            Seller = new InvoicePartyInfo { Name = "SIDDAGANGA AGENCIES", Gstin = "29BVZPC3601A1ZR", GstinValid = true },
            Buyer = new InvoicePartyInfo { Name = "BALAJI TRADING CO", Gstin = "29ABZPB5530G1ZE", GstinValid = true },
            Rows =
            [
                new InvoiceLineItem { LineNumber = 1, Description = "ITEM 1", HsnSac = "30049011", Quantity = 6m, Rate = 125.54m, OcrBaseAmount = 753.25m, Discount = 32.01m, GstRate = 5m, RowKind = "Item" },
                new InvoiceLineItem { LineNumber = 2, Description = "ITEM 2", HsnSac = "30049011", Quantity = 3m, Rate = 174.89m, OcrBaseAmount = 524.68m, Discount = 22.30m, GstRate = 5m, RowKind = "Item" },
                new InvoiceLineItem { LineNumber = 3, Description = "ITEM 3", HsnSac = "30049011", Quantity = 6m, Rate = 77.06m, OcrBaseAmount = 462.34m, Discount = 19.65m, GstRate = 5m, RowKind = "Item" },
                new InvoiceLineItem { LineNumber = 4, Description = "ITEM 4", HsnSac = "33049910", Quantity = 7m, Rate = 30.82m, OcrBaseAmount = 215.72m, Discount = 14.02m, GstRate = 18m, RowKind = "Item" }
            ]
        };

        AgentCalculationEngine.RecalculateFromOcrBase(res, syncRoundOff: true);
        Check(res.Rows[0].Discount == 32.01m && res.Rows[3].Discount == 14.02m,
            $"Per-row discounts must be preserved (got {res.Rows[0].Discount}, {res.Rows[3].Discount}).");
        Check(res.TaxableTotal == 1868.01m && res.CgstTotal == 59.81m && res.SgstTotal == 59.81m && res.RoundOff == 0.37m,
            $"Expected exact slabs/tax/roundoff (1868.01 / 59.81+59.81 / +0.37), got ({res.TaxableTotal} / {res.CgstTotal}+{res.SgstTotal} / {res.RoundOff}).");
    }

    private static void TestV21025ErrorPromotionPostTaxDiscountAndForceDeepRerun()
    {
        var seller = "29ABCDE1234F1Z" + GstChecksumValidator.ComputeCheckDigit("29ABCDE1234F1Z");
        var buyer = "29KLMNO9876P1Z" + GstChecksumValidator.ComputeCheckDigit("29KLMNO9876P1Z");

        // 1. Row-vs-header taxable mismatch & row CGST != SGST must be blocking errors (not silent warnings)
        var broken = new InvoiceExtractionResult
        {
            InvoiceNumber = "ERR-752",
            InvoiceDate = "2026-12-20",
            Seller = new InvoicePartyInfo { Name = "Seller Co", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "Buyer Co", Gstin = buyer },
            TaxableTotal = 1000m,
            CgstTotal = 90m,
            SgstTotal = 90m,
            InvoiceTotal = 1180m,
            Rows =
            [
                new InvoiceLineItem
                {
                    Description = "Broken Item",
                    HsnSac = "19053100",
                    Quantity = 10m,
                    Rate = 90m,
                    Taxable = 900m,
                    GstRate = 18m,
                    Cgst = 85m,
                    Sgst = 77m,
                    LineTotal = 1062m
                }
            ]
        };
        InvoiceMathVerifier.Verify(broken);
        Check(broken.Verification.Errors.Any(e => e.Contains("Row taxable sum", StringComparison.OrdinalIgnoreCase)),
            "Row-vs-header taxable mismatch must be promoted to verification.errors.");
        Check(broken.Verification.Errors.Any(e => e.Contains("CGST", StringComparison.OrdinalIgnoreCase) && e.Contains("SGST", StringComparison.OrdinalIgnoreCase)),
            "Row CGST != SGST mismatch must be promoted to verification.errors.");
        Check(broken.Status == "ReviewRequired", "Broken invoice must never be marked Verified.");

        // 2. Post-tax discount reconciles cleanly without needing to be absorbed into RoundOff
        var ptd = new InvoiceExtractionResult
        {
            InvoiceNumber = "PTD-200",
            InvoiceDate = "2026-12-20",
            Seller = new InvoicePartyInfo { Name = "Seller Co", Gstin = seller },
            Buyer = new InvoicePartyInfo { Name = "Buyer Co", Gstin = buyer },
            TaxableTotal = 1117.34m,
            CgstTotal = 27.93m,
            SgstTotal = 27.93m,
            PostTaxDiscountTotal = 200.00m,
            DiscountMode = "PostTax",
            RoundOff = -0.20m,
            InvoiceTotal = 973.00m,
            Rows =
            [
                new InvoiceLineItem
                {
                    Description = "Sugar 50kg",
                    HsnSac = "17011490",
                    Quantity = 1m,
                    Rate = 1117.34m,
                    Taxable = 1117.34m,
                    GstRate = 5m,
                    Cgst = 27.93m,
                    Sgst = 27.93m,
                    LineTotal = 1173.20m
                }
            ]
        };
        InvoiceMathVerifier.Verify(ptd);
        Check(ptd.Verification.Errors.Count == 0 && ptd.Verification.IsBalanced && ptd.Status == "Verified",
            "Post-tax discount invoice must verify cleanly with small RoundOff (-0.20): " + string.Join("; ", ptd.Verification.Errors.Concat(ptd.Verification.Warnings)));

        // 3. ForceDeepRerun round-trips through request JSON
        var req = new InvoiceExtractionRequest { ForceFreshOcr = true, ForceDeepRerun = true };
        var json = JsonSerializer.Serialize(req);
        var roundTrip = JsonSerializer.Deserialize<InvoiceExtractionRequest>(json);
        Check(roundTrip is { ForceFreshOcr: true, ForceDeepRerun: true }, "ForceDeepRerun must serialize and deserialize cleanly.");
    }

    private static void TestV21056SettingsStoreAndUpdateService()
    {
        var tmpRoot = Path.Combine(Path.GetTempPath(), "iv_test_v21056_" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(tmpRoot);
        try
        {
            // 1. SaveRemoteGpuConfig writes BOM-free UTF-8 and preserves secondary nodes
            var gpuPath = Path.Combine(tmpRoot, "remote_gpu.json");
            File.WriteAllText(gpuPath, """
            {
              "enabled": true,
              "url": "http://192.168.1.11:8081",
              "hostName": "Suraj",
              "nodes": [
                { "enabled": true, "url": "http://192.168.1.11:8081", "hostName": "Suraj" },
                { "enabled": true, "url": "http://192.168.1.25:8081", "hostName": "BackupGpu" }
              ]
            }
            """);
            InvoiceVisionSettingsStore.SaveRemoteGpuConfig(new RemoteGpuConfig
            {
                Enabled = true,
                Url = "192.168.1.11:8081/v1",
                HostName = "Suraj",
                ApiKey = "secret-key",
                HealthTimeoutSec = 5.0,
                FallbackToLocalCpu = false,
                AutoDetectLocalGpu = true
            }, gpuPath);

            var rawBytes = File.ReadAllBytes(gpuPath);
            Check(rawBytes.Length > 0 && rawBytes[0] == 0x7B, "remote_gpu.json must be BOM-free UTF-8 starting with '{'");
            var loaded = InvoiceVisionSettingsStore.LoadRemoteGpuConfig(gpuPath);
            Check(loaded.Enabled && loaded.Url == "http://192.168.1.11:8081", "URL should normalize cleanly: " + loaded.Url);
            Check(loaded.HostName == "Suraj" && loaded.ApiKey == "secret-key" && !loaded.FallbackToLocalCpu, "Loaded fields mismatch");
            Check(File.ReadAllText(gpuPath).Contains("BackupGpu", StringComparison.Ordinal), "Secondary node must be preserved on save");

            // 2. App settings round-trip + ClearOcrCache
            var appPath = Path.Combine(tmpRoot, "app_settings.json");
            InvoiceVisionSettingsStore.SaveAppSettings(new InvoiceVisionAppSettings
            {
                DefaultMode = "fast",
                AlwaysBypassOcrCache = true,
                AutoCheckUpdatesOnStartup = false
            }, appPath);
            var loadedApp = InvoiceVisionSettingsStore.LoadAppSettings(appPath);
            Check(loadedApp.DefaultMode == "fast" && loadedApp.AlwaysBypassOcrCache && !loadedApp.AutoCheckUpdatesOnStartup, "App settings round-trip failed");

            var cacheDir = Path.Combine(tmpRoot, "ocr_cache");
            Directory.CreateDirectory(cacheDir);
            File.WriteAllText(Path.Combine(cacheDir, "a.json"), "{}");
            File.WriteAllText(Path.Combine(cacheDir, "b.json"), "{}");
            Check(InvoiceVisionSettingsStore.ClearOcrCache(cacheDir) == 2, "ClearOcrCache should delete both files");

            // 3. InvoiceVisionUpdateService version comparison + trusted URL + protocol check
            Check(InvoiceVisionUpdateService.IsNewer("v2.10.57", "2.10.56"), "v2.10.57 must be newer than 2.10.56");
            Check(!InvoiceVisionUpdateService.IsNewer("v2.10.56", "2.10.56"), "Same version must not be newer");
            Check(InvoiceVisionUpdateService.IsTrustedAssetUrl(
                "https://github.com/surajTech-22/InvoiceVision-Child/releases/download/v2.10.56/InvoiceVisionChild-v2.10.56-win-x64.zip",
                "v2.10.56",
                "InvoiceVisionChild-v2.10.56-win-x64.zip"), "Valid GitHub release asset URL must pass");
            Check(!InvoiceVisionUpdateService.IsTrustedAssetUrl("http://evil.example/a.zip", "v2.10.56", "a.zip"), "Untrusted URL must fail");

            var validManifest = JsonSerializer.Serialize(new
            {
                protocol = InvoiceVisionUpdateService.Protocol,
                repository = "surajTech-22/InvoiceVision-Child",
                release = "v2.10.56",
                version = "2.10.56",
                asset = "InvoiceVisionChild-v2.10.56-win-x64.zip",
                sha256 = new string('a', 64),
                verification = "github-release-sha256-v1",
                automatic_install_allowed = true
            });
            Check(InvoiceVisionUpdateService.IsProtocolAccepted(validManifest, "v2.10.56", out var asset, out var sha)
                  && asset == "InvoiceVisionChild-v2.10.56-win-x64.zip" && sha.Length == 64,
                "Valid manifest must be accepted");
        }
        finally
        {
            try { Directory.Delete(tmpRoot, true); } catch { }
        }
    }
}
