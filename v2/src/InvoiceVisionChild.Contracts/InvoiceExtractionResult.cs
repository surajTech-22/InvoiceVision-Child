using System.ComponentModel;
using System.Runtime.CompilerServices;
using System.Text.Json.Serialization;

namespace InvoiceVisionChild.Contracts;

/// <summary>
/// Canonical invoice extraction result produced by InvoiceVisionChild v2 and consumed by AAH.
/// Mirrors AAH's AAH-GST-INVOICE-CANONICAL-V1 structure with deterministic math verification metadata.
/// </summary>
public sealed class InvoiceExtractionResult
{
    public const string ResultSchema = "AAH-INVOICEVISION-RESULT-V1";
    public const string CanonicalSchema = "AAH-GST-INVOICE-CANONICAL-V1";

    [JsonPropertyName("schema")]
    public string Schema { get; set; } = ResultSchema;

    [JsonPropertyName("canonicalInvoiceSchema")]
    public string CanonicalInvoiceSchema { get; set; } = CanonicalSchema;

    [JsonPropertyName("requestId")]
    public string RequestId { get; set; } = string.Empty;

    [JsonPropertyName("clientId")]
    public long ClientId { get; set; }

    [JsonPropertyName("clientCode")]
    public string ClientCode { get; set; } = string.Empty;

    [JsonPropertyName("financialYear")]
    public string FinancialYear { get; set; } = string.Empty;

    /// <summary>Verified | ReviewRequired | Failed</summary>
    [JsonPropertyName("status")]
    public string Status { get; set; } = "ReviewRequired";

    [JsonPropertyName("userApproved")]
    public bool UserApproved { get; set; }

    [JsonPropertyName("engineUsed")]
    public string EngineUsed { get; set; } = string.Empty;

    [JsonPropertyName("extractedUtc")]
    public DateTime ExtractedUtc { get; set; } = DateTime.UtcNow;

    /// <summary>Purchase | Sales | Unknown</summary>
    [JsonPropertyName("direction")]
    public string Direction { get; set; } = "Unknown";

    [JsonPropertyName("documentType")]
    public string DocumentType { get; set; } = "Tax Invoice";

    [JsonPropertyName("invoiceNumber")]
    public string InvoiceNumber { get; set; } = string.Empty;

    /// <summary>Normalized yyyy-MM-dd when parsed cleanly.</summary>
    [JsonPropertyName("invoiceDate")]
    public string InvoiceDate { get; set; } = string.Empty;

    [JsonPropertyName("placeOfSupply")]
    public string PlaceOfSupply { get; set; } = string.Empty;

    [JsonPropertyName("irn")]
    public string Irn { get; set; } = string.Empty;

    [JsonPropertyName("ackNo")]
    public string AckNo { get; set; } = string.Empty;

    [JsonPropertyName("ackDate")]
    public string AckDate { get; set; } = string.Empty;

    [JsonPropertyName("reverseCharge")]
    public bool ReverseCharge { get; set; }

    [JsonPropertyName("seller")]
    public InvoicePartyInfo Seller { get; set; } = new();

    [JsonPropertyName("buyer")]
    public InvoicePartyInfo Buyer { get; set; } = new();

    [JsonPropertyName("rows")]
    public List<InvoiceLineItem> Rows { get; set; } = [];

    [JsonPropertyName("gstSlabs")]
    public List<InvoiceGstSlab> GstSlabs { get; set; } = [];

    [JsonPropertyName("taxableTotal")]
    public decimal TaxableTotal { get; set; }

    [JsonPropertyName("discountTotal")]
    public decimal DiscountTotal { get; set; }

    [JsonPropertyName("cgstTotal")]
    public decimal CgstTotal { get; set; }

    [JsonPropertyName("sgstTotal")]
    public decimal SgstTotal { get; set; }

    [JsonPropertyName("igstTotal")]
    public decimal IgstTotal { get; set; }

    [JsonPropertyName("cessTotal")]
    public decimal CessTotal { get; set; }

