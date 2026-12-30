# WslDock

WslDock is a lightweight Windows desktop application for managing Docker Engine running inside WSL2.

## Overview

WslDock provides a native WPF interface for managing Docker resources in a selected WSL2 distribution. It runs the Docker CLI through `wsl.exe` and works without Docker Desktop.

## Download and run

Use Windows 11 x64 with WSL2 enabled and at least one installed WSL2 distribution. The target distribution needs the Docker CLI and a running Docker Engine accessible to your WSL user.

1. Download [`WslDock-0.2.0-win-x64.zip`](https://github.com/mikoto2000/WslDock/releases/download/v0.2.0/WslDock-0.2.0-win-x64.zip) from the [v0.2.0 release](https://github.com/mikoto2000/WslDock/releases/tag/v0.2.0).
2. Extract the entire ZIP to a folder.
3. Open `WslDock.App.exe` in the extracted folder.

The ZIP is self-contained and includes the .NET Desktop Runtime. To run a source checkout, see [Development](#development) for the SDK requirement and command.

## Quick start

1. Choose an already-running distribution in **WSL Distribution** and check the **Docker Engine** status at the top of the window.
2. In **Containers**, check the **Name**, **Image**, **State**, **Status**, and **Ports** columns. To inspect images or volumes, open **Images** or **Volumes** and select **Refresh**.
3. Open **Disk Usage** and select **Refresh disk usage** to measure the selected environment.

WslDock runs commands inside the distribution at startup or when you select it. Disk Usage also runs commands inside the distribution. These `wsl.exe` calls can start a stopped distribution.

## Features

- WSL distribution discovery and selection
- Docker Engine availability classification
- Container listing with name, image, state, status, and ports
- Start, stop, restart, confirmed safe removal, and historical logs
- Interactive Exec for running containers in a new Windows default terminal
- Image listing, pull, safe remove, and confirmed unused-image prune
- Volume and network listing, safe remove, and confirmed prune
- Protection for Docker's `bridge`, `host`, and `none` networks
- Docker Compose project discovery, service state, up, restart, logs, and confirmed down
- Compose service-container start, stop, restart, confirmed remove, logs, and interactive exec
- On-demand Disk Usage summaries and details for supported local Docker Engine configurations
- Manual refresh, busy-state command protection, cancellation on exit, and concise errors
- Structured process arguments and debug logging

Docker Compose management requires the Docker Compose v2 plugin (`docker compose`). Compose v1 (`docker-compose`) is not supported.

Compose service operations act on the container selected in the service list. For a scaled service, only that selected replica is affected. Project-level operations act on the whole Compose project.

## Disk Usage

**Refresh disk usage** measures the selected distribution on demand. The **Measured** timestamp identifies the current snapshot. Changing distributions clears the previous result.

The summary lists **Items**, **Usage**, and **Reclaimable estimate** for **Images**, **Containers**, **Local Volumes**, and **Build Cache**. The details below show each resource's name, ID, state, size, and reclaimable estimate. They show the largest sizes first by default. Enable **Smallest first** to reverse the size order. Unknown sizes stay at the bottom in both orders. Use **Open Containers**, **Open Images**, or **Open Volumes** to navigate to the corresponding tab.

### Reading the numbers

- **Usage** is logical Docker usage. A container's **Size** covers its writable layer and excludes logs and bind mounts.
- **Reclaimable estimate** is the amount of Docker data that might be reclaimed. Shared image layers and build cache can overlap, so adding up detail sizes cannot tell you how much space will be reclaimed. The summary and details are collected separately, so their counts can differ if resources change during the refresh.
- The tab does not measure the WSL virtual disk (VHDX), Windows drive usage, or how much free space Windows would gain.
- `Unknown` means a value could not be obtained or estimated. `(incomplete)` means some data is missing. `0 B` means the value was reported as zero.
- **No Docker resources reported.** indicates a confirmed empty result. With **Disk usage partially available.**, the available data is displayed alongside a warning. **Disk usage measurement failed.** comes with a diagnostic. Before a measurement succeeds, the absence of results does not indicate zero usage.

The table uses synthetic data to illustrate how to read the summary and details.

| Where | Example values | How to read them |
| --- | --- | --- |
| Images summary | Usage `1.1 MB`, Reclaimable estimate `150 kB (13%)` | The estimate applies to the category as a whole. |
| Stopped container detail | State `Unused (exited)`, Size `950 kB`, Reclaimable estimate `950 kB` | The estimate covers the container's writable layer. |
| Local Volumes summary | Usage `1 MB (incomplete)`, Reclaimable estimate `Unknown` | At least one size is missing. A measured empty volume in the same snapshot can still show `0 B`. |

### Supported Docker configurations

Disk Usage verifies that an already-running `dockerd` in the selected distribution is listening directly on the local Unix socket before connecting to the Engine. Verification needs `python3` 3.7 or later, Linux Unix socket diagnostics, kernel support for `pidfd_open` and `pidfd_getfd`, and glibc 2.36 or later to provide those functions. Your WSL user also needs existing permission to inspect the listening descriptor, which can require more access than connecting to the Docker socket. Disk Usage skips remote, forwarded, or otherwise unverified endpoints. The shared Docker Desktop Engine is also unsupported for disk usage.

For standard systemd socket activation, a path matching an active `docker.socket` is marked unverified and Disk Usage skips the connection even if the Engine is already running. When systemd reports that `docker.service` is stopped or stopping, the diagnostic can report that state. An inactive socket unit leaves the usual direct-listener check in place. Standard socket-activation state detection and measurement when the Engine is confirmed running are tracked in [#3](https://github.com/mikoto2000/WslDock/issues/3).

The Disk Usage refresh issues no start, stop, removal, prune, or VHDX compaction commands. Its Engine connection check applies to the measurement only. The separate **Containers** status refresh at startup and on distribution selection uses `docker info`, which can trigger Docker socket activation. Even the Disk Usage refresh can start a stopped WSL distribution by invoking `wsl.exe`.

The Disk Usage behavior described here was checked against the implementation and synthetic tests. Live WSL2 and Docker Engine behavior, Linux socket inspection permissions, and measurement with standard systemd socket activation were not verified on a live setup for this guide.

## Configuration

For the ZIP distribution, use `appsettings.json` beside `WslDock.App.exe`. For a source checkout, use [`src/WslDock.App/appsettings.json`](src/WslDock.App/appsettings.json). The `WslDock` section contains two settings.

- `DefaultDistribution` sets a preferred distribution name. The default is `null`.
- `LogTailLines` sets the maximum number of historical log lines. The default is `500`.

## Non-goals

WslDock does not provide builds, image push/tag, registry login, resource creation UI, Compose editing or new-project creation, an embedded terminal, streaming events or stats, Kubernetes, daemon installation, or daemon configuration.

## Development

For a source checkout, use Windows and the .NET SDK specified in [`global.json`](global.json). The current setting is `10.0.400` with patch roll-forward in the same SDK feature band. Run these commands from the repository root to restore, build, and test.

```powershell
dotnet restore
dotnet build
dotnet test
dotnet build -c Release
```

To launch the app from the source checkout, run the following command from the repository root.

```powershell
dotnet run --project src/WslDock.App/WslDock.App.csproj
```

### Release packaging

Use tags of the form `vMAJOR.MINOR.PATCH`. A tag push runs the [**Build and release** workflow](.github/workflows/release.yml), which builds a self-contained Windows x64 ZIP and attaches it to a GitHub Release. The package version omits the leading `v`. For example, a future `v0.2.1` tag would produce `WslDock-0.2.1-win-x64.zip`.

A manual workflow run on a branch publishes a workflow artifact with version `0.0.0-ci.<run_number>`. Attaching a ZIP to a GitHub Release requires a tag ref.

## Architecture

```text
WslDock.App            -> WslDock.Application -> WslDock.Domain
WslDock.App            -> WslDock.Infrastructure (startup composition)
WslDock.Infrastructure -> WslDock.Application -> WslDock.Domain
```

`WslDock.App` contains WPF/MVVM and dependency composition. `WslDock.Application` defines use-case boundaries. `WslDock.Domain` contains pure models. `WslDock.Infrastructure` owns process execution, WSL parsing, and Docker CLI parsing/calls. The shell selects the WSL distribution. Each tab owns its data and clears it when the shared selection changes. The Containers and Compose tabs share container state rules and use the same application contracts for container operations. Unit tests use fake process and Docker clients and do not require WSL or Docker.

```text
WPF View -> ViewModel -> Application abstraction -> Infrastructure CLI client
         -> IProcessRunner -> wsl.exe -> docker / docker compose -> Docker Engine
```

All resource screens share one selected WSL distribution context. Long-running operations remain asynchronous, and CLI values are passed as individual process arguments rather than shell command strings.

### Container Exec

Select a running container and choose **Exec** to open an interactive shell in a new Windows terminal. WslDock checks `/bin/bash` first, falls back to `/bin/sh`, and reports an error without opening a terminal when neither shell exists. The selected WSL distribution and its Docker CLI are used. WslDock does not embed a terminal or redirect the interactive session through WPF.

```text
Containers ViewModel -> Container Exec service -> wsl.exe / docker exec test
                     -> Terminal launcher -> Windows default terminal
                     -> wsl.exe -> docker exec -it -> Container shell
```
