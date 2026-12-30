using System.Text.Json;
using WslDock.Application;
using WslDock.Infrastructure.Docker;
using WslDock.Infrastructure.Process;

namespace WslDock.Infrastructure.Tests;

public sealed class WslDockerDiskUsageClientTests
{
    private const string Socket = "unix:///run/user/1234/docker.sock";
    private static readonly ProcessResult Endpoint = Success($"\"{Socket}\"");
    private static readonly ProcessResult Engine = Success("\"Debian GNU/Linux\"");
    private const string EmptyDetails = """
        {"Images":[],"Containers":[],"Local Volumes":[],"Build Cache":[]}
        """;
    private const string EmptySummary = """
        {"Type":"Images","TotalCount":"0","Size":"0B","Reclaimable":"0B"}
        {"Type":"Containers","TotalCount":"0","Size":"0B","Reclaimable":"0B"}
        {"Type":"Local Volumes","TotalCount":"0","Size":"0B","Reclaimable":"0B"}
        {"Type":"Build Cache","TotalCount":"0","Size":"0B","Reclaimable":"0B"}
        """;

    [Fact]
    public async Task Reads_only_the_selected_distribution_and_preserves_engine_totals()
    {
        var runner = new ScriptedRunner(Endpoint, Measurement(Success("""
            {"Type":"Images","TotalCount":"2","Size":"1.1MB","Reclaimable":"150kB (13%)"}
            {"Type":"Containers","TotalCount":"2","Size":"950kB","Reclaimable":"950kB (100%)"}
            {"Type":"Local Volumes","TotalCount":"3","Size":"1MB","Reclaimable":"0B"}
            {"Type":"Build Cache","TotalCount":"2","Size":"1MB","Reclaimable":"300kB (30%)"}
            """), Success("""
            {
              "Images":[{"Id":"sha256:a","Name":"web","Tag":"1","Size":"1 MB","Usage":"0"},
                        {"Id":"sha256:a","Name":"web","Tag":"latest","Size":"1 MB","Usage":"0"},
                        {"Id":"sha256:b","Name":"base","Size":"950 kB","Usage":"2","SharedSize":"850 kB"}],
              "Containers":[{"Id":"ctr-a","Name":"web","Size":"950kB (virtual 2GB)","Usage":"exited"},
                            {"Id":"ctr-b","Name":"db","Size":"0B","Usage":"paused"}],
              "Local Volumes":[{"Id":"still-referenced","Size":"1MB","Usage":"1"},
                               {"Id":"unreferenced","Size":"0B","Usage":"0"},
                               {"Id":"unmeasured","Size":"N/A","Usage":"0"}],
              "Build Cache":[{"Id":"layer-a*","Name":"regular","Size":"1MB","Usage":"true"},
                             {"Id":"layer-b","Name":"regular","Size":"1e+03kB","Usage":"false"}]
            }
            """)));
        var snapshot = await new WslDockerDiskUsageClient(runner).GetDiskUsageAsync("Test distro");

        Assert.Collection(runner.Requests,
            request => AssertRequest(request, "context", "inspect", "--format", "{{json .Endpoints.docker.Host}}"),
            request =>
            {
                Assert.Equal("wsl.exe", request.Executable);
                Assert.Equal(new[] { "-d", "Test distro", "--exec", "python3", "-I", "-c" }, request.Arguments.Take(6));
                Assert.Equal(9, request.Arguments.Count);
                using var input = JsonDocument.Parse(Convert.FromBase64String(request.Arguments[^1]));
                Assert.Equal("/run/user/1234/docker.sock", input.RootElement.GetProperty("SocketPath").GetString());
                var detail = input.RootElement.GetProperty("DetailFormat").GetString();
                Assert.Contains("{{json $v.State}}", detail);
                Assert.Contains("{{json $v.InUse}}", detail);
                Assert.Contains("{{json $v.SharedSize}}", detail);
            });

        var images = snapshot.Categories[0];
        Assert.Equal(1_100_000m, images.Size.Bytes);
        Assert.Equal("150 kB (13%)", images.Reclaimable.Text);
        var image = Assert.Single(snapshot.Items, item => item.Id == "sha256:a");
        Assert.Equal("web:1", image.Name);
        Assert.Equal("Unused", image.State);
        Assert.Null(image.Reclaimable.Bytes);
        var container = Assert.Single(snapshot.Items, item => item.Id == "ctr-a");
        Assert.Equal("Unused (exited)", container.State);
        Assert.Equal(950_000m, container.Size.Bytes);
        Assert.Equal(container.Size, container.Reclaimable);
        Assert.Equal("In use (paused)", snapshot.Items.Single(item => item.Id == "ctr-b").State);
        Assert.Null(snapshot.Items.Single(item => item.Id == "still-referenced").Reclaimable.Bytes);
        Assert.Equal("In use", snapshot.Items.Single(item => item.Id == "still-referenced").State);
        Assert.Equal(0m, snapshot.Items.Single(item => item.Id == "unreferenced").Reclaimable.Bytes);
        Assert.Null(snapshot.Items.Single(item => item.Id == "unmeasured").Size.Bytes);
        Assert.Equal("1 MB (incomplete)", snapshot.Categories[2].Size.Text);
        Assert.Null(snapshot.Categories[2].Reclaimable.Bytes);
        Assert.Equal(1_000_000m, snapshot.Categories[3].Size.Bytes);
        Assert.Equal("In use", snapshot.Items.Single(item => item.Id == "layer-a").State);
        var unusedCache = snapshot.Items.Single(item => item.Id == "layer-b");
        Assert.Equal(1_000_000m, unusedCache.Size.Bytes);
        Assert.Null(unusedCache.Reclaimable.Bytes);
        Assert.NotNull(snapshot.Warning);
    }

