using System.Text.Json;
using System.Windows;
using System.Windows.Automation.Peers;
using System.Windows.Automation.Provider;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;
using Microsoft.Extensions.DependencyInjection;
using WslDock.App.ViewModels;
using WslDock.App.Views;
using WslDock.Infrastructure.Process;

namespace WslDock.App.Tests;

public sealed class DiskUsageWindowTests
{
    [Fact]
    public async Task Window_refresh_and_management_links_use_the_production_wiring()
    {
        var completed = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var thread = new Thread(() =>
        {
            try
            {
                VerifyWindow();
                completed.SetResult();
            }
            catch (Exception error)
            {
                completed.SetException(error);
            }
            finally
            {
                Dispatcher.CurrentDispatcher.InvokeShutdown();
            }
        }) { IsBackground = true };
        thread.SetApartmentState(ApartmentState.STA);
        thread.Start();
        await completed.Task.WaitAsync(TimeSpan.FromSeconds(15));
    }

    private static void VerifyWindow()
    {
        var runner = new SyntheticRunner();
        using var services = App.CreateServices(new WslDockOptions())
            .AddSingleton<IProcessRunner>(runner)
            .BuildServiceProvider();
        var vm = services.GetRequiredService<MainViewModel>();
        var window = services.GetRequiredService<MainWindow>();
        try
        {
            window.ShowActivated = false;
            window.ShowInTaskbar = false;
            window.Opacity = 0;
            window.Show();
            var tabs = Assert.IsType<TabControl>(window.FindName("ResourceTabs"));
            var diskTab = Assert.IsType<TabItem>(window.FindName("DiskUsageTab"));
            tabs.SelectedItem = diskTab;
            Layout(window);

            var diskView = Assert.Single(Descendants<DiskUsageView>(window));
            Assert.Same(vm.DiskUsageViewModel, diskView.DataContext);
            Assert.Equal(3, runner.Requests.Count);
            var refresh = Assert.Single(Descendants<Button>(diskView), button => Equals(button.Content, "Refresh disk usage"));
            Assert.True(refresh.IsEnabled);
            var invoke = (IInvokeProvider)new ButtonAutomationPeer(refresh).GetPattern(PatternInterface.Invoke);
            invoke.Invoke();
            Layout(window);

            Assert.True(vm.DiskUsageViewModel.IsBusy);
            Assert.False(refresh.IsEnabled);
            vm.ContainersViewModel.SelectedContainer = Assert.Single(vm.ContainersViewModel.Containers);
            Assert.True(vm.ContainersViewModel.StopCommand.CanExecute(null));
            runner.Probe.SetResult(SyntheticRunner.VerifiedMeasurement());
            var measurement = vm.DiskUsageViewModel.RefreshCommand.ExecutionTask!;
            var frame = new DispatcherFrame();
            measurement.GetAwaiter().OnCompleted(() => frame.Continue = false);
            Dispatcher.PushFrame(frame);
            measurement.GetAwaiter().GetResult();
            Layout(window);

            Assert.Equal(5, runner.Requests.Count);
            var grids = Descendants<DataGrid>(diskView).ToArray();
            Assert.Equal(4, grids[0].Items.Count);
            Assert.Single(grids[1].Items);
            var labels = Descendants<TextBlock>(diskView).Select(text => text.Text.Trim()).ToArray();
            Assert.Contains(labels, label => label.StartsWith("Measured ", StringComparison.Ordinal));
            Assert.Contains(labels, label => label.Contains("VHDX") && label.Contains("share data"));

            foreach (var tab in new[] { "Containers", "Images", "Volumes" })
            {
                tabs.SelectedItem = diskTab;
                Layout(window);
                var button = Assert.Single(Descendants<Button>(window), item => Equals(item.Content, $"Open {tab}"));
                button.RaiseEvent(new RoutedEventArgs(Button.ClickEvent, button));
                Assert.Equal(tab, Assert.IsType<TabItem>(tabs.SelectedItem).Header);
            }
            Assert.Equal(5, runner.Requests.Count);

            tabs.SelectedItem = diskTab;
            Layout(window);
            invoke.Invoke();
            Layout(window);
            Assert.Equal(7, runner.Requests.Count);
            Assert.Null(vm.DiskUsageViewModel.Snapshot);
            Assert.Empty(grids[0].Items);
            Assert.Empty(grids[1].Items);
            Assert.Contains(Descendants<TextBlock>(diskView), text => text.Text.Contains("locality is unverified"));
            Assert.Contains(Descendants<TextBlock>(diskView), text => text.Text.Contains("Connecting could start the Engine"));
        }
        finally
        {
            window.Close();
        }
    }

    private static void Layout(Window window)
    {
        var size = new Size(window.Width, window.Height);
        window.Measure(size);
        window.Arrange(new Rect(size));
        window.UpdateLayout();
        Dispatcher.CurrentDispatcher.Invoke(() => { }, DispatcherPriority.ApplicationIdle);
    }

    private static IEnumerable<T> Descendants<T>(DependencyObject parent) where T : DependencyObject
    {
        for (var i = 0; i < VisualTreeHelper.GetChildrenCount(parent); i++)
        {
            var child = VisualTreeHelper.GetChild(parent, i);
            if (child is T match) yield return match;
            foreach (var descendant in Descendants<T>(child)) yield return descendant;
        }
    }

    private sealed class SyntheticRunner : IProcessRunner
    {
        public List<ProcessRequest> Requests { get; } = [];
        public TaskCompletionSource<ProcessResult> Probe { get; } = new();

        public Task<ProcessResult> RunAsync(ProcessRequest request, CancellationToken cancellationToken = default)
        {
            Requests.Add(request);
            return Requests.Count switch
            {
                1 => Success("Synthetic WSL\n"),
                2 => Success("\"28.5.2\""),
                3 => Success("""{"ID":"ctr","Names":"web","State":"running"}"""),
                4 or 6 => Success("\"unix:///var/run/docker.sock\""),
                5 => Probe.Task,
                7 => Success("""{"Status":"unverified","Reason":"socket_activation"}"""),
                _ => throw new InvalidOperationException("Unexpected process request.")
            };
        }

        public static ProcessResult VerifiedMeasurement() => new(0, JsonSerializer.Serialize(new
        {
            Status = "verified",
            Info = new ProcessResult(0, "\"Synthetic Linux\"", ""),
            Summary = new ProcessResult(0, """
                {"Type":"Images","TotalCount":"1","Size":"1MB","Reclaimable":"0B"}
                {"Type":"Containers","TotalCount":"0","Size":"0B","Reclaimable":"0B"}
                {"Type":"Local Volumes","TotalCount":"0","Size":"0B","Reclaimable":"0B"}
                {"Type":"Build Cache","TotalCount":"0","Size":"0B","Reclaimable":"0B"}
                """, ""),
            Details = new ProcessResult(0, """
                {"Images":[{"Id":"img","Name":"web","Tag":"latest","Size":"1MB","SharedSize":"0B","Usage":"1"}],
                 "Containers":[],"Local Volumes":[],"Build Cache":[]}
                """, "")
        }), "");

        private static Task<ProcessResult> Success(string output) => Task.FromResult(new ProcessResult(0, output, ""));
    }
}