    [JsonPropertyName("creditNoteTotal")]
    public decimal CreditNoteTotal { get; set; }

    [JsonPropertyName("otherCharges")]
    public decimal OtherCharges { get; set; }

    [JsonPropertyName("roundOff")]
    public decimal RoundOff { get; set; }

    [JsonPropertyName("invoiceTotal")]
    public decimal InvoiceTotal { get; set; }

    [JsonPropertyName("elapsedSeconds")]
    public double ElapsedSeconds { get; set; }

    [JsonPropertyName("preprocessedPageImages")]
    public List<string> PreprocessedPageImages { get; set; } = [];

    [JsonPropertyName("pagePreprocessOrientations")]
    public List<int> PagePreprocessOrientations { get; set; } = [];

    [JsonPropertyName("qrEvidence")]
    public EInvoiceQrInfo? QrEvidence { get; set; }

    [JsonPropertyName("verification")]
    public InvoiceVerificationReport Verification { get; set; } = new();

    [JsonPropertyName("sourceFiles")]
    public List<SourceFileDigest> SourceFiles { get; set; } = [];

    [JsonPropertyName("rawOcrText")]
    public string RawOcrText { get; set; } = string.Empty;

    [JsonPropertyName("rawTablesHtml")]
    public List<string> RawTablesHtml { get; set; } = [];

    [JsonPropertyName("renderedPageImages")]
    public List<string> RenderedPageImages { get; set; } = [];

    [JsonPropertyName("diagnosticsNote")]
    public string DiagnosticsNote { get; set; } = string.Empty;

    [JsonPropertyName("supplierMemory")]
    public SupplierMemorySummary? SupplierMemory { get; set; }

    [JsonPropertyName("workerBlockingIssues")]
    public List<string> WorkerBlockingIssues { get; set; } = [];

    [JsonPropertyName("taxBasis")]
    public string TaxBasis { get; set; } = "Exclusive";

    [JsonPropertyName("invoiceDiscount")]
    public decimal InvoiceDiscount { get; set; }

    [JsonPropertyName("postTaxDiscountTotal")]
    public decimal PostTaxDiscountTotal { get; set; }

    [JsonPropertyName("discountMode")]
    public string DiscountMode { get; set; } = "PreTax";

    [JsonPropertyName("agentRegions")]
    public List<AgentRegionBox> AgentRegions { get; set; } = [];

    [JsonPropertyName("pendingLearnedLabels")]
    public List<PendingLearnedLabel> PendingLearnedLabels { get; set; } = [];

    [JsonPropertyName("skippedConflictLabels")]
    public List<SkippedConflictLabel> SkippedConflictLabels { get; set; } = [];

    [JsonPropertyName("reocrWarnings")]
    public List<string> ReocrWarnings { get; set; } = [];

    [JsonPropertyName("separateInvoicesDetected")]
    public bool SeparateInvoicesDetected { get; set; }

    [JsonPropertyName("separateInvoiceSummary")]
    public string SeparateInvoiceSummary { get; set; } = string.Empty;

    [JsonPropertyName("verificationRoute")]
    public System.Text.Json.JsonElement? VerificationRoute { get; set; }

    [JsonPropertyName("logoMatch")]
    public System.Text.Json.JsonElement? LogoMatch { get; set; }
}

public sealed class SupplierMemorySummary
{
    [JsonPropertyName("profileFound")]
    public bool ProfileFound { get; set; }

    [JsonPropertyName("gstin")]
    public string Gstin { get; set; } = string.Empty;

    [JsonPropertyName("canonicalName")]
    public string CanonicalName { get; set; } = string.Empty;

    [JsonPropertyName("confirmedCount")]
    public int ConfirmedCount { get; set; }

    [JsonPropertyName("preferredDirection")]
    public string PreferredDirection { get; set; } = string.Empty;

    [JsonPropertyName("preferredRecognitionMode")]
    public string PreferredRecognitionMode { get; set; } = string.Empty;

