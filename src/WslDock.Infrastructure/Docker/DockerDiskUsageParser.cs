using System.Globalization;
using System.Text.Json;
using System.Text.RegularExpressions;
using WslDock.Application;
using WslDock.Domain;
using WslDock.Infrastructure.Process;

namespace WslDock.Infrastructure.Docker;

internal static partial class DockerDiskUsageParser
{
    private const string UnknownState = "Unknown";
    private static readonly string[] Categories = ["Images", "Containers", "Local Volumes", "Build Cache"];

    public static DockerDiskUsageSnapshot Parse(ProcessResult summaryResult, ProcessResult detailResult)
    {
        var warnings = new List<string>();
        var summaries = ReadOutput(summaryResult, "read the disk usage summary", ParseSummary, warnings);
        var details = ReadOutput(detailResult, "read disk usage details", ParseDetails, warnings);
        if (summaries is null && details is null)
            throw new DockerCommandException(string.Join(" ", warnings));

        var categories = new List<DockerDiskUsageCategory>(Categories.Length);
        var items = new List<DockerDiskUsageItem>();
        var incompleteSizes = false;
        var differentCounts = false;

        foreach (var category in Categories)
        {
            var summary = summaries?.GetValueOrDefault(category);
            var detail = details?.GetValueOrDefault(category);
            var rows = detail?.Items;
            if (rows is not null) items.AddRange(rows);

            var count = ParseCount(summary?.TotalCount);
            var size = ParseSize(summary?.Size);
            var reclaimable = ParseSize(summary?.Reclaimable);
            var missingSizes = rows?.Any(row => row.Size.Bytes is null) ?? count != 0;
            if (rows is not null && count is not null && count != rows.Count)
            {
                differentCounts = true;
                missingSizes = true;
            }

            var uncertainReclaimable = missingSizes || detail?.UsedImageSharedSizeUnknown == true ||
                rows?.Any(row => row.State == UnknownState && row.Size.Bytes != 0) == true;
            if (missingSizes) size = Incomplete(size);
            if (uncertainReclaimable) reclaimable = Incomplete(reclaimable);
            incompleteSizes |= count is null || size.Bytes is null || reclaimable.Bytes is null || uncertainReclaimable;
            categories.Add(new(category, count, size, reclaimable));
        }

        if (differentCounts) warnings.Add("Resource counts differed between the summary and detail measurements.");
        if (incompleteSizes) warnings.Add("Some capacity figures are incomplete or unavailable.");
        var isEmpty = warnings.Count == 0 && items.Count == 0 && categories.All(category =>
            category.Count == 0 && category.Size.Bytes == 0 && category.Reclaimable.Bytes == 0);
        return new(DateTimeOffset.Now, categories, items, isEmpty,
            warnings.Count == 0 ? null : string.Join(" ", warnings));
    }

    private static T? ReadOutput<T>(ProcessResult result, string operation, Func<string, T> parse, List<string> warnings)
        where T : class
    {
        if (!result.IsSuccess)
        {
            warnings.Add(WslDockerDiskUsageClient.DescribeFailure(result, operation));
            return null;
        }

        try
        {
            return parse(result.StandardOutput);
        }
        catch (JsonException)
        {
            warnings.Add($"Docker returned invalid data while trying to {operation}.");
            return null;
        }
    }

    private static Dictionary<string, SummaryRow> ParseSummary(string output)
    {
        var summaries = new Dictionary<string, SummaryRow>();
        foreach (var line in output.Split('\n', StringSplitOptions.TrimEntries | StringSplitOptions.RemoveEmptyEntries))
        {
            var row = JsonSerializer.Deserialize<SummaryRow>(line);
            if (row?.Type is null || !summaries.TryAdd(row.Type, row))
                throw new JsonException();
        }
        if (!Categories.Any(summaries.ContainsKey)) throw new JsonException();
        return summaries;
    }