    [Fact]
    public async Task Confirmed_empty_environment_preserves_zeros()
    {
        var runner = new ScriptedRunner(Endpoint, Measurement(Success(EmptySummary), Success(EmptyDetails)));
        var snapshot = await new WslDockerDiskUsageClient(runner).GetDiskUsageAsync("Test distro");
        Assert.True(snapshot.IsEmpty);
        Assert.Null(snapshot.Warning);
        Assert.Empty(snapshot.Items);
        Assert.All(snapshot.Categories, category =>
        {
            Assert.Equal(0m, category.Size.Bytes);
            Assert.Equal(0m, category.Reclaimable.Bytes);
        });
    }

    [Fact]
    public async Task Zero_with_unmeasured_rows_is_unknown()
    {
        var summary = EmptySummary.Replace("\"Local Volumes\",\"TotalCount\":\"0\"", "\"Local Volumes\",\"TotalCount\":\"3\"");
        var details = EmptyDetails.Replace("\"Local Volumes\":[]", """
            "Local Volumes":[{"Id":"a","Size":"-1B","Usage":"-1"},{"Id":"b"},{"Id":"c","Size":"N/A","Usage":"0"}]
            """);
        var runner = new ScriptedRunner(Endpoint, Measurement(Success(summary), Success(details)));
        var snapshot = await new WslDockerDiskUsageClient(runner).GetDiskUsageAsync("Test distro");
        Assert.False(snapshot.IsEmpty);
        Assert.All(snapshot.Items, item => Assert.Equal("Unknown", item.Size.Text));
        Assert.Equal("Unknown", snapshot.Items[0].State);
        Assert.Equal("Unknown", snapshot.Categories[2].Size.Text);
        Assert.Equal("Unknown", snapshot.Categories[2].Reclaimable.Text);
    }

    [Fact]
    public async Task Unknown_volume_references_do_not_turn_into_zero_reclaimable_space()
    {
        var summary = EmptySummary.Replace(
            "\"Local Volumes\",\"TotalCount\":\"0\",\"Size\":\"0B\"",
            "\"Local Volumes\",\"TotalCount\":\"1\",\"Size\":\"1MB\"");
        var details = EmptyDetails.Replace("\"Local Volumes\":[]", """
            "Local Volumes":[{"Id":"a","Size":"1MB","Usage":"N/A"}]
            """);
        var runner = new ScriptedRunner(Endpoint, Measurement(Success(summary), Success(details)));
        var snapshot = await new WslDockerDiskUsageClient(runner).GetDiskUsageAsync("Test distro");
        Assert.Equal(1_000_000m, snapshot.Categories[2].Size.Bytes);
        Assert.Null(snapshot.Categories[2].Reclaimable.Bytes);
        Assert.Null(Assert.Single(snapshot.Items).Reclaimable.Bytes);
    }

