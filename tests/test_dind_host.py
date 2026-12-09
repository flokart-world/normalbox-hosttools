"""Tests the egress limits of dockerbot in a container that runs systemd."""

import os
import time
import unittest
from pathlib import Path

from normalbox import HOSTTOOLS_ROOT
from tests.docker_fixtures import inspect_network_field, run_docker, start_container

_IMAGE = "normalbox-dind-host-test"
_TEST_DIR = Path(__file__).parent / "dind_host"
_DIND_HOST_DIR = HOSTTOOLS_ROOT / "dind_host"
_UNIT = "dockerbot-egress.service"
_UNIT_DIR = "/etc/systemd/system"
_CONNECT_SCRIPT = "/usr/local/libexec/connect.py"
_SLIRP4NETNS_READY_FILE = "/tmp/slirp4netns-ready"
_NAME_SERVER_PORT = 53
_OTHER_PORT = 80
# An address of TEST-NET-1, where no name server listens.
_UNUSED_NAME_SERVER = "192.0.2.53"
_TIMEOUT_IN_SECONDS = 60
_POLL_INTERVAL_IN_SECONDS = 0.5
# The outcomes that tests/dind_host/connect.py prints.
_CONNECTED = "connected\n"
_REJECTED = "EHOSTUNREACH\n"
_TIMED_OUT = "timeout\n"

needs_docker = unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to run a privileged container with systemd",
)


