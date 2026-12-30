"""Verify a WSL Unix listener before running the read-only Docker measurements."""

import base64
import ctypes
import errno
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
from typing import NamedTuple


class Listener(NamedTuple):
    status: str
    reason: str = ""
    instance: tuple = ()


UNVERIFIED = Listener("unverified")
UNAVAILABLE = Listener("unavailable")
ACTIVATION = Listener("unverified", "socket_activation")
SYSTEMD_SERVICE_STOPPED = Listener("unverified", "systemd_service_stopped")
INSPECTION_DENIED = Listener("unverified", "inspection_denied")
INSPECTION_UNSUPPORTED = Listener("unverified", "inspection_unsupported")
SYSTEMD_PROPERTIES = (
    "Id,LoadState,ActiveState,Listen,Triggers,TriggeredBy"
)

# Linux Unix socket diagnostic protocol. The diagnostic request goes to the
# kernel over netlink and never opens a connection to the Engine listener.
NETLINK_SOCK_DIAG = 4
SOCK_DIAG_BY_FAMILY = 20
NLM_F_REQUEST = 1
TCP_LISTEN = 10
UDIAG_SHOW_VFS = 2
UNIX_DIAG_VFS = 1
NO_COOKIE = 0xFFFFFFFF
NETLINK_HEADER = struct.Struct("=IHHII")
DIAG_REQUEST = struct.Struct("=BBHIIIII")
DIAG_MESSAGE = struct.Struct("=BBBBIII")
NETLINK_ATTRIBUTE = struct.Struct("=HH")
CREDENTIALS = struct.Struct("iII")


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


def systemd_listener(socket_stat):
    if Path("/proc/1/comm").read_text().strip() != "systemd":
        return None

    units = systemd_units()
    unit = units.get("docker.socket", {})
    service = units.get("docker.service", {})
    # Listen is configuration, which can still name a path now used by a
    # direct listener while the socket unit is inactive.
    if unit.get("ActiveState") != "active":
        return None
    address = unit.get("Listen", "")
    if address not in ("/run/docker.sock (Stream)", "/var/run/docker.sock (Stream)"):
        return None
    path = address.split(" ", 1)[0]
    if not same_socket(path, socket_stat):
        return None
    if (unit.get("LoadState") == "loaded" and unit.get("Triggers") == "docker.service"
            and service.get("LoadState") == "loaded" and service.get("TriggeredBy") == "docker.socket"
            and service.get("ActiveState") in ("inactive", "failed", "deactivating")):
        return SYSTEMD_SERVICE_STOPPED
    return ACTIVATION


def uses_activation(process):
    arguments = (process / "cmdline").read_bytes().split(b"\0")
    return any(argument.startswith((b"fd://", b"-Hfd://", b"--host=fd://"))
               for argument in arguments)


def socket_vfs_identity(reply, inode):
    if len(reply) < NETLINK_HEADER.size + DIAG_MESSAGE.size:
        return None
    length, kind, _, sequence, _ = NETLINK_HEADER.unpack_from(reply)
    if (kind != SOCK_DIAG_BY_FAMILY or sequence != 1
            or not NETLINK_HEADER.size + DIAG_MESSAGE.size <= length <= len(reply)):
        return None
    family, socket_type, state, _, observed_inode, _, _ = DIAG_MESSAGE.unpack_from(reply, NETLINK_HEADER.size)
    if (family, socket_type, state, observed_inode) != (socket.AF_UNIX, socket.SOCK_STREAM, TCP_LISTEN, inode):
        return None
    offset = NETLINK_HEADER.size + DIAG_MESSAGE.size
    while offset + NETLINK_ATTRIBUTE.size <= length:
        attr_length, attr_type = NETLINK_ATTRIBUTE.unpack_from(reply, offset)
        if attr_length < NETLINK_ATTRIBUTE.size or offset + attr_length > length:
            return None
        if attr_type == UNIX_DIAG_VFS and attr_length == NETLINK_ATTRIBUTE.size + 8:
            return struct.unpack_from("=II", reply, offset + NETLINK_ATTRIBUTE.size)
        offset += (attr_length + 3) & ~3
    return None


def listener_matches_path(inode, socket_stat):
    if not (0 < inode <= NO_COOKIE and 0 < socket_stat.st_ino <= NO_COOKIE):
        return False
    request = DIAG_REQUEST.pack(socket.AF_UNIX, 0, 0, 1 << TCP_LISTEN, inode, UDIAG_SHOW_VFS, NO_COOKIE, NO_COOKIE)
    header = NETLINK_HEADER.pack(NETLINK_HEADER.size + len(request), SOCK_DIAG_BY_FAMILY, NLM_F_REQUEST, 1, 0)
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_SOCK_DIAG) as diagnostic:
        diagnostic.settimeout(2)
        diagnostic.sendto(header + request, (0, 0))
        reply, sender = diagnostic.recvfrom(4096)
    if sender != (0, 0):
        return False
    device = (os.major(socket_stat.st_dev) << 20) | os.minor(socket_stat.st_dev)
    return socket_vfs_identity(reply, inode) == (socket_stat.st_ino, device)