    [Theory]
    [InlineData(null, "0B", "Unknown")]
    [InlineData("N/A", "150kB (13%)", "150 kB (incomplete)")]
    [InlineData("-1B", "0B", "Unknown")]
    [InlineData("0B", "150kB (13%)", "150 kB (13%)")]
    public async Task Used_image_with_unmeasured_shared_layers_makes_reclaimable_incomplete(
        string? sharedSize, string reclaimable, string expected)
    {
        var summary = EmptySummary.Replace(
            "\"Images\",\"TotalCount\":\"0\",\"Size\":\"0B\",\"Reclaimable\":\"0B\"",
            $"\"Images\",\"TotalCount\":\"1\",\"Size\":\"1MB\",\"Reclaimable\":\"{reclaimable}\"");
        var images = sharedSize is null
            ? """[{"Id":"a","Size":"1MB","Usage":"1"}]"""
            : JsonSerializer.Serialize(new[] { new { Id = "a", Size = "1MB", Usage = "1", SharedSize = sharedSize } });
        var details = EmptyDetails.Replace("\"Images\":[]", $"\"Images\":{images}");
        var runner = new ScriptedRunner(Endpoint, Measurement(Success(summary), Success(details)));
        var snapshot = await new WslDockerDiskUsageClient(runner).GetDiskUsageAsync("Test distro");
        Assert.Equal(1_000_000m, snapshot.Categories[0].Size.Bytes);
        Assert.Equal(expected, snapshot.Categories[0].Reclaimable.Text);
        if (sharedSize == "0B") Assert.Null(snapshot.Warning);
        else Assert.Contains("incomplete or unavailable", snapshot.Warning);
    }

    [Theory]
    [InlineData("ssh://remote")]
    [InlineData("tcp://remote:2376")]
    public async Task Rejects_nonlocal_context_before_querying_engine(string endpoint)
    {
        var runner = new ScriptedRunner(Success($"\"{endpoint}\""));
        var error = await Assert.ThrowsAsync<DockerCommandException>(() =>
            new WslDockerDiskUsageClient(runner).GetDiskUsageAsync("Test distro"));
        Assert.Contains("locality is unverified", error.Message);
        Assert.Single(runner.Requests);
    }

    [Fact]
    public async Task Rejects_docker_desktop_before_requesting_usage()
    {
        var runner = new ScriptedRunner(Endpoint, Measurement(null, null, Success("\"Docker Desktop\"")));
        var error = await Assert.ThrowsAsync<DockerCommandException>(() =>
            new WslDockerDiskUsageClient(runner).GetDiskUsageAsync("Test distro"));
        Assert.Contains("shared Docker Desktop Engine", error.Message);
        Assert.Equal(2, runner.Requests.Count);
    }

    [Theory]
    [InlineData(127, "execvpe(docker) failed: No such file or directory", "CLI is not installed")]
    [InlineData(1, "Cannot connect to the Docker daemon", "Cannot connect to the Docker Engine")]
    [InlineData(1, "permission denied while trying to connect", "Permission denied")]
    [InlineData(42, "", "exit code 42")]
    public async Task Reports_engine_preflight_failures(int code, string stderr, string message)
    {
        var runner = new ScriptedRunner(Endpoint, Measurement(null, null, new(code, "", stderr)));
        var error = await Assert.ThrowsAsync<DockerCommandException>(() =>
            new WslDockerDiskUsageClient(runner).GetDiskUsageAsync("Test distro"));
        Assert.Contains(message, error.Message);
        Assert.Equal(2, runner.Requests.Count);
    }

