using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;
using WslDock.Application;
using WslDock.Domain;

namespace WslDock.App.ViewModels;

public partial class DiskUsageViewModel(
    DistributionContext context,
    IDockerDiskUsageClient client) : ResourceViewModel(context)
{
    private const string NotMeasured = "Disk usage has not been measured. Select a distribution and refresh.";

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(Items))]
    private DockerDiskUsageSnapshot? snapshot;

    [ObservableProperty] private string status = NotMeasured;

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(Items))]
    private bool smallestFirst;

    public IReadOnlyList<DockerDiskUsageItem> Items
    {
        get
        {
            if (Snapshot is null) return [];
            var known = Snapshot.Items.Where(item => item.Size.Bytes.HasValue);
            var ordered = SmallestFirst
                ? known.OrderBy(item => item.Size.Bytes)
                : known.OrderByDescending(item => item.Size.Bytes);
            return [.. ordered, .. Snapshot.Items.Where(item => !item.Size.Bytes.HasValue)];
        }
    }

    [RelayCommand(CanExecute = nameof(CanRun), AllowConcurrentExecutions = true)]
    private Task RefreshAsync() => RunAsync(async (distribution, token) =>
    {
        Snapshot = null;
        Status = $"Measuring disk usage in {distribution}…";
        var result = await client.GetDiskUsageAsync(distribution, token);
        token.ThrowIfCancellationRequested();
        Snapshot = result;
    });

    protected override void NotifyCommands() => RefreshCommand.NotifyCanExecuteChanged();

    protected override void Reset()
    {
        Snapshot = null;
        Status = NotMeasured;
    }

    protected override void OperationCompleted()
    {
        Status = Snapshot switch
        {
            { IsEmpty: true } => "No Docker resources reported.",
            { Warning: not null } => "Disk usage partially available.",
            not null => "Disk usage measured.",
            _ => "Disk usage measurement failed."
        };
    }
}
