using WslDock.App.ViewModels;
using WslDock.Application;
using WslDock.Domain;

namespace WslDock.App.Tests;

public sealed class DiskUsageViewModelTests
{
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Switching_A_B_A_discards_stale_results_and_errors(bool oldRequestFails)
    {
        var context = new DistributionContext { SelectedDistribution = new("A") };
        var pending = new TaskCompletionSource<DockerDiskUsageSnapshot>();
        var client = new FakeDiskClient();
        var staleToken = CancellationToken.None;
        client.Read = (distribution, token) =>
        {
            if (client.Requests.Count == 1)
            {
                staleToken = token;
                return pending.Task;
            }
            return Task.FromResult(Snapshot(distribution, client.Requests.Count));
        };
        using var vm = new DiskUsageViewModel(context, client);
        Assert.Empty(client.Requests);
        var oldRequest = vm.RefreshCommand.ExecuteAsync(null);
        Assert.True(vm.IsBusy);
        Assert.False(vm.RefreshCommand.CanExecute(null));
        Assert.Null(vm.Snapshot);

        context.SelectedDistribution = new("B");
        Assert.True(staleToken.IsCancellationRequested);
        Assert.Null(vm.Snapshot);
        Assert.True(vm.RefreshCommand.CanExecute(null));
        Assert.Single(client.Requests);
        await vm.RefreshCommand.ExecuteAsync(null);
        Assert.Equal("B", Assert.Single(vm.Items).Id);

        context.SelectedDistribution = new("A");
        Assert.Null(vm.Snapshot);
        Assert.Null(vm.ErrorMessage);
        await vm.RefreshCommand.ExecuteAsync(null);
        var current = Assert.IsType<DockerDiskUsageSnapshot>(vm.Snapshot);
        Assert.Equal("A", Assert.Single(vm.Items).Id);
        Assert.Equal(DateTimeOffset.UnixEpoch.AddSeconds(3), current.MeasuredAt);

        if (oldRequestFails) pending.SetException(new InvalidOperationException("Stale A"));
        else pending.SetResult(Snapshot("stale A", 1));
        await oldRequest;
        Assert.Same(current, vm.Snapshot);
        Assert.Null(vm.ErrorMessage);
        Assert.False(vm.IsBusy);
        Assert.Equal(new[] { "A", "B", "A" }, client.Requests);
    }

    [Fact]
    public async Task Refresh_clears_previous_data_and_can_retry_after_failure()
    {
        var context = new DistributionContext { SelectedDistribution = new("A") };
        var client = new FakeDiskClient();
        using var vm = new DiskUsageViewModel(context, client);
        await vm.RefreshCommand.ExecuteAsync(null);
        Assert.Equal("Disk usage measured.", vm.Status);
        Assert.NotNull(vm.Snapshot);

        var pending = new TaskCompletionSource<DockerDiskUsageSnapshot>();
        client.Read = (_, _) => pending.Task;
        var retry = vm.RefreshCommand.ExecuteAsync(null);
        Assert.Null(vm.Snapshot);
        Assert.Contains("Measuring", vm.Status);
        pending.SetException(new DockerCommandException("Cannot connect to the Docker Engine."));
        await retry;
        Assert.Null(vm.Snapshot);
        Assert.Contains("failed", vm.Status);
        Assert.Contains("Cannot connect", vm.ErrorMessage);
        Assert.True(vm.RefreshCommand.CanExecute(null));

        client.Read = (_, _) => Task.FromResult(new DockerDiskUsageSnapshot(DateTimeOffset.UnixEpoch, [], [], true, null));
        await vm.RefreshCommand.ExecuteAsync(null);
        Assert.Equal("No Docker resources reported.", vm.Status);
        Assert.Null(vm.ErrorMessage);
    }

    [Fact]
    public async Task Sorts_by_numeric_size_and_keeps_unknown_values_last_in_both_directions()
    {
        var context = new DistributionContext { SelectedDistribution = new("A") };
        var rows = new[]
        {
            new DockerDiskUsageItem("Images", "unknown", "unknown", "Unknown", DockerDiskSize.Unknown, DockerDiskSize.Unknown),
            new DockerDiskUsageItem("Images", "mb", "mb", "Unused", new("1 MB", 1_000_000), DockerDiskSize.Unknown),
            new DockerDiskUsageItem("Images", "kb", "kb", "Unused", new("950 kB", 950_000), DockerDiskSize.Unknown),
            new DockerDiskUsageItem("Containers", "empty", "empty", "In use", new("0 B", 0), DockerDiskSize.Unknown)
        };
        var client = new FakeDiskClient
        {
            Read = (_, _) => Task.FromResult(new DockerDiskUsageSnapshot(DateTimeOffset.UnixEpoch, [], rows, false, "Incomplete sizes."))
        };
        using var vm = new DiskUsageViewModel(context, client);
        await vm.RefreshCommand.ExecuteAsync(null);
        Assert.Equal("Disk usage partially available.", vm.Status);
        Assert.Equal(new[] { "mb", "kb", "empty", "unknown" }, vm.Items.Select(item => item.Id));
        vm.SmallestFirst = true;
        Assert.Equal(new[] { "empty", "kb", "mb", "unknown" }, vm.Items.Select(item => item.Id));
        Assert.Single(client.Requests);
    }

    [Fact]
    public async Task Disposal_cancels_measurement_and_prevents_late_publication()
    {
        var pending = new TaskCompletionSource<DockerDiskUsageSnapshot>();
        var context = new DistributionContext { SelectedDistribution = new("A") };
        var measurementToken = CancellationToken.None;
        var client = new FakeDiskClient
        {
            Read = (_, token) =>
            {
                measurementToken = token;
                return pending.Task;
            }
        };
        var vm = new DiskUsageViewModel(context, client);
        var refresh = vm.RefreshCommand.ExecuteAsync(null);
        vm.Dispose();
        Assert.True(measurementToken.IsCancellationRequested);
        pending.SetResult(Snapshot("A", 1));
        await refresh;
        Assert.Null(vm.Snapshot);
        Assert.False(vm.RefreshCommand.CanExecute(null));
    }

    private static DockerDiskUsageSnapshot Snapshot(string distribution, int seconds) =>
        new(DateTimeOffset.UnixEpoch.AddSeconds(seconds), [],
            [new("Images", distribution, distribution, "In use", new("1 MB", 1_000_000), DockerDiskSize.Unknown)],
            false, null);

    private sealed class FakeDiskClient : IDockerDiskUsageClient
    {
        public List<string> Requests { get; } = [];
        public Func<string, CancellationToken, Task<DockerDiskUsageSnapshot>> Read { get; set; } =
            (distribution, _) => Task.FromResult(Snapshot(distribution, 1));

        public Task<DockerDiskUsageSnapshot> GetDiskUsageAsync(string distribution, CancellationToken cancellationToken = default)
        {
            Requests.Add(distribution);
            return Read(distribution, cancellationToken);
        }
    }
}