    [JsonPropertyName("appliedRules")]
    public List<string> AppliedRules { get; set; } = [];
}

public sealed class InvoicePartyInfo
{
    [JsonPropertyName("name")]
    public string Name { get; set; } = string.Empty;

    [JsonPropertyName("gstin")]
    public string Gstin { get; set; } = string.Empty;

    [JsonPropertyName("gstinValid")]
    public bool GstinValid { get; set; }

    [JsonPropertyName("stateCode")]
    public string StateCode { get; set; } = string.Empty;

    [JsonPropertyName("stateName")]
    public string StateName { get; set; } = string.Empty;

    [JsonPropertyName("address")]
    public string Address { get; set; } = string.Empty;

    [JsonPropertyName("pan")]
    public string Pan { get; set; } = string.Empty;

    [JsonPropertyName("pincode")]
    public string Pincode { get; set; } = string.Empty;
}

public sealed class InvoiceLineItem : INotifyPropertyChanged
{
    private int _lineNumber;
    private string _description = string.Empty;
    private string _hsnSac = string.Empty;
    private decimal _quantity;
    private string _unit = string.Empty;
    private decimal _rate;
    private decimal _discount;
    private decimal _taxable;
    private decimal _gstRate;
    private decimal _cgst;
    private decimal _sgst;
    private decimal _igst;
    private decimal _cess;
    private decimal _lineTotal;
    private string _mathStatus = "Incomplete";
    private string _mathNote = string.Empty;
    private string _sourceText = string.Empty;
    private decimal _ocrBaseAmount;
    private decimal _ocrRawGstRate;
    private string _gstRateSource = "ocr";
    private string _rowKind = "Item";
    private bool _lockGstRate;

    public event PropertyChangedEventHandler? PropertyChanged;

    private void SetField<T>(ref T field, T value, [CallerMemberName] string? propertyName = null)
    {
        if (EqualityComparer<T>.Default.Equals(field, value)) return;
        field = value;
        PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(propertyName));
    }

    [JsonPropertyName("lineNumber")]
    public int LineNumber { get => _lineNumber; set => SetField(ref _lineNumber, value); }

    [JsonPropertyName("description")]
    public string Description { get => _description; set => SetField(ref _description, value ?? string.Empty); }

    [JsonPropertyName("hsnSac")]
    public string HsnSac { get => _hsnSac; set => SetField(ref _hsnSac, value ?? string.Empty); }

    [JsonPropertyName("quantity")]
    public decimal Quantity { get => _quantity; set => SetField(ref _quantity, value); }

    [JsonPropertyName("unit")]
    public string Unit { get => _unit; set => SetField(ref _unit, value ?? string.Empty); }

    [JsonPropertyName("rate")]
    public decimal Rate { get => _rate; set => SetField(ref _rate, value); }

    [JsonPropertyName("discount")]
    public decimal Discount { get => _discount; set => SetField(ref _discount, value); }

    [JsonPropertyName("taxable")]
    public decimal Taxable { get => _taxable; set => SetField(ref _taxable, value); }

    [JsonPropertyName("gstRate")]
    public decimal GstRate { get => _gstRate; set => SetField(ref _gstRate, value); }

    [JsonPropertyName("cgst")]
    public decimal Cgst { get => _cgst; set => SetField(ref _cgst, value); }

    [JsonPropertyName("sgst")]
    public decimal Sgst { get => _sgst; set => SetField(ref _sgst, value); }

    [JsonPropertyName("igst")]
    public decimal Igst { get => _igst; set => SetField(ref _igst, value); }

    [JsonPropertyName("cess")]
    public decimal Cess { get => _cess; set => SetField(ref _cess, value); }

    [JsonPropertyName("lineTotal")]
    public decimal LineTotal { get => _lineTotal; set => SetField(ref _lineTotal, value); }

    /// <summary>OK | Mismatch | Incomplete</summary>
    [JsonPropertyName("mathStatus")]
    public string MathStatus { get => _mathStatus; set => SetField(ref _mathStatus, value ?? string.Empty); }

    [JsonPropertyName("mathNote")]
    public string MathNote { get => _mathNote; set => SetField(ref _mathNote, value ?? string.Empty); }

    [JsonPropertyName("sourceText")]
    public string SourceText { get => _sourceText; set => SetField(ref _sourceText, value ?? string.Empty); }

    [JsonPropertyName("ocrBaseAmount")]
    public decimal OcrBaseAmount { get => _ocrBaseAmount; set => SetField(ref _ocrBaseAmount, value); }

    [JsonPropertyName("ocrRawGstRate")]
    public decimal OcrRawGstRate { get => _ocrRawGstRate; set => SetField(ref _ocrRawGstRate, value); }

    [JsonPropertyName("gstRateSource")]
    public string GstRateSource { get => _gstRateSource; set => SetField(ref _gstRateSource, value ?? string.Empty); }

    [JsonPropertyName("rowKind")]
    public string RowKind { get => _rowKind; set => SetField(ref _rowKind, string.IsNullOrWhiteSpace(value) ? "Item" : value); }

    [JsonPropertyName("lockGstRate")]
    public bool LockGstRate { get => _lockGstRate; set => SetField(ref _lockGstRate, value); }
}

