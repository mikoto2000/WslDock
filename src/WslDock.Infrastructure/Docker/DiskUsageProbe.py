"""Verify a WSL Unix listener before running the read-only Docker measurements."""

import base64
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import subprocess
import sys
from typing import NamedTuple


class Listener(NamedTuple):
    status: str
    peer_pid: int = 0
    uid: int = 0
    instance: tuple = ()


UNVERIFIED = Listener("unverified")
STOPPED = Listener("stopped")
UNAVAILABLE = Listener("unavailable")
SYSTEMD_PROPERTIES = (
    "Id,LoadState,ActiveState,SubState,Job,Listen,Accept,Triggers,TriggeredBy,"
    "MainPID,ControlPID,InvocationID"
)


def same_socket(path, socket_stat):
    try:
        return os.path.samestat(os.stat(path), socket_stat)
    except OSError:
        return False


def systemd_units():
    # Read effective local units without starting either one.
    env = dict(os.environ)
    env.pop("DBUS_SYSTEM_BUS_ADDRESS", None)
    env.pop("SYSTEMD_BUS_ADDRESS", None)
    try:
        result = subprocess.run(
            ["systemctl", "--system", "--no-pager", "--all", "show",
             f"--property={SYSTEMD_PROPERTIES}", "docker.socket", "docker.service"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=5, env=env
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode != 0:
        return {}
    units = {}
    for block in re.split(r"\n\s*\n", result.stdout.strip()):
        pairs = [line.split("=", 1) for line in block.splitlines() if "=" in line]
        properties = dict(pairs)
        if len(pairs) != len(properties) or properties.get("Id") in units:
            return {}
        units[properties.get("Id")] = properties
    return units


def uses_activation(process):
    arguments = (process / "cmdline").read_bytes().split(b"\0")
    return any(argument.startswith((b"fd://", b"-Hfd://", b"--host=fd://"))
               for argument in arguments)


def systemd_listener(socket_stat):
    if Path("/proc/1/comm").read_text().strip() != "systemd":
        return None

    units = systemd_units()
    unit = units.get("docker.socket", {})
    service = units.get("docker.service", {})
    address = unit.get("Listen", "")
    if address not in ("/run/docker.sock (Stream)", "/var/run/docker.sock (Stream)"):
        return None
    path = address.split(" ", 1)[0]
    if not same_socket(path, socket_stat):
        return None
    if (os.path.realpath(path) not in ("/run/docker.sock", "/var/run/docker.sock")
            or unit.get("LoadState") != "loaded" or unit.get("Accept") != "no"
            or unit.get("Triggers") != "docker.service" or service.get("LoadState") != "loaded"
            or service.get("TriggeredBy") != "docker.socket"):
        return UNVERIFIED

    state = service.get("ActiveState")
    if state in ("inactive", "failed", "deactivating"):
        return STOPPED
    if state == "activating" or unit.get("Job") or service.get("Job"):
        return UNAVAILABLE
    if (unit.get("ActiveState") != "active" or unit.get("SubState") != "running"
            or state != "active" or service.get("SubState") != "running"
            or service.get("ControlPID") != "0"):
        return UNVERIFIED

    pid_value = service.get("MainPID", "")
    ids = (unit.get("InvocationID", ""), service.get("InvocationID", ""))
    if (not pid_value.isdecimal()
            or any(not re.fullmatch(r"[0-9a-f]{32}", identity) or int(identity, 16) == 0 for identity in ids)):
        return UNVERIFIED
    pid = int(pid_value)
    if not is_dockerd(pid, 0) or not uses_activation(Path("/proc") / str(pid)):
        return UNVERIFIED
    return Listener("running", 1, 0, (pid, *ids))


def direct_listener(socket_stat):
    inodes = set()
    for line in Path("/proc/net/unix").read_text().splitlines()[1:]:
        fields = line.split(maxsplit=7)
        if (len(fields) == 8 and fields[3:6] == ["00010000", "0001", "01"]
                and fields[7].startswith("/") and same_socket(fields[7], socket_stat)):
            inodes.add(fields[6])
    if len(inodes) != 1:
        return UNVERIFIED
    target = f"socket:[{next(iter(inodes))}]"

    for process in Path("/proc").iterdir():
        if not process.name.isdecimal():
            continue
        try:
            if (process / "comm").read_text().strip() != "dockerd" or uses_activation(process):
                continue
            uid = process.stat().st_uid
            for descriptor in (process / "fd").iterdir():
                try:
                    if os.readlink(descriptor) == target and is_dockerd(int(process.name), uid):
                        return Listener("running", int(process.name), uid, (target,))
                except FileNotFoundError:
                    continue
        except OSError:
            continue
    return UNVERIFIED


def identify_listener(socket_stat):
    if os.readlink("/proc/self") != str(os.getpid()):
        return UNVERIFIED
    managed = systemd_listener(socket_stat)
    return managed if managed is not None else direct_listener(socket_stat)


class ListenerChanged(Exception):
    pass


def is_dockerd(pid, uid):
    if pid <= 0:
        return False

    # The kernel returns the peer PID as seen in our PID namespace. Ensure
    # /proc also uses that namespace before looking up the PID.
    try:
        if os.readlink("/proc/self") != str(os.getpid()):
            return False
        process = Path("/proc") / str(pid)
        try:
            return Path(os.readlink(process / "exe")).name == "dockerd"
        except PermissionError:
            # A regular Docker group member may have no access to the root
            # daemon's executable link. Only trust process names from root.
            if uid != 0:
                return False
            credentials = next(
                (line.split()[1:3] for line in (process / "status").read_text().splitlines()
                 if line.startswith("Uid:")), []
            )
            command = (process / "cmdline").read_bytes().partition(b"\0")[0]
            return (
                credentials == ["0", "0"]
                and (process / "comm").read_text().strip() == "dockerd"
                and Path(os.fsdecode(command)).name == "dockerd"
            )
    except OSError:
        return False


def run_docker(socket_fd, host, *arguments):
    result = subprocess.run(
        ["docker", "--host", host, *arguments],
        pass_fds=(socket_fd,), capture_output=True, encoding="utf-8", errors="replace"
    )
    return {
        "ExitCode": result.returncode,
        "StandardOutput": result.stdout,
        "StandardError": result.stderr,
    }


def measure(socket_fd, detail_format):
    socket_stat = os.fstat(socket_fd)
    if not stat.S_ISSOCK(socket_stat.st_mode):
        return {"Status": "unverified"}

    listener = identify_listener(socket_stat)
    if listener.status != "running":
        return {"Status": listener.status}

    # An O_PATH descriptor follows the original path exactly once. Both the
    # probe and its children resolve this procfs link to the same socket inode.
    socket_path = f"/proc/self/fd/{socket_fd}"
    credentials = struct.Struct("iII")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(5)
        peer.connect(socket_path)
        pid, uid, _ = credentials.unpack(
            peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size)
        )
        if (pid, uid) != (listener.peer_pid, listener.uid):
            return {"Status": "unverified"}

    host = f"unix://{socket_path}"

    def require_same_listener():
        observed = identify_listener(socket_stat)
        if observed != listener:
            raise ListenerChanged(observed.status if observed.status != "running" else "unverified")

    def query(*arguments):
        require_same_listener()
        result = run_docker(socket_fd, host, *arguments)
        require_same_listener()
        return result

    info = query("info", "--format", "{{json .OperatingSystem}}")
    response = {"Status": "verified", "Info": info}
    try:
        operating_system = json.loads(info["StandardOutput"]) if info["ExitCode"] == 0 else None
    except ValueError:
        operating_system = None
    if not isinstance(operating_system, str) or not operating_system.strip():
        return response
    if "docker desktop" in operating_system.lower():
        return response

    response["Summary"] = query("system", "df", "--format", "json")
    response["Details"] = query("system", "df", "--verbose", "--format", detail_format)
    return response


def probe(socket_path, detail_format):
    try:
        socket_fd = os.open(socket_path, os.O_PATH)
        try:
            return measure(socket_fd, detail_format)
        finally:
            os.close(socket_fd)
    except PermissionError:
        return {"Status": "permission_denied"}
    except ListenerChanged as error:
        return {"Status": str(error)}
    except (ConnectionRefusedError, TimeoutError):
        return {"Status": "unavailable"}
    except FileNotFoundError as error:
        return {"Status": "unavailable" if error.filename == socket_path else "unverified"}
    except OSError:
        return {"Status": "unverified"}


if __name__ == "__main__":
    request = json.loads(base64.b64decode(sys.argv[1]))
    print(json.dumps(probe(request["SocketPath"], request["DetailFormat"])))