def pidfd_call(function, *arguments):
    fd = function(*arguments)
    if fd < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return fd


def verify_direct_listener(pid, descriptor, inode, socket_stat):
    # Only inspect the descriptor of the local candidate. Never accept or
    # connect on this descriptor, or change its state or the daemon's access.
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        open_pid = libc.pidfd_open
        copy_fd = libc.pidfd_getfd
    except AttributeError:
        return INSPECTION_UNSUPPORTED

    process_fd = pidfd_call(open_pid, pid, 0)
    try:
        fd = pidfd_call(copy_fd, process_fd, descriptor, 0)
        try:
            listener = socket.socket(fileno=fd)
        except OSError:
            os.close(fd)
            raise
        with listener:
            if (listener.family != socket.AF_UNIX or listener.type != socket.SOCK_STREAM
                    or os.fstat(fd).st_ino != inode
                    or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
                return UNVERIFIED
            listener_pid, uid, _ = CREDENTIALS.unpack(
                listener.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, CREDENTIALS.size)
            )
            # Linux records the credentials of the process calling listen().
            # An inherited systemd listener still carries systemd's credentials.
            if listener_pid != pid or not listener_matches_path(inode, socket_stat):
                return UNVERIFIED
            return Listener("running", instance=(pid, uid, inode))
    finally:
        os.close(process_fd)


def direct_listener(socket_stat):
    inodes = set()
    for line in Path("/proc/net/unix").read_text().splitlines()[1:]:
        fields = line.split(maxsplit=7)
        if (len(fields) == 8 and fields[3:6] == ["00010000", "0001", "01"]
                and fields[7].startswith("/") and same_socket(fields[7], socket_stat)):
            if fields[6].isdecimal():
                inodes.add(int(fields[6]))
    if len(inodes) != 1:
        return UNVERIFIED
    inode = next(iter(inodes))
    target = f"socket:[{inode}]"
    executable = shutil.which("dockerd")
    if executable is None:
        return UNVERIFIED
    executable_stat = os.stat(executable)
    denied = False

    for process in Path("/proc").iterdir():
        if not process.name.isdecimal():
            continue
        try:
            name = (process / "comm").read_text().strip()
        except OSError:
            continue
        if name != "dockerd":
            continue
        try:
            if not os.path.samestat((process / "exe").stat(), executable_stat):
                continue
            if uses_activation(process):
                continue
            for descriptor in (process / "fd").iterdir():
                try:
                    if os.readlink(descriptor) == target:
                        return verify_direct_listener(int(process.name), int(descriptor.name), inode, socket_stat)
                except FileNotFoundError:
                    continue
        except PermissionError:
            denied = True
        except OSError as error:
            if error.errno in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EPROTONOSUPPORT, errno.EAFNOSUPPORT):
                return INSPECTION_UNSUPPORTED
    return INSPECTION_DENIED if denied else UNVERIFIED


def identify_listener(socket_stat):
    if os.readlink("/proc/self") != str(os.getpid()):
        return UNVERIFIED
    managed = systemd_listener(socket_stat)
    return managed if managed is not None else direct_listener(socket_stat)


class ListenerChanged(Exception):
    def __init__(self, listener):
        super().__init__(listener.status)
        self.listener = listener


def rejected(listener):
    response = {"Status": listener.status}
    if listener.reason:
        response["Reason"] = listener.reason
    return response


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
        return rejected(listener)

    # The first Engine connection is made by Docker only after the proof.
    # Rebinding the original path cannot redirect these CLI requests.
    host = f"unix:///proc/self/fd/{socket_fd}"

    def require_same_listener():
        observed = identify_listener(socket_stat)
        if observed != listener:
            raise ListenerChanged(UNVERIFIED if observed.status == "running" else observed)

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
        return rejected(error.listener)
    except (ConnectionRefusedError, TimeoutError):
        return {"Status": "unavailable"}
    except FileNotFoundError as error:
        return {"Status": "unavailable" if error.filename == socket_path else "unverified"}
    except OSError:
        return {"Status": "unverified"}


if __name__ == "__main__":
    request = json.loads(base64.b64decode(sys.argv[1]))
    print(json.dumps(probe(request["SocketPath"], request["DetailFormat"])))