public sealed class InvoiceGstSlab
{
    [JsonPropertyName("gstRate")]
    public decimal GstRate { get; set; }

    [JsonPropertyName("taxable")]
    public decimal Taxable { get; set; }

    [JsonPropertyName("cgst")]
    public decimal Cgst { get; set; }

    [JsonPropertyName("sgst")]
    public decimal Sgst { get; set; }

    [JsonPropertyName("igst")]
    public decimal Igst { get; set; }

    [JsonPropertyName("cess")]
    public decimal Cess { get; set; }

    [JsonPropertyName("combinedTax")]
    public decimal CombinedTax { get; set; }
}

public sealed class EInvoiceQrInfo
{
    [JsonPropertyName("detected")]
    public bool Detected { get; set; }

    [JsonPropertyName("irn")]
    public string Irn { get; set; } = string.Empty;

    [JsonPropertyName("ackNo")]
    public string AckNo { get; set; } = string.Empty;

    [JsonPropertyName("ackDate")]
    public string AckDate { get; set; } = string.Empty;

    [JsonPropertyName("sellerGstin")]
    public string SellerGstin { get; set; } = string.Empty;

    [JsonPropertyName("buyerGstin")]
    public string BuyerGstin { get; set; } = string.Empty;

    [JsonPropertyName("docNo")]
    public string DocNo { get; set; } = string.Empty;

    [JsonPropertyName("docDate")]
    public string DocDate { get; set; } = string.Empty;

    [JsonPropertyName("docType")]
    public string DocType { get; set; } = string.Empty;

    [JsonPropertyName("totalValue")]
    public decimal TotalValue { get; set; }

    [JsonPropertyName("itemCount")]
    public int ItemCount { get; set; }

    [JsonPropertyName("mainHsnCode")]
    public string MainHsnCode { get; set; } = string.Empty;

    [JsonPropertyName("rawPayload")]
    public string RawPayload { get; set; } = string.Empty;
}

public sealed class InvoiceVerificationReport
{
    [JsonPropertyName("isBalanced")]
    public bool IsBalanced { get; set; }

    [JsonPropertyName("score")]
    public int Score { get; set; }

    [JsonPropertyName("passedChecks")]
    public List<string> PassedChecks { get; set; } = [];

    [JsonPropertyName("warnings")]
    public List<string> Warnings { get; set; } = [];

    [JsonPropertyName("errors")]
    public List<string> Errors { get; set; } = [];
}

public sealed class SourceFileDigest
{
    [JsonPropertyName("path")]
    public string Path { get; set; } = string.Empty;

    [JsonPropertyName("sha256")]
    public string Sha256 { get; set; } = string.Empty;

    [JsonPropertyName("fileBytes")]
    public long FileBytes { get; set; }
}
