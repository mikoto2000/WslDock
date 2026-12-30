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


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(probe.os, "O_PATH", 0x200000, create=True))
        self.open = self.enterContext(patch.object(probe.os, "open", return_value=31))
        self.close = self.enterContext(patch.object(probe.os, "close"))
        self.socket_stat = MagicMock(st_mode=stat.S_IFSOCK, st_ino=47, st_dev=2049)
        self.enterContext(patch.object(probe.os, "fstat", return_value=self.socket_stat))
        self.socket = self.enterContext(patch.object(probe.socket, "socket"))
        self.run = self.enterContext(patch.object(probe.subprocess, "run"))
        self.enterContext(patch.object(probe.os, "readlink", return_value=str(probe.os.getpid())))
        self.path = "/run/docker.sock"

    def use_systemd(self, state, triggers="docker.service", socket_state="active"):
        self.enterContext(patch.object(Path, "read_text", return_value="systemd\n"))
        self.enterContext(patch.object(probe, "same_socket", return_value=True))
        self.direct = self.enterContext(patch.object(probe, "direct_listener", return_value=probe.UNVERIFIED))
        self.run.return_value = subprocess.CompletedProcess([], 0, f"""Id=docker.socket
LoadState=loaded
ActiveState={socket_state}
Listen=/run/docker.sock (Stream)
Triggers={triggers}

Id=docker.service
LoadState=loaded
ActiveState={state}
TriggeredBy=docker.socket
""", "")

    def assert_unit_query_only(self):
        self.socket.assert_not_called()
        self.direct.assert_not_called()
        self.assertEqual(self.run.call_count, 1)
        arguments = self.run.call_args.args[0]
        self.assertEqual(arguments[:5], ["systemctl", "--system", "--no-pager", "--all", "show"])
        self.assertEqual(arguments[-2:], ["docker.socket", "docker.service"])

    def test_running_standard_socket_activation_is_skipped_before_any_engine_connection(self):
        self.use_systemd("active")
        result = probe.probe(self.path, "template")
        self.assertEqual(result, {"Status": "unverified", "Reason": "socket_activation"})
        self.assert_unit_query_only()

    def test_stopped_systemd_service_is_reported_without_claiming_endpoint_is_stopped(self):
        for state in ("inactive", "failed", "deactivating"):
            with self.subTest(state=state):
                self.use_systemd(state)
                self.assertEqual(probe.probe(self.path, "template"),
                                 {"Status": "unverified", "Reason": "systemd_service_stopped"})
                self.assert_unit_query_only()
                self.run.reset_mock()

    def test_inactive_socket_unit_does_not_hide_a_verified_running_direct_listener(self):
        self.use_systemd("inactive", socket_state="inactive")
        self.direct.return_value = probe.Listener("running", instance=(1234, 1000, 991))
        with patch.object(probe, "run_docker", side_effect=[
            {"ExitCode": 0, "StandardOutput": '"Synthetic Linux"', "StandardError": ""},
            {"ExitCode": 0, "StandardOutput": "summary", "StandardError": ""},
            {"ExitCode": 0, "StandardOutput": "details", "StandardError": ""},
        ]) as docker:
            result = probe.probe(self.path, "template")
        self.assertEqual(result["Status"], "verified")
        self.assertEqual(result["Summary"]["StandardOutput"], "summary")
        self.assertEqual(docker.call_count, 3)
        for query in docker.call_args_list:
            self.assertEqual(query.args[:2], (31, "unix:///proc/self/fd/31"))
        self.socket.assert_not_called()

    def test_inactive_or_unknown_socket_unit_and_unverified_direct_listener_remain_unverified(self):
        for state in ("inactive", "failed", ""):
            with self.subTest(state=state):
                self.use_systemd("inactive", socket_state=state)
                self.assertEqual(probe.probe(self.path, "template"), {"Status": "unverified"})
                self.direct.assert_called_once_with(self.socket_stat)
                self.socket.assert_not_called()
                self.assertEqual(self.run.call_count, 1)
                self.assertEqual(self.run.call_args.args[0][0], "systemctl")
                self.run.reset_mock()

    def test_systemd_trigger_for_an_unrelated_service_is_unverified(self):
        self.use_systemd("active", triggers="forwarder.service")
        self.assertEqual(probe.probe(self.path, "template"), {"Status": "unverified", "Reason": "socket_activation"})
        self.assert_unit_query_only()

    def test_unverified_direct_listener_does_not_connect_or_run_docker(self):
        with patch.object(probe, "identify_listener", return_value=probe.INSPECTION_DENIED):
            self.assertEqual(probe.probe(self.path, "template"),
                             {"Status": "unverified", "Reason": "inspection_denied"})
        self.socket.assert_not_called()
        self.run.assert_not_called()

    def test_absent_socket_does_not_run_a_query(self):
        self.open.side_effect = FileNotFoundError(2, "missing", self.path)
        self.assertEqual(probe.probe(self.path, "template"), {"Status": "unavailable"})
        self.socket.assert_not_called()
        self.run.assert_not_called()

    def test_verified_direct_listener_remains_pinned_for_each_docker_query(self):
        proven = probe.Listener("running", instance=(1234, 1000, 991))
        self.run.side_effect = [
            subprocess.CompletedProcess([], 0, '"Synthetic Linux"', ""),
            subprocess.CompletedProcess([], 0, "summary", ""),
            subprocess.CompletedProcess([], 0, "details", ""),
        ]
        with patch.object(probe, "identify_listener", return_value=proven) as identify:
            result = probe.probe(self.path, "template")
        self.assertEqual(result["Status"], "verified")
        self.assertEqual(result["Summary"]["StandardOutput"], "summary")
        self.assertEqual(result["Details"]["StandardOutput"], "details")
        self.open.assert_called_once_with(self.path, probe.os.O_PATH)
        self.socket.assert_not_called()
        self.close.assert_called_once_with(31)
        self.assertGreater(identify.call_count, 3)
        prefix = ["docker", "--host", "unix:///proc/self/fd/31"]
        options = dict(pass_fds=(31,), capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(self.run.call_args_list, [
            call(prefix + ["info", "--format", "{{json .OperatingSystem}}"], **options),
            call(prefix + ["system", "df", "--format", "json"], **options),
            call(prefix + ["system", "df", "--verbose", "--format", "template"], **options),
        ])

    def test_stop_or_listener_change_before_info_gates_first_cli_connection(self):
        proven = probe.Listener("running", instance=(1234, 1000, 991))
        for replacement in (probe.SYSTEMD_SERVICE_STOPPED, probe.ACTIVATION, probe.UNVERIFIED):
            with self.subTest(replacement=replacement):
                with patch.object(probe, "identify_listener", side_effect=[proven, replacement]):
                    self.assertEqual(probe.probe(self.path, "template"), probe.rejected(replacement))
                self.socket.assert_not_called()
                self.run.assert_not_called()

    def test_listener_loss_during_measurement_discards_results(self):
        proven = probe.Listener("running", instance=(1234, 1000, 991))
        self.run.return_value = subprocess.CompletedProcess([], 0, '"Synthetic Linux"', "")
        with patch.object(probe, "identify_listener", side_effect=[proven, proven, probe.UNVERIFIED]):
            self.assertEqual(probe.probe(self.path, "template"), {"Status": "unverified"})
        self.assertEqual(self.run.call_count, 1)
        self.socket.assert_not_called()

    def test_docker_desktop_does_not_get_disk_queries(self):
        proven = probe.Listener("running", instance=(1234, 1000, 991))
        self.run.return_value = subprocess.CompletedProcess([], 0, '"Docker Desktop"', "")
        with patch.object(probe, "identify_listener", return_value=proven):
            result = probe.probe(self.path, "template")
        self.assertNotIn("Summary", result)
        self.assertNotIn("Details", result)
        self.assertEqual(self.run.call_count, 1)


class DirectListenerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(probe.socket, "AF_UNIX", 1, create=True))
        self.enterContext(patch.object(probe.socket, "SO_PEERCRED", 17, create=True))
        self.enterContext(patch.object(probe.socket, "SO_ACCEPTCONN", 30, create=True))
        self.close = self.enterContext(patch.object(probe.os, "close"))
        self.enterContext(patch.object(probe.os, "fstat", return_value=MagicMock(st_ino=991)))
        self.socket = self.enterContext(patch.object(probe.socket, "socket"))
        self.libc = self.enterContext(patch.object(probe.ctypes, "CDLL")).return_value
        self.libc.pidfd_open.return_value = 50
        self.libc.pidfd_getfd.return_value = 51
        self.listener = self.socket.return_value
        self.listener.family = socket.AF_UNIX
        self.listener.type = socket.SOCK_STREAM
        self.matches = self.enterContext(patch.object(probe, "listener_matches_path", return_value=True))
        self.credentials(1234)

    def credentials(self, pid):
        self.listener.getsockopt.side_effect = [1, struct.pack("iII", pid, 1000, 1000)]

    def test_socket_identity_is_verified_without_connecting_to_it(self):
        self.assertEqual(probe.verify_direct_listener(1234, 6, 991, None),
                         probe.Listener("running", instance=(1234, 1000, 991)))
        self.libc.pidfd_open.assert_called_once_with(1234, 0)
        self.libc.pidfd_getfd.assert_called_once_with(50, 6, 0)
        self.listener.connect.assert_not_called()
        self.socket.return_value.__exit__.assert_called_once()
        self.close.assert_called_once_with(50)

    def test_dockerd_holding_an_inherited_or_out_of_namespace_socket_is_not_proof(self):
        for pid in (0, 1, 4321):
            with self.subTest(pid=pid):
                self.credentials(pid)
                self.assertEqual(probe.verify_direct_listener(1234, 6, 991, None), probe.UNVERIFIED)
        self.matches.assert_not_called()
        self.listener.connect.assert_not_called()

    def test_held_listener_with_wrong_bound_inode_is_unverified(self):
        self.matches.return_value = False
        self.assertEqual(probe.verify_direct_listener(1234, 6, 991, None), probe.UNVERIFIED)
        self.listener.connect.assert_not_called()

    def test_missing_libc_pidfd_support_is_unverified(self):
        del self.libc.pidfd_getfd
        self.assertEqual(probe.verify_direct_listener(1234, 6, 991, None), probe.INSPECTION_UNSUPPORTED)
        self.socket.assert_not_called()

    def test_direct_discovery_requires_existing_access_to_the_matching_descriptor(self):
        process = Path("/proc/1234")
        proc_sockets = Path("/proc/net/unix")
        socket_stat = object()

        def read_text(path):
            if path == proc_sockets:
                return "header\n0000: 00000002 00000000 00010000 0001 01 991 /run/direct.sock\n"
            return "dockerd\n"

        def iterdir(path):
            return iter([process] if path == Path("/proc") else [process / "fd" / "6"])

        with patch.object(probe, "same_socket", return_value=True), \
             patch.object(probe, "uses_activation", return_value=False), \
             patch.object(probe.shutil, "which", return_value="/usr/bin/dockerd"), \
             patch.object(probe.os, "stat", return_value=MagicMock(st_dev=1, st_ino=2)), \
             patch.object(Path, "read_text", read_text), \
             patch.object(Path, "iterdir", iterdir), \
             patch.object(probe.os, "readlink", return_value="socket:[991]"), \
             patch.object(probe, "verify_direct_listener", side_effect=PermissionError) as verify:
            self.assertEqual(probe.direct_listener(socket_stat), probe.INSPECTION_DENIED)
            verify.assert_called_once_with(1234, 6, 991, socket_stat)


