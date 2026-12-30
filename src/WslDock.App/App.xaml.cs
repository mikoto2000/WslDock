using System.Windows;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using WslDock.App.ViewModels;
using WslDock.App.Services;
using WslDock.Application;
using WslDock.Infrastructure.Docker;
using WslDock.Infrastructure.Process;
using WslDock.Infrastructure.Wsl;

namespace WslDock.App;

public partial class App : System.Windows.Application
{
    private ServiceProvider? services;

    protected override void OnStartup(StartupEventArgs e)
    {
        base.OnStartup(e);
        var configuration = new ConfigurationBuilder().SetBasePath(AppContext.BaseDirectory).AddJsonFile("appsettings.json", true).Build();
        var options = new WslDockOptions { DefaultDistribution = configuration["WslDock:DefaultDistribution"] };
        if (int.TryParse(configuration["WslDock:LogTailLines"], out var tailLines)) options.LogTailLines = tailLines;

        services = CreateServices(options).BuildServiceProvider();
        MainWindow = services.GetRequiredService<MainWindow>();
        MainWindow.Show();
    }

    internal static IServiceCollection CreateServices(WslDockOptions options)
    {
        var collection = new ServiceCollection();
        collection.AddLogging(builder => builder.AddDebug());
        collection.AddSingleton(options);
        collection.AddSingleton<IProcessRunner, ProcessRunner>();
        collection.AddSingleton<ITerminalLauncher, WindowsTerminalLauncher>();
        collection.AddSingleton<IWslService, WslService>();
        collection.AddSingleton<IDockerClient, WslDockerCliClient>();
        collection.AddSingleton<IContainerExecService, WslContainerExecService>();
        collection.AddSingleton<IDockerImageClient, WslDockerImageClient>();
        collection.AddSingleton<IDockerVolumeClient, WslDockerVolumeClient>();
        collection.AddSingleton<IDockerNetworkClient, WslDockerNetworkClient>();
        collection.AddSingleton<IDockerComposeClient, WslDockerComposeClient>();
        collection.AddSingleton<IDockerDiskUsageClient, WslDockerDiskUsageClient>();
        collection.AddSingleton<IConfirmationService, MessageBoxConfirmationService>();
        collection.AddSingleton<DistributionContext>();
        collection.AddSingleton<ContainersViewModel>();
        collection.AddSingleton<ImagesViewModel>();
        collection.AddSingleton<VolumesViewModel>();
        collection.AddSingleton<NetworksViewModel>();
        collection.AddSingleton<ComposeProjectsViewModel>();
        collection.AddSingleton<DiskUsageViewModel>();
        collection.AddSingleton<MainViewModel>();
        collection.AddSingleton<MainWindow>();
        return collection;
    }

    protected override void OnExit(ExitEventArgs e)
    {
        services?.Dispose();
        base.OnExit(e);
    }
}
