namespace WslDock.Domain;

public sealed record DockerDiskSize(string Text, decimal? Bytes)
{
    public static DockerDiskSize Unknown { get; } = new("Unknown", null);
}

public sealed record DockerDiskUsageCategory(
    string Name, int? Count, DockerDiskSize Size, DockerDiskSize Reclaimable);

public sealed record DockerDiskUsageItem(
    string Category, string Id, string Name, string State,
    DockerDiskSize Size, DockerDiskSize Reclaimable);

public sealed record DockerDiskUsageSnapshot(
    DateTimeOffset MeasuredAt,
    IReadOnlyList<DockerDiskUsageCategory> Categories,
    IReadOnlyList<DockerDiskUsageItem> Items,
    bool IsEmpty,
    string? Warning);
