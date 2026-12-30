using WslDock.Domain;

namespace WslDock.Application;

public interface IDockerDiskUsageClient
{
    Task<DockerDiskUsageSnapshot> GetDiskUsageAsync(string distribution, CancellationToken cancellationToken = default);
}
