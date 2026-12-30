import importlib.util
from pathlib import Path
import socket
import stat
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, call, patch


script = Path(__file__).resolve().parents[2] / "src/WslDock.Infrastructure/Docker/DiskUsageProbe.py"
spec = importlib.util.spec_from_file_location("disk_usage_probe", script)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class DiskUsageProbeTests(unittest.TestCase):
    def setUp(self):
        self.open = self.enterContext(patch.object(probe.os, "open", return_value=31))
        self.close = self.enterContext(patch.object(probe.os, "close"))
        self.enterContext(patch.object(probe.os, "O_PATH", 0x200000, create=True))
        self.enterContext(patch.object(probe.os, "fstat", return_value=MagicMock(st_mode=stat.S_IFSOCK)))
        self.enterContext(patch.object(probe.socket, "AF_UNIX", 1, create=True))
        self.enterContext(patch.object(probe.socket, "SO_PEERCRED", 17, create=True))
        make_peer = self.enterContext(patch.object(probe.socket, "socket"))
        self.peer = make_peer.return_value.__enter__.return_value
        self.run_docker = self.enterContext(patch.object(probe.subprocess, "run"))
        self.proc_link = self.enterContext(patch.object(probe.os, "readlink", side_effect=self.readlink))
        self.executable = "/usr/bin/dockerd"
        self.socket_path = "/run/user/1000/synthetic.sock"

    def readlink(self, path):
        if path == "/proc/self":
            return str(probe.os.getpid())
        return self.executable

    def credentials(self, pid, uid=1000):
        self.peer.getsockopt.return_value = struct.pack("iII", pid, uid, uid)

    def test_peer_outside_pid_namespace_is_not_queried(self):
        self.credentials(0)
        self.assertEqual(probe.probe(self.socket_path, "template"), {"Status": "unverified"})
        self.proc_link.assert_not_called()
        self.run_docker.assert_not_called()
        self.close.assert_called_once_with(31)

    def test_local_unix_proxy_and_socket_activator_are_not_queried(self):
        self.credentials(1234)
        for executable in ("/usr/bin/socat", "/lib/systemd/systemd"):
            with self.subTest(executable=executable):
                self.executable = executable
                self.assertEqual(probe.probe(self.socket_path, "template"), {"Status": "unverified"})
        self.run_docker.assert_not_called()

    def test_unreadable_local_process_is_not_queried(self):
        self.credentials(1234)
        self.proc_link.side_effect = [str(probe.os.getpid()), PermissionError()]
        self.assertEqual(probe.probe(self.socket_path, "template"), {"Status": "unverified"})
        self.run_docker.assert_not_called()

    def test_stopped_or_inaccessible_socket_does_not_run_docker(self):
        for error, status in ((ConnectionRefusedError(), "unavailable"), (PermissionError(), "permission_denied")):
            with self.subTest(status=status):
                self.peer.connect.side_effect = error
                self.assertEqual(probe.probe(self.socket_path, "template"), {"Status": status})
        self.run_docker.assert_not_called()

    def test_success_pins_the_verified_inode_for_all_read_only_commands(self):
        self.credentials(1234)
        self.run_docker.side_effect = [
            subprocess.CompletedProcess([], 0, '"Synthetic Linux"', ""),
            subprocess.CompletedProcess([], 0, "summary", ""),
            subprocess.CompletedProcess([], 0, "details", ""),
        ]
        result = probe.probe(self.socket_path, "template")
        self.assertEqual(result["Status"], "verified")
        self.assertEqual(result["Summary"]["StandardOutput"], "summary")
        self.assertEqual(result["Details"]["StandardOutput"], "details")
        self.open.assert_called_once_with(self.socket_path, probe.os.O_PATH)
        self.peer.connect.assert_called_once_with("/proc/self/fd/31")
        self.peer.getsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
        prefix = ["docker", "--host", "unix:///proc/self/fd/31"]
        options = dict(pass_fds=(31,), capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(self.run_docker.call_args_list, [
            call(prefix + ["info", "--format", "{{json .OperatingSystem}}"], **options),
            call(prefix + ["system", "df", "--format", "json"], **options),
            call(prefix + ["system", "df", "--verbose", "--format", "template"], **options),
        ])
        self.close.assert_called_once_with(31)

    def test_docker_desktop_does_not_run_measurements(self):
        self.credentials(1234)
        self.run_docker.return_value = subprocess.CompletedProcess([], 0, '"Docker Desktop"', "")
        result = probe.probe(self.socket_path, "template")
        self.assertNotIn("Summary", result)
        self.assertNotIn("Details", result)
        self.assertEqual(self.run_docker.call_count, 1)

    def test_rootful_direct_listener_can_be_verified_without_reading_its_exe_link(self):
        self.credentials(1234, uid=0)
        self.proc_link.side_effect = [str(probe.os.getpid()), PermissionError()]
        with patch.object(Path, "read_text", side_effect=["Uid:\t0\t0\t0\t0\n", "dockerd\n"]), \
             patch.object(Path, "read_bytes", return_value=b"/usr/bin/dockerd\0-H\0"):
            self.run_docker.return_value = subprocess.CompletedProcess([], 0, '"Synthetic Linux"', "")
            self.assertEqual(probe.probe(self.socket_path, "template")["Status"], "verified")
        self.assertEqual(self.run_docker.call_count, 3)


@unittest.skipUnless(hasattr(probe.os, "O_PATH"), "requires Linux Unix socket and procfs support")
class UnixSocketInodeTests(unittest.TestCase):
    def test_pinned_descriptor_still_connects_to_the_original_listener(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "a.sock"
            with socket.socket(socket.AF_UNIX) as original, socket.socket(socket.AF_UNIX) as replacement:
                original.bind(str(path))
                original.listen()
                fd = probe.os.open(path, probe.os.O_PATH)
                try:
                    path.rename(Path(directory) / "old.sock")
                    replacement.bind(str(path))
                    replacement.listen()
                    original.settimeout(1)
                    with socket.socket(socket.AF_UNIX) as client:
                        client.connect(f"/proc/self/fd/{fd}")
                        accepted, _ = original.accept()
                        accepted.close()
                finally:
                    probe.os.close(fd)


if __name__ == "__main__":
    unittest.main()