class SocketDiagnosticsTests(unittest.TestCase):
    def test_reply_reports_vfs_device_and_inode_for_the_expected_listening_socket(self):
        with patch.object(probe.socket, "AF_UNIX", 1, create=True):
            body = probe.DIAG_MESSAGE.pack(socket.AF_UNIX, socket.SOCK_STREAM, probe.TCP_LISTEN, 0, 991, 0, 0)
            body += probe.NETLINK_ATTRIBUTE.pack(12, probe.UNIX_DIAG_VFS) + struct.pack("=II", 47, 0x800001)
            reply = probe.NETLINK_HEADER.pack(
                probe.NETLINK_HEADER.size + len(body), probe.SOCK_DIAG_BY_FAMILY, 0, 1, 0
            ) + body
            self.assertEqual(probe.socket_vfs_identity(reply, 991), (47, 0x800001))
            self.assertIsNone(probe.socket_vfs_identity(reply, 992))
            self.assertIsNone(probe.socket_vfs_identity(reply[:-1], 991))


@unittest.skipUnless(hasattr(probe.os, "O_PATH"), "requires Linux Unix socket and procfs support")
class UnixSocketInodeTests(unittest.TestCase):
    def test_listener_credentials_are_available_before_any_client_connection(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as listener:
            path = Path(directory) / "test.sock"
            listener.bind(str(path))
            listener.listen()
            credentials = listener.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, probe.CREDENTIALS.size)
            self.assertEqual(probe.CREDENTIALS.unpack(credentials)[0], probe.os.getpid())
            self.assertTrue(probe.listener_matches_path(probe.os.fstat(listener.fileno()).st_ino, path.stat()))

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
