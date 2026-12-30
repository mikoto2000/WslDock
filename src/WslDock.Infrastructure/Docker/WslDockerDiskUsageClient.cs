using System.Text.Json;
using WslDock.Application;
using WslDock.Domain;
using WslDock.Infrastructure.Process;

namespace WslDock.Infrastructure.Docker;

public sealed class WslDockerDiskUsageClient(IProcessRunner runner) : IDockerDiskUsageClient
{
    private const string VerificationFailure =
        "Docker Engine locality is unverified. Disk usage requires a verified direct dockerd listener in the selected WSL distribution.";
    private const string ProbeLauncher = "import base64,sys;exec(base64.b64decode(sys.argv.pop(1)))";
    private static readonly Lazy<string> ProbeScript = new(LoadProbe);

    private static readonly string DetailFormat =
        """
        {"Images":[{{range $i, $v := .Images}}{{if $i}},{{end}}{"Id":{{json $v.ID}},"Name":{{json $v.Repository}},"Tag":{{json $v.Tag}},"Size":{{json $v.Size}},"SharedSize":{{json $v.SharedSize}},"Usage":{{json $v.Containers}}}{{end}}],
        "Containers":[{{range $i, $v := .Containers}}{{if $i}},{{end}}{"Id":{{json $v.ID}},"Name":{{json $v.Names}},"Size":{{json $v.Size}},"Usage":{{json $v.State}}}{{end}}],
        "Local Volumes":[{{range $i, $v := .Volumes}}{{if $i}},{{end}}{"Id":{{json $v.Name}},"Size":{{json $v.Size}},"Usage":{{json $v.Links}}}{{end}}],
        "Build Cache":[{{range $i, $v := .BuildCache}}{{if $i}},{{end}}{"Id":{{json $v.ID}},"Name":{{json $v.CacheType}},"Size":{{json $v.Size}},"Usage":{{json $v.InUse}}}{{end}}]}
        """.ReplaceLineEndings("");

    public async Task<DockerDiskUsageSnapshot> GetDiskUsageAsync(string distribution, CancellationToken cancellationToken = default)
    {
        cancellationToken.ThrowIfCancellationRequested();
        var command = new WslDockerCommand(runner, executeDirectly: true);
        var endpointResult = await command.RunAsync(distribution,
            ["context", "inspect", "--format", "{{json .Endpoints.docker.Host}}"], cancellationToken).ConfigureAwait(false);
        cancellationToken.ThrowIfCancellationRequested();
        var endpoint = ReadIdentity(endpointResult, "resolve the Docker context");
        if (!endpoint.StartsWith("unix:///", StringComparison.Ordinal) ||
            endpoint.Length == "unix:///".Length || endpoint.Any(char.IsControl))
        {
            throw new DockerCommandException(VerificationFailure);
        }

        var input = Convert.ToBase64String(JsonSerializer.SerializeToUtf8Bytes(
            new { SocketPath = endpoint["unix://".Length..], DetailFormat }));
        var result = await runner.RunAsync(new ProcessRequest("wsl.exe",
            "-d", distribution, "--exec", "python3", "-I", "-c", ProbeLauncher, ProbeScript.Value, input),
            cancellationToken).ConfigureAwait(false);
        cancellationToken.ThrowIfCancellationRequested();
        var response = ReadProbeResponse(result);

        if (ReadIdentity(response.Info, "identify the Docker Engine").Contains("Docker Desktop", StringComparison.OrdinalIgnoreCase))
            throw new DockerCommandException("Disk usage is unavailable for the shared Docker Desktop Engine.");

        if (response.Summary is null || response.Details is null)
            throw new DockerCommandException("Docker returned an invalid disk usage measurement.");

        return DockerDiskUsageParser.Parse(response.Summary, response.Details);
    }

    private static string LoadProbe()
    {
        using var script = typeof(WslDockerDiskUsageClient).Assembly.GetManifestResourceStream("WslDock.DiskUsageProbe.py")
            ?? throw new InvalidOperationException("The Docker locality probe is missing.");
        using var buffer = new MemoryStream();
        script.CopyTo(buffer);
        return Convert.ToBase64String(buffer.ToArray());
    }

    private static ProbeResponse ReadProbeResponse(ProcessResult result)
    {
        if (!result.IsSuccess)
        {
            throw new DockerCommandException($"{VerificationFailure} The probe requires Python 3 in this distribution.");
        }

        ProbeResponse? response;
        try
        {
            response = JsonSerializer.Deserialize<ProbeResponse>(result.StandardOutput);
        }
        catch (JsonException)
        {
            throw new DockerCommandException(VerificationFailure);
        }

        return response switch
        {
            { Status: "verified", Info: not null } => response,
            { Status: "permission_denied" } => throw new DockerCommandException(
                "Permission denied while checking the Docker socket. Check access to the Docker Engine in this distribution."),
            { Status: "unavailable" } => throw new DockerCommandException(
                "Cannot connect to the Docker Engine. Check whether it is running in this distribution."),
            { Status: "unverified", Reason: "socket_activation" } => throw new DockerCommandException(
                "Docker Engine locality is unverified. The endpoint matches an active systemd socket configuration. Connecting could start the Engine."),
            { Status: "unverified", Reason: "systemd_service_stopped" } => throw new DockerCommandException(
                "Docker Engine locality is unverified. Systemd reports docker.service as stopped or stopping. Connecting could start the Engine."),
            { Status: "unverified", Reason: "inspection_denied" } => throw new DockerCommandException(
                $"{VerificationFailure} Current process permissions do not allow listener inspection."),
            { Status: "unverified", Reason: "inspection_unsupported" } => throw new DockerCommandException(
                $"{VerificationFailure} Linux listener inspection is unavailable on this distribution."),
            _ => throw new DockerCommandException(VerificationFailure)
        };
    }

    private sealed record ProbeResponse(string? Status, ProcessResult Info, ProcessResult? Summary, ProcessResult? Details, string? Reason);

    private static string ReadIdentity(ProcessResult result, string operation)
    {
        if (!result.IsSuccess) throw new DockerCommandException(DescribeFailure(result, operation));
        try
        {
            if (JsonSerializer.Deserialize<string>(result.StandardOutput) is { } value && !string.IsNullOrWhiteSpace(value))
                return value;
        }
        catch (JsonException)
        {
            // Report an invalid response without echoing the configuration.
        }
        throw new DockerCommandException($"Docker returned an invalid response while trying to {operation}.");
    }

    internal static string DescribeFailure(ProcessResult result, string operation)
    {
        var error = result.StandardError.Trim();
        if (result.ExitCode == 127 || error.Contains("execvpe(docker) failed: No such file", StringComparison.OrdinalIgnoreCase))
            return "Docker CLI is not installed or is not on the PATH in this distribution.";
        if (error.Contains("permission denied", StringComparison.OrdinalIgnoreCase))
            return $"Permission denied while trying to {operation}. Check access to the Docker configuration and socket.";
        if (error.Contains("cannot connect", StringComparison.OrdinalIgnoreCase) ||
            error.Contains("connection refused", StringComparison.OrdinalIgnoreCase) ||
            error.Contains("is the docker daemon running", StringComparison.OrdinalIgnoreCase))
            return "Cannot connect to the Docker Engine. Check whether it is running in this distribution.";

        return error.Length == 0
            ? $"Docker could not {operation} (exit code {result.ExitCode})."
            : $"Docker could not {operation}. {error}";
    }
}
