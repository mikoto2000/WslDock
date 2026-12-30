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
        self.listener_pid = 1234
        self.listener_uid = 1000
        self.identify = self.enterContext(
            patch.object(probe, "identify_listener", side_effect=self.identify_direct)
        )

    def identify_direct(self, _):
        if probe.is_dockerd(self.listener_pid, self.listener_uid):
            return probe.Listener("running", self.listener_pid, self.listener_uid, ("inode",))
        return probe.UNVERIFIED

    def readlink(self, path):
        if path == "/proc/self":
            return str(probe.os.getpid())
        return self.executable

    def credentials(self, pid, uid=1000):
        self.peer.getsockopt.return_value = struct.pack("iII", pid, uid, uid)

    def test_peer_outside_pid_namespace_is_not_queried(self):
        self.credentials(0)
        self.assertEqual(probe.probe(self.socket_path, "template"), {"Status": "unverified"})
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
        self.listener_uid = 0
        self.proc_link.side_effect = lambda path: (
            str(probe.os.getpid()) if path == "/proc/self" else self.deny_proc_exe()
        )
        with patch.object(Path, "read_text", lambda path: "Uid:\t0\t0\t0\t0\n" if path.name == "status" else "dockerd\n"), \
             patch.object(Path, "read_bytes", return_value=b"/usr/bin/dockerd\0-H\0"):
            self.run_docker.return_value = subprocess.CompletedProcess([], 0, '"Synthetic Linux"', "")
            self.assertEqual(probe.probe(self.socket_path, "template")["Status"], "verified")
        self.assertEqual(self.run_docker.call_count, 3)

    @staticmethod
    def deny_proc_exe():
        raise PermissionError()

    def use_systemd(self, service_state="active", triggers="docker.service", socket_job=""):
        self.socket_path = "/run/docker.sock"
        self.service_state = service_state
        self.socket_job = socket_job
        self.triggers = triggers
        self.invocation = "b" * 32
        self.credentials(1, uid=0)
        self.identify.side_effect = probe.systemd_listener
        self.enterContext(patch.object(Path, "read_text", return_value="systemd\n"))
        self.enterContext(patch.object(Path, "read_bytes", return_value=b"/usr/bin/dockerd\0-H\0fd://\0"))
        self.enterContext(patch.object(probe, "same_socket", return_value=True))
        self.enterContext(patch.object(probe.os.path, "realpath", return_value="/run/docker.sock"))
        self.run_docker.side_effect = self.systemd_and_docker

    def systemd_and_docker(self, arguments, **options):
        if arguments[0] == "systemctl":
            socket_state = "running" if self.service_state == "active" else "listening"
            output = f"""Id=docker.socket
LoadState=loaded
ActiveState=active
SubState={socket_state}
Job={self.socket_job}
Listen=/run/docker.sock (Stream)
Accept=no
Triggers={self.triggers}
InvocationID={'a' * 32}

Id=docker.service
LoadState=loaded
ActiveState={self.service_state}
SubState={'running' if self.service_state == 'active' else 'dead'}
Job=
TriggeredBy=docker.socket
MainPID={1234 if self.service_state == 'active' else 0}
ControlPID=0
InvocationID={self.invocation}
"""
            return subprocess.CompletedProcess(arguments, 0, output, "")
        return subprocess.CompletedProcess(arguments, 0, '"Synthetic Linux"', "")

    def docker_calls(self):
        return [entry.args[0][3:] for entry in self.run_docker.call_args_list if entry.args[0][0] == "docker"]

    def test_standard_systemd_running_service_is_measured(self):
        self.use_systemd()
        self.assertEqual(probe.probe(self.socket_path, "template")["Status"], "verified")
        self.peer.connect.assert_called_once_with("/proc/self/fd/31")
        self.assertEqual(self.docker_calls(), [
            ["info", "--format", "{{json .OperatingSystem}}"],
            ["system", "df", "--format", "json"],
            ["system", "df", "--verbose", "--format", "template"],
        ])
        for entry in self.run_docker.call_args_list:
            if entry.args[0][0] == "systemctl":
                self.assertEqual(entry.args[0][1:5], ["--system", "--no-pager", "--all", "show"])
                self.assertEqual(entry.args[0][-2:], ["docker.socket", "docker.service"])

    def test_listening_systemd_socket_does_not_wake_stopped_engine(self):
        self.use_systemd(service_state="inactive")
        self.assertEqual(probe.probe(self.socket_path, "template"), {"Status": "stopped"})
        self.peer.connect.assert_not_called()
        self.assertEqual(self.docker_calls(), [])

    def test_systemd_stop_in_progress_does_not_connect(self):
        self.use_systemd(service_state="deactivating")
        self.assertEqual(probe.probe(self.socket_path, "template"), {"Status": "stopped"})
        self.peer.connect.assert_not_called()
        self.assertEqual(self.docker_calls(), [])

    def test_pending_systemd_job_blocks_measurement(self):
        self.use_systemd(socket_job="317")
        self.assertEqual(probe.probe(self.socket_path, "template"), {"Status": "unavailable"})
        self.peer.connect.assert_not_called()
        self.assertEqual(self.docker_calls(), [])

    def test_systemd_socket_with_unrelated_trigger_is_unverified(self):
        self.use_systemd(triggers="forwarder.service")
        self.assertEqual(probe.probe(self.socket_path, "template"), {"Status": "unverified"})
        self.peer.connect.assert_not_called()
        self.assertEqual(self.docker_calls(), [])

    def test_systemd_service_stopping_during_measurement_discards_result(self):
        self.use_systemd()
        def stop_after_info(arguments, **options):
            result = self.systemd_and_docker(arguments, **options)
            if arguments[0] == "docker":
                self.service_state = "inactive"
            return result
        self.run_docker.side_effect = stop_after_info
        self.assertEqual(probe.probe(self.socket_path, "template"), {"Status": "stopped"})
        self.assertEqual(self.docker_calls(), [["info", "--format", "{{json .OperatingSystem}}"]])

    def test_systemd_socket_peer_different_from_local_pid_one_is_unverified(self):
        self.use_systemd()
        self.credentials(2222, uid=0)
        self.assertEqual(probe.probe(self.socket_path, "template"), {"Status": "unverified"})
        self.assertEqual(self.docker_calls(), [])

    def test_direct_listener_needs_a_local_dockerd_descriptor_for_the_listening_inode(self):
        process = Path("/proc/1234")
        listener_path = Path("/proc/net/unix")

        def read_text(path):
            if path == listener_path:
                return "header\n0000: 00000002 00000000 00010000 0001 01 991 /run/direct.sock\n"
            return "dockerd\n"

        def iterdir(path):
            return iter([process] if path == Path("/proc") else [process / "fd" / "6"])

        with patch.object(probe, "same_socket", return_value=True), \
             patch.object(probe, "uses_activation", return_value=False), \
             patch.object(probe, "is_dockerd", return_value=True), \
             patch.object(Path, "read_text", read_text), \
             patch.object(Path, "iterdir", iterdir), \
             patch.object(Path, "stat", return_value=MagicMock(st_uid=1000)):
            self.proc_link.return_value = "socket:[991]"
            self.proc_link.side_effect = None
            self.assertEqual(probe.direct_listener(object()), probe.Listener("running", 1234, 1000, ("socket:[991]",)))
            self.proc_link.return_value = "socket:[992]"
            self.assertEqual(probe.direct_listener(object()), probe.UNVERIFIED)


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
