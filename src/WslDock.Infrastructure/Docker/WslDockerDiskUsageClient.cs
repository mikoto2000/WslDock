using System.Text.Json;
using WslDock.Application;
using WslDock.Domain;
using WslDock.Infrastructure.Process;

namespace WslDock.Infrastructure.Docker;

public sealed class WslDockerDiskUsageClient(IProcessRunner runner) : IDockerDiskUsageClient
{
    private readonly WslDockerCommand command = new(runner, executeDirectly: true);

    private static readonly string DetailFormat =
        """
        {"Images":[{{range $i, $v := .Images}}{{if $i}},{{end}}{"Id":{{json $v.ID}},"Name":{{json $v.Repository}},"Tag":{{json $v.Tag}},"Size":{{json $v.Size}},"Usage":{{json $v.Containers}}}{{end}}],
        "Containers":[{{range $i, $v := .Containers}}{{if $i}},{{end}}{"Id":{{json $v.ID}},"Name":{{json $v.Names}},"Size":{{json $v.Size}},"Usage":{{json $v.State}}}{{end}}],
        "Local Volumes":[{{range $i, $v := .Volumes}}{{if $i}},{{end}}{"Id":{{json $v.Name}},"Size":{{json $v.Size}},"Usage":{{json $v.Links}}}{{end}}],
        "Build Cache":[{{range $i, $v := .BuildCache}}{{if $i}},{{end}}{"Id":{{json $v.ID}},"Name":{{json $v.CacheType}},"Size":{{json $v.Size}},"Usage":{{json $v.InUse}}}{{end}}]}
        """.ReplaceLineEndings("");

    public async Task<DockerDiskUsageSnapshot> GetDiskUsageAsync(string distribution, CancellationToken cancellationToken = default)
    {
        var endpointResult = await RunAsync(
            ["context", "inspect", "--format", "{{json .Endpoints.docker.Host}}"]).ConfigureAwait(false);
        var endpoint = ReadIdentity(endpointResult, "resolve the Docker context");
        if (!endpoint.StartsWith("unix:///", StringComparison.Ordinal) ||
            endpoint.Length == "unix:///".Length || endpoint.Any(char.IsControl))
        {
            throw new DockerCommandException("Disk usage requires a local Docker Engine Unix socket in this distribution.");
        }

        var info = await RunAsync(["--host", endpoint, "info", "--format", "{{json .OperatingSystem}}"]).ConfigureAwait(false);
        if (ReadIdentity(info, "identify the Docker Engine").Contains("Docker Desktop", StringComparison.OrdinalIgnoreCase))
            throw new DockerCommandException("Disk usage is unavailable for the shared Docker Desktop Engine.");

        var summary = await RunAsync(["--host", endpoint, "system", "df", "--format", "json"]).ConfigureAwait(false);
        var details = await RunAsync(["--host", endpoint, "system", "df", "--verbose", "--format", DetailFormat]).ConfigureAwait(false);
        cancellationToken.ThrowIfCancellationRequested();
        return DockerDiskUsageParser.Parse(summary, details);

        async Task<ProcessResult> RunAsync(IReadOnlyList<string> arguments)
        {
            cancellationToken.ThrowIfCancellationRequested();
            var result = await command.RunAsync(distribution, arguments, cancellationToken).ConfigureAwait(false);
            cancellationToken.ThrowIfCancellationRequested();
            return result;
        }
    }

    private static string ReadIdentity(ProcessResult result, string operation)
    {
        if (!result.IsSuccess) throw new DockerCommandException(DescribeFailure(result, operation));
        try
        {
            if (JsonSerializer.Deserialize<string>(result.StandardOutput) is { Length: > 0 } value)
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
