using System.Text.Json.Serialization;

namespace InvoiceVisionChild.Contracts;

public sealed class AgentRegionBox
{
    [JsonPropertyName("agentName")]
    public string AgentName { get; set; } = string.Empty;

    [JsonPropertyName("displayName")]
    public string DisplayName { get; set; } = string.Empty;

    [JsonPropertyName("pageIndex")]
    public int PageIndex { get; set; }

    [JsonPropertyName("x1")]
    public double X1 { get; set; }

    [JsonPropertyName("y1")]
    public double Y1 { get; set; }

    [JsonPropertyName("x2")]
    public double X2 { get; set; }

    [JsonPropertyName("y2")]
    public double Y2 { get; set; }

    [JsonPropertyName("hasRegion")]
    public bool HasRegion { get; set; }

    [JsonPropertyName("isUserDrawn")]
    public bool IsUserDrawn { get; set; }

    [JsonPropertyName("detectedOrientationDeg")]
    public int DetectedOrientationDeg { get; set; }

    [JsonPropertyName("passed")]
    public bool Passed { get; set; } = true;

    [JsonPropertyName("summary")]
    public string Summary { get; set; } = string.Empty;

    [JsonPropertyName("issueText")]
    public string IssueText { get; set; } = string.Empty;

    [JsonPropertyName("formulaText")]
    public string FormulaText { get; set; } = string.Empty;

    [JsonPropertyName("sourceEngine")]
    public string SourceEngine { get; set; } = "Auto";

    [JsonPropertyName("extractedBy")]
    public string ExtractedBy { get; set; } = string.Empty;

    [JsonPropertyName("subAgent")]
    public string SubAgent { get; set; } = string.Empty;

    [JsonPropertyName("childAgent")]
    public string ChildAgent { get; set; } = string.Empty;

    [JsonPropertyName("provenanceChain")]
    public string ProvenanceChain { get; set; } = string.Empty;

    [JsonPropertyName("userHint")]
    public string UserHint { get; set; } = string.Empty;

    [JsonPropertyName("isModified")]
    public bool IsModified { get; set; }

    [JsonPropertyName("properties")]
    public Dictionary<string, string> Properties { get; set; } = new(StringComparer.OrdinalIgnoreCase);
}

public sealed class AgentRegionReocrItem
{
    [JsonPropertyName("agentName")]
    public string AgentName { get; set; } = string.Empty;

    [JsonPropertyName("pageIndex")]
    public int PageIndex { get; set; }

    [JsonPropertyName("x1")]
    public double X1 { get; set; }

    [JsonPropertyName("y1")]
    public double Y1 { get; set; }

    [JsonPropertyName("x2")]
    public double X2 { get; set; }

    [JsonPropertyName("y2")]
    public double Y2 { get; set; }

    [JsonPropertyName("engineHint")]
    public string EngineHint { get; set; } = "Auto";

    [JsonPropertyName("userHint")]
    public string UserHint { get; set; } = string.Empty;

    [JsonPropertyName("imagePath")]
    public string ImagePath { get; set; } = string.Empty;
}

public sealed class AgentRegionReocrRequest
{
    [JsonPropertyName("sourceFiles")]
    public List<string> SourceFiles { get; set; } = [];

    [JsonPropertyName("preprocessedImages")]
    public List<string> PreprocessedImages { get; set; } = [];

    [JsonPropertyName("imagePaths")]
    public List<string> ImagePaths { get; set; } = [];

    [JsonPropertyName("workerOutputPath")]
    public string WorkerOutputPath { get; set; } = string.Empty;

    [JsonPropertyName("outputPath")]
    public string OutputPath { get; set; } = string.Empty;

    [JsonPropertyName("workDir")]
    public string WorkDir { get; set; } = string.Empty;

    [JsonPropertyName("memoryDbPath")]
    public string MemoryDbPath { get; set; } = string.Empty;

    [JsonPropertyName("clientGstin")]
    public string ClientGstin { get; set; } = string.Empty;

    [JsonPropertyName("direction")]
    public string Direction { get; set; } = "Auto";

    [JsonPropertyName("canonical")]
    public Dictionary<string, object?> Canonical { get; set; } = [];

    [JsonPropertyName("rawOcrText")]
    public string RawOcrText { get; set; } = string.Empty;

    [JsonPropertyName("qrInfo")]
    public Dictionary<string, object?> QrInfo { get; set; } = [];

    [JsonPropertyName("regions")]
    public List<AgentRegionReocrItem> Regions { get; set; } = [];
}
