"""Verify a WSL Unix listener before running the read-only Docker measurements."""

import base64
import json
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import sys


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
    if not stat.S_ISSOCK(os.fstat(socket_fd).st_mode):
        return {"Status": "unverified"}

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
        if not is_dockerd(pid, uid):
            return {"Status": "unverified"}

    host = f"unix://{socket_path}"
    info = run_docker(socket_fd, host, "info", "--format", "{{json .OperatingSystem}}")
    response = {"Status": "verified", "Info": info}
    try:
        operating_system = json.loads(info["StandardOutput"]) if info["ExitCode"] == 0 else None
    except ValueError:
        operating_system = None
    if not isinstance(operating_system, str) or not operating_system.strip():
        return response
    if "docker desktop" in operating_system.lower():
        return response

    response["Summary"] = run_docker(socket_fd, host, "system", "df", "--format", "json")
    response["Details"] = run_docker(socket_fd, host, "system", "df", "--verbose", "--format", detail_format)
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
    except (ConnectionRefusedError, TimeoutError):
        return {"Status": "unavailable"}
    except FileNotFoundError as error:
        return {"Status": "unavailable" if error.filename == socket_path else "unverified"}
    except OSError:
        return {"Status": "unverified"}


if __name__ == "__main__":
    request = json.loads(base64.b64decode(sys.argv[1]))
    print(json.dumps(probe(request["SocketPath"], request["DetailFormat"])))