    private static Dictionary<string, DetailGroup> ParseDetails(string output)
    {
        var result = JsonSerializer.Deserialize<Dictionary<string, DetailRow[]>>(output) ?? throw new JsonException();
        var details = new Dictionary<string, DetailGroup>();
        foreach (var category in Categories)
        {
            if (!result.TryGetValue(category, out var rows) || rows is null) throw new JsonException();
            var items = rows.Select(row => ParseItem(category, row)).DistinctBy(row => row.Id).ToArray();
            var usedImageSharedSizeUnknown = category == "Images" && rows.Any(row =>
                ParseCount(row.Usage) is > 0 && ParseSize(row.SharedSize).Bytes is null);
            details.Add(category, new(items, usedImageSharedSizeUnknown));
        }
        return details;
    }

    private static DockerDiskUsageItem ParseItem(string category, DetailRow? row)
    {
        if (row is null || string.IsNullOrWhiteSpace(row.Id)) throw new JsonException();

        var size = ParseSize(row.Size);
        var name = row.Name;
        if (category == "Images" && !string.IsNullOrWhiteSpace(row.Tag) && row.Tag != "<none>")
            name = $"{name}:{row.Tag}";
        var id = row.Id;
        string state;
        var reclaimable = DockerDiskSize.Unknown;
        switch (category)
        {
            case "Containers":
                state = row.Usage switch
                {
                    "exited" or "created" or "dead" or "removing" => $"Unused ({row.Usage})",
                    "running" or "paused" or "restarting" => $"In use ({row.Usage})",
                    _ => UnknownState
                };
                if (row.Usage == "exited") reclaimable = size;
                break;
            case "Build Cache":
                state = bool.TryParse(row.Usage, out var inUse) ? UsageState(inUse) : UnknownState;
                if (inUse && id.EndsWith('*')) id = id[..^1];
                break;
            default:
                var count = ParseCount(row.Usage);
                state = count is int references ? UsageState(references > 0) : UnknownState;
                if (category == "Local Volumes" && count == 0) reclaimable = size;
                break;
        }
        if (string.IsNullOrWhiteSpace(name) || name == "<none>") name = id;
        return new(category, id, name, state, size, reclaimable);
    }

    private static string UsageState(bool inUse) => inUse ? "In use" : "Unused";

    private static int? ParseCount(string? value) =>
        int.TryParse(value, NumberStyles.None, CultureInfo.InvariantCulture, out var count) ? count : null;

    private static DockerDiskSize Incomplete(DockerDiskSize size) =>
        size.Bytes is > 0 ? size with { Text = $"{size.Text.Split(" (")[0]} (incomplete)" } : DockerDiskSize.Unknown;

    private static DockerDiskSize ParseSize(string? value)
    {
        if (value is null) return DockerDiskSize.Unknown;
        var match = SizePattern().Match(value.Trim());
        if (!match.Success ||
            !decimal.TryParse(match.Groups["number"].Value, NumberStyles.AllowDecimalPoint | NumberStyles.AllowExponent,
                CultureInfo.InvariantCulture, out var number))
            return DockerDiskSize.Unknown;

        var unit = match.Groups["unit"].Value.ToUpperInvariant();
        var factor = unit switch
        {
            "KB" => 1_000m,
            "MB" => 1_000_000m,
            "GB" => 1_000_000_000m,
            "TB" => 1_000_000_000_000m,
            "PB" => 1_000_000_000_000_000m,
            "EB" => 1_000_000_000_000_000_000m,
            _ => 1m
        };
        if (number > decimal.MaxValue / factor) return DockerDiskSize.Unknown;
        return new($"{match.Groups["number"].Value} {match.Groups["unit"].Value}{match.Groups["percent"].Value}",
            number * factor);
    }

    // Docker uses decimal units. Container rows may also include a parenthesized virtual size.
    [GeneratedRegex("""^(?<number>[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)\s*(?<unit>[kKmMgGtTpPeE]?[bB])(?:(?<percent> \([0-9]+%\))| \(virtual [^)]+\))?$""")]
    private static partial Regex SizePattern();

    private sealed record SummaryRow(string? Type, string? TotalCount, string? Size, string? Reclaimable);
    private sealed record DetailRow(string? Id, string? Name, string? Tag, string? Size, string? Usage, string? SharedSize);
    private sealed record DetailGroup(IReadOnlyList<DockerDiskUsageItem> Items, bool UsedImageSharedSizeUnknown);
}