@needs_docker
class DockerbotEgressTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        run_docker("build", "-q", "-t", _IMAGE, str(_TEST_DIR))

    def _run(self, *command, user="root", check=True, input_text=None):
        return run_docker(
            "exec", "-i", "-u", user, self.host, *command, check=check, input_text=input_text
        )

    def _write(self, path, text):
        # Docker mounts /etc/resolv.conf of a container, so the file is
        # written in place and not replaced.
        script = 'mkdir -p "$(dirname "$1")" && cat > "$1"'
        self._run("sh", "-c", script, "sh", path, input_text=text)

    def _install(self, source, path):
        self._write(path, source.read_text())
        mode = source.stat().st_mode & 0o777
        self._run("chmod", f"{mode:o}", path)

    def _wait_until(self, condition):
        deadline = time.monotonic() + _TIMEOUT_IN_SECONDS
        while not condition():
            if time.monotonic() > deadline:
                self.fail(f"{condition.__name__} stayed false for {_TIMEOUT_IN_SECONDS} seconds")
            time.sleep(_POLL_INTERVAL_IN_SECONDS)

    def _has_booted(self):
        # The units for the hardware of a host fail in a container, so
        # systemd reports degraded when the boot ends.
        state = self._run("systemctl", "is-system-running", check=False).stdout.strip()
        return state in ("running", "degraded")

    def _set_name_server(self, name_server):
        self._write("/etc/resolv.conf", f"nameserver {name_server}\n")

    def _state(self, unit):
        return self._run("systemctl", "is-active", unit, check=False).stdout.strip()

    def _start_user_manager(self, *, name_server):
        """Starts the user manager of dockerbot, which starts the program first."""
        self._set_name_server(name_server)
        self._run("systemctl", "start", self.user_manager)
        self.assertEqual(self._state(_UNIT), "active")

    def _tables(self):
        return self._run("nft", "list", "tables").stdout

    def _report_count(self):
        journal = self._run("journalctl", f"--unit={_UNIT}", "--no-pager").stdout
        return journal.count("The rules keep their last state")

    def _connect(self, port, *, user, prefix=()):
        """Returns the outcome of a connection of `user` to `port` of the peer."""
        command = ("python3", "-I", _CONNECT_SCRIPT, self.peer_address, str(port))
        return self._run(*prefix, *command, user=user).stdout

    def _connect_behind_slirp4netns(self, *, user):
        """Returns the outcome of a connection from a network namespace behind slirp4netns.

        slirp4netns runs as `user`.
        """
        namespace_pid = self._run(
            "sh",
            "-c",
            "unshare --user --map-root-user --net sleep infinity > /dev/null 2>&1 & echo $!",
            user=user,
        ).stdout.strip()
        enter = ("nsenter", "--user", "--net", "--preserve-credentials", "-t", namespace_pid)

        def the_namespace_exists():
            return self._run(*enter, "true", user=user, check=False).returncode == 0

        self._wait_until(the_namespace_exists)
        # slirp4netns writes to the descriptor of --ready-fd when the
        # network of the namespace works.
        self._run(
            "sh",
            "-c",
            f"slirp4netns --configure --ready-fd=3 {namespace_pid} tap0"
            f" 3> {_SLIRP4NETNS_READY_FILE} > /tmp/slirp4netns.log 2>&1 &",
            user=user,
        )

        def slirp4netns_is_ready():
            return self._run("test", "-s", _SLIRP4NETNS_READY_FILE, check=False).returncode == 0

        self._wait_until(slirp4netns_is_ready)
        return self._connect(_OTHER_PORT, user=user, prefix=enter)

    def setUp(self):
        # The peer has a private address.
        peer = start_container(
            self,
            "sh",
            "-c",
            f"httpd -p {_NAME_SERVER_PORT} && httpd -f -p {_OTHER_PORT}",
            image="busybox",
        )
        self.peer_address = inspect_network_field(peer, field="IPAddress")
        # systemd must be the process 1 of the container, so the container
        # runs without the init of Docker.
        self.host = run_docker(
            "run",
            "-d",
            "--privileged",
            "--cgroupns=private",
            "--tmpfs=/run",
            "--tmpfs=/run/lock",
            _IMAGE,
        ).stdout.strip()
        self.addCleanup(run_docker, "rm", "-f", self.host, check=False)
        self._wait_until(self._has_booted)
        uid = self._run("id", "-u", "dockerbot").stdout.strip()
        self.user_manager = f"user@{uid}.service"
        self._install(_DIND_HOST_DIR / "dockerbot_egress.py", "/usr/local/libexec/dockerbot-egress")
        self._install(_DIND_HOST_DIR / _UNIT, f"{_UNIT_DIR}/{_UNIT}")
        self._install(
            _DIND_HOST_DIR / "user-manager-egress.conf",
            f"{_UNIT_DIR}/{self.user_manager}.d/egress.conf",
        )
        self._install(_TEST_DIR / "connect.py", _CONNECT_SCRIPT)
        self._run("systemctl", "daemon-reload")

    def test_rejects_a_packet_of_dockerbot_to_a_private_address(self):
        self._start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.assertEqual(self._connect(_OTHER_PORT, user="dockerbot"), _REJECTED)

    def test_accepts_a_packet_of_dockerbot_to_port_53_of_a_name_server(self):
        self._start_user_manager(name_server=self.peer_address)
        self.assertEqual(self._connect(_NAME_SERVER_PORT, user="dockerbot"), _CONNECTED)

    def test_rejects_a_packet_of_dockerbot_to_another_port_of_a_name_server(self):
        self._start_user_manager(name_server=self.peer_address)
        self.assertEqual(self._connect(_OTHER_PORT, user="dockerbot"), _REJECTED)

    def test_accepts_a_packet_of_another_user_to_a_private_address(self):
        self._start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.assertEqual(self._connect(_OTHER_PORT, user="bystander"), _CONNECTED)

    def test_rejects_a_packet_of_a_subordinate_uid_of_dockerbot(self):
        self._start_user_manager(name_server=_UNUSED_NAME_SERVER)
        # --map-auto maps the subordinate IDs of dockerbot to the IDs from 1
        # in the new user namespace. So the ID 1 there is the first
        # subordinate ID.
        as_subordinate_uid = (
            "unshare",
            "--user",
            "--map-auto",
            "--map-root-user",
            "setpriv",
            "--reuid=1",
            "--regid=1",
            "--clear-groups",
        )
        self.assertEqual(
            self._connect(_OTHER_PORT, user="dockerbot", prefix=as_subordinate_uid), _REJECTED
        )

    def test_a_program_behind_slirp4netns_of_dockerbot_cannot_connect_to_a_private_address(self):
        self._start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.assertEqual(self._connect_behind_slirp4netns(user="dockerbot"), _TIMED_OUT)

    def test_a_program_behind_slirp4netns_of_another_user_connects_to_a_private_address(self):
        self._start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.assertEqual(self._connect_behind_slirp4netns(user="bystander"), _CONNECTED)

    def test_a_flush_of_the_ruleset_keeps_the_rules(self):
        self._start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self._run("nft", "flush", "ruleset")
        self.assertEqual(self._connect(_OTHER_PORT, user="dockerbot"), _REJECTED)

    def test_a_deletion_of_the_table_by_root_keeps_the_rules(self):
        self._start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self._run("nft", "delete", "table", "inet", "dockerbot-egress", check=False)
        self.assertEqual(self._connect(_OTHER_PORT, user="dockerbot"), _REJECTED)

    def test_the_end_of_the_program_removes_the_table_and_stops_the_user_manager(self):
        self._start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.assertEqual(self._state(self.user_manager), "active")
        self._run("systemctl", "kill", "--signal=KILL", _UNIT)

        def the_user_manager_has_stopped():
            return self._state(self.user_manager) == "inactive"

        self._wait_until(the_user_manager_has_stopped)
        self.assertNotIn("dockerbot-egress", self._tables())

    def test_the_user_manager_does_not_start_when_a_name_server_is_not_an_address(self):
        self._set_name_server("resolver.example")
        self._run("systemctl", "start", self.user_manager, check=False)
        self.assertEqual(self._state(self.user_manager), "inactive")
        self.assertNotIn("dockerbot-egress", self._tables())

    def test_the_rules_follow_a_change_of_the_name_servers(self):
        self._start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.assertEqual(self._connect(_NAME_SERVER_PORT, user="dockerbot"), _REJECTED)
        self._set_name_server(self.peer_address)

        def dockerbot_connects_to_the_name_server():
            return self._connect(_NAME_SERVER_PORT, user="dockerbot") == _CONNECTED

        self._wait_until(dockerbot_connects_to_the_name_server)

    def test_the_rules_stay_while_a_name_server_is_not_an_address(self):
        self._start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self._set_name_server("resolver.example")

        def the_program_has_reported_the_file():
            return self._report_count() == 1

        self._wait_until(the_program_has_reported_the_file)
        self.assertEqual(self._state(self.user_manager), "active")
        self.assertEqual(self._connect(_OTHER_PORT, user="dockerbot"), _REJECTED)

    def test_reports_each_time_a_name_server_stops_being_an_address(self):
        self._start_user_manager(name_server=_UNUSED_NAME_SERVER)

        def the_program_has_reported_1_time():
            return self._report_count() == 1

        def dockerbot_connects_to_the_name_server():
            return self._connect(_NAME_SERVER_PORT, user="dockerbot") == _CONNECTED

        def the_program_has_reported_2_times():
            return self._report_count() == 2

        self._set_name_server("resolver.example")
        self._wait_until(the_program_has_reported_1_time)
        self._set_name_server(self.peer_address)
        self._wait_until(dockerbot_connects_to_the_name_server)
        self._set_name_server("resolver.example")
        self._wait_until(the_program_has_reported_2_times)


if __name__ == "__main__":
    unittest.main()