    [Theory]
    [InlineData("unverified", null, "locality is unverified")]
    [InlineData("unverified", "socket_activation", "Connecting could start the Engine")]
    [InlineData("unverified", "systemd_service_stopped", "Systemd reports docker.service as stopped or stopping")]
    [InlineData("unverified", "inspection_denied", "permissions do not allow listener inspection")]
    [InlineData("unverified", "inspection_unsupported", "Linux listener inspection is unavailable")]
    [InlineData("permission_denied", null, "Permission denied")]
    [InlineData("unavailable", null, "Cannot connect")]
    public async Task Refuses_unverified_or_inaccessible_socket_without_publishing_data(string status, string? reason, string message)
    {
        // Even a response carrying measurements cannot publish them without a successful probe.
        var probe = Success(JsonSerializer.Serialize(new
        {
            Status = status,
            Reason = reason,
            Info = Engine,
            Summary = Success(EmptySummary),
            Details = Success(EmptyDetails)
        }));
        var runner = new ScriptedRunner(Endpoint, probe);
        var error = await Assert.ThrowsAsync<DockerCommandException>(() =>
            new WslDockerDiskUsageClient(runner).GetDiskUsageAsync("Test distro"));
        Assert.Contains(message, error.Message);
        Assert.Equal(2, runner.Requests.Count);
    }

    [Fact]
    public async Task Missing_probe_binary_is_unverified()
    {
        var runner = new ScriptedRunner(Endpoint, new(127, "", "python3: not found"));
        var error = await Assert.ThrowsAsync<DockerCommandException>(() =>
            new WslDockerDiskUsageClient(runner).GetDiskUsageAsync("Test distro"));
        Assert.Contains("locality is unverified", error.Message);
        Assert.Contains("Python 3", error.Message);
        Assert.Equal(2, runner.Requests.Count);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Keeps_available_measurement_when_the_other_fails(bool summaryFails)
    {
        var summary = summaryFails ? Success("{broken") : Success(EmptySummary);
        var details = summaryFails ? Success(EmptyDetails) : new ProcessResult(1, "", "unsupported template");
        var runner = new ScriptedRunner(Endpoint, Measurement(summary, details));
        var snapshot = await new WslDockerDiskUsageClient(runner).GetDiskUsageAsync("Test distro");
        Assert.False(snapshot.IsEmpty);
        Assert.Contains(summaryFails ? "invalid data" : "unsupported template", snapshot.Warning);
        Assert.Equal(summaryFails ? null : 0m, snapshot.Categories[0].Size.Bytes);
        Assert.Equal(2, runner.Requests.Count);
    }

    [Fact]
    public async Task Fails_if_neither_measurement_can_be_parsed()
    {
        var runner = new ScriptedRunner(Endpoint, Measurement(Success("{broken"), Success("{}")));
        var error = await Assert.ThrowsAsync<DockerCommandException>(() =>
            new WslDockerDiskUsageClient(runner).GetDiskUsageAsync("Test distro"));
        Assert.Contains("disk usage summary", error.Message);
        Assert.Contains("disk usage details", error.Message);
        Assert.Equal(2, runner.Requests.Count);
    }

    [Fact]
    public async Task Cancellation_prevents_further_queries_even_if_process_returns_a_result()
    {
        using var cancellation = new CancellationTokenSource();
        var runner = new ScriptedRunner(Endpoint) { OnRequest = cancellation.Cancel };
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            new WslDockerDiskUsageClient(runner).GetDiskUsageAsync("Test distro", cancellation.Token));
        AssertRequest(Assert.Single(runner.Requests), "context", "inspect", "--format", "{{json .Endpoints.docker.Host}}");
    }

    private static ProcessResult Success(string output) => new(0, output, "");

    private static ProcessResult Measurement(ProcessResult? summary, ProcessResult? details, ProcessResult? info = null) =>
        Success(JsonSerializer.Serialize(new
        {
            Status = "verified",
            Info = info ?? Engine,
            Summary = summary,
            Details = details
        }));

    private static void AssertRequest(ProcessRequest request, params string[] dockerArguments)
    {
        Assert.Equal("wsl.exe", request.Executable);
        Assert.Equal(new[] { "-d", "Test distro", "--exec", "docker" }.Concat(dockerArguments), request.Arguments);
    }

    private sealed class ScriptedRunner(params ProcessResult[] results) : IProcessRunner
    {
        public List<ProcessRequest> Requests { get; } = [];
        public Action? OnRequest { get; init; }

        public Task<ProcessResult> RunAsync(ProcessRequest request, CancellationToken cancellationToken = default)
        {
            Requests.Add(request);
            OnRequest?.Invoke();
            return Task.FromResult(results[Requests.Count - 1]);
        }
    }
}
