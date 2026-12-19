"""Tests the files of dind_host/ in a container that runs systemd."""

import os
import socket
import subprocess
import time
import unittest

from normalbox import HOSTTOOLS_ROOT
from tests import TESTS_ROOT
from tests.dind_host import fake_docker
from tests.docker_fixtures import inspect_network_field, run_docker, start_container

_IMAGE = "normalbox-dind-host-test"
_TEST_DIR = TESTS_ROOT / "dind_host"
_DIND_HOST_DIR = HOSTTOOLS_ROOT / "dind_host"
_UNIT = "dockerbot-egress.service"
_UNIT_DIR = "/etc/systemd/system"
_DIND_PROGRAM = "/usr/local/libexec/dockerbot-dind"
_EGRESS_PROGRAM = "/usr/local/libexec/dockerbot-egress"
_SECCOMP_PROGRAM = "/usr/local/libexec/dockerd-seccomp"
# dockerd-seccomp runs the program `dockerd` of the variable PATH.
_FAKE_DOCKERD = "/usr/local/bin/dockerd"
_FAKE_DOCKERD_ROOTLESS = "/usr/bin/dockerd-rootless.sh"
_DIND_DIR = "/run/dockerbot/ws"
_DIND_SOCKET = f"{_DIND_DIR}/docker.sock"
_DAEMON_UNIT = "dockerd-ws.service"
_SLICE = "dind_ws.slice"
_LONGER_NAME = "ws-b"
_TOOLS_USER = "bystander"
_CONNECT_SCRIPT = "/usr/local/libexec/connect.py"
_IPV6_LOOPBACK = "::1"
_SLIRP4NETNS_READY_FILE = "/tmp/slirp4netns-ready"
_NAME_SERVER_PORT = 53
_OTHER_PORT = 80
# An address of TEST-NET-1, where no name server listens.
_UNUSED_NAME_SERVER = "192.0.2.53"
_TIMEOUT_IN_SECONDS = 60
_POLL_INTERVAL_IN_SECONDS = 0.5
# The command line of dockerbot-dind without that of the sudo that runs it.
_RUN_PROGRAM_PATTERN = f"^/usr/bin/python3 -I {_DIND_PROGRAM} run "
# The programs between the process that holds the input and the unit.
_PROGRAM_PATTERNS = ("^sudo ", _RUN_PROGRAM_PATTERN, "^/usr/bin/systemd-run --user --pipe ")
_UNIT_PROCESS_PATTERN = f"^/usr/bin/python3 -I {_DIND_PROGRAM} run-in-unit "
_CONTAINER_CLIENT_PATTERN = f"^systemd-run .* --unit={fake_docker.build_container_unit_name('ws')} "
_INTERRUPTED_STATUS = 130
# The command of the setting `command` in trust.yaml.
_COMMAND = ("sudo", "-n", "-u", "dockerbot", _DIND_PROGRAM)
# The outcomes that tests/dind_host/connect.py prints.
_CONNECTED = "connected\n"
_REJECTED = "EHOSTUNREACH\n"
_TIMED_OUT = "timeout\n"
_REJECTED_OVER_IPV6 = "EACCES\n"
_REFUSED = "ECONNREFUSED\n"
# The outcomes that tests/dind_host/create_socket.py prints.
_CREATED = "created\n"
_UNSUPPORTED_FAMILY = "EAFNOSUPPORT\n"
# The outcome that tests/dind_host/call_keyring.py prints.
_NOT_IMPLEMENTED = "ENOSYS\n"

_KEYRING_SYSTEM_CALLS = ("add_key", "request_key", "keyctl")

_CONNECT_AND_CLOSE_SCRIPT = """
import socket
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
    connection.connect("/run/dockerbot-egress/reload.sock")
"""

_GETSUBIDS = "/usr/bin/getsubids"
_REAL_GETSUBIDS = "/usr/bin/getsubids.real"
_GETSUBIDS_CONTINUES_FILE = "/tmp/getsubids-continues"
_REQUEST_OUTPUT_FILE = "/tmp/request-output"
_WAITING_GETSUBIDS_SCRIPT = f"""#!/bin/sh
until [ -e {_GETSUBIDS_CONTINUES_FILE} ]; do sleep 0.1; done
exec {_REAL_GETSUBIDS} "$@"
"""

needs_docker = unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to run a privileged container with systemd",
)


class HostTestCase(unittest.TestCase):
    """A test with a container that runs systemd and has the user dockerbot."""

    @classmethod
    def setUpClass(cls):
        run_docker("build", "-q", "-t", _IMAGE, str(_TEST_DIR))

    def run_on_host(self, *command, user="root", check=True, input_text=None):
        return run_docker(
            "exec", "-i", "-u", user, self.host, *command, check=check, input_text=input_text
        )

    def write(self, path, *, text):
        # Docker mounts /etc/resolv.conf of a container, so the file is
        # written in place and not replaced.
        script = 'mkdir -p "$(dirname "$1")" && cat > "$1"'
        self.run_on_host("sh", "-c", script, "sh", path, input_text=text)

    def install(self, source, *, path):
        self.write(path, text=source.read_text())
        mode = source.stat().st_mode & 0o777
        self.run_on_host("chmod", f"{mode:o}", path)

    def wait_until(self, condition):
        deadline = time.monotonic() + _TIMEOUT_IN_SECONDS
        while not condition():
            if time.monotonic() > deadline:
                self.fail(f"{condition.__name__} stayed false for {_TIMEOUT_IN_SECONDS} seconds")
            time.sleep(_POLL_INTERVAL_IN_SECONDS)

    def has_booted(self):
        # The units for the hardware of a host fail in a container, so
        # systemd reports degraded when the boot ends.
        state = self.run_on_host("systemctl", "is-system-running", check=False).stdout.strip()
        return state in ("running", "degraded")

    def start_host(self):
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
        self.wait_until(self.has_booted)
        self.dockerbot_uid = self.run_on_host("id", "-u", "dockerbot").stdout.strip()
        self.user_manager = f"user@{self.dockerbot_uid}.service"

    def state(self, unit):
        return self.run_on_host("systemctl", "is-active", unit, check=False).stdout.strip()


@needs_docker
class DockerbotEgressTest(HostTestCase):
    def set_name_server(self, name_server):
        self.write("/etc/resolv.conf", text=f"nameserver {name_server}\n")

    def start_user_manager(self, *, name_server):
        """Starts the user manager of dockerbot, which starts the program first."""
        self.set_name_server(name_server)
        self.run_on_host("systemctl", "start", self.user_manager)
        self.assertEqual(self.state(_UNIT), "active")

    def reload(self, *, check=True):
        return self.run_on_host("systemctl", "reload", _UNIT, check=check)

    def make_getsubids_wait(self):
        """Makes getsubids wait until _GETSUBIDS_CONTINUES_FILE exists.

        The program runs getsubids before it answers a request, so the
        program then handles a request until the file exists.
        """
        self.run_on_host("mv", _GETSUBIDS, _REAL_GETSUBIDS)
        self.write(_GETSUBIDS, text=_WAITING_GETSUBIDS_SCRIPT)
        self.run_on_host("chmod", "755", _GETSUBIDS)

    def tables(self):
        return self.run_on_host("nft", "list", "tables").stdout

    def the_program_has_reported_kept_rules(self):
        journal = self.run_on_host("journalctl", f"--unit={_UNIT}", "--no-pager").stdout
        return "The rules keep their last state: " in journal

    def connect(self, port, *, user, prefix=(), address=None):
        """Returns the outcome of a connection of `user` to `port` of `address`.

        Without `address`, the connection goes to the peer.
        """
        command = ("python3", _CONNECT_SCRIPT, address or self.peer_address, str(port))
        return self.run_on_host(*prefix, *command, user=user).stdout

    def connect_behind_slirp4netns(self, *, user):
        """Returns the outcome of a connection from a network namespace behind slirp4netns.

        slirp4netns runs as `user`.
        """
        namespace_pid = self.run_on_host(
            "sh",
            "-c",
            "unshare --user --map-root-user --net sleep infinity > /dev/null 2>&1 & echo $!",
            user=user,
        ).stdout.strip()
        enter = ("nsenter", "--user", "--net", "--preserve-credentials", "-t", namespace_pid)

        def the_namespace_exists():
            return self.run_on_host(*enter, "true", user=user, check=False).returncode == 0

        self.wait_until(the_namespace_exists)
        # slirp4netns writes to the descriptor of --ready-fd when the
        # network of the namespace works.
        self.run_on_host(
            "sh",
            "-c",
            f"slirp4netns --configure --ready-fd=3 {namespace_pid} tap0"
            f" 3> {_SLIRP4NETNS_READY_FILE} > /tmp/slirp4netns.log 2>&1 &",
            user=user,
        )

        def slirp4netns_is_ready():
            return (
                self.run_on_host("test", "-s", _SLIRP4NETNS_READY_FILE, check=False).returncode == 0
            )

        self.wait_until(slirp4netns_is_ready)
        return self.connect(_OTHER_PORT, user=user, prefix=enter)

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
        self.start_host()
        self.install(_DIND_HOST_DIR / "dockerbot_egress.py", path=_EGRESS_PROGRAM)
        self.install(_DIND_HOST_DIR / _UNIT, path=f"{_UNIT_DIR}/{_UNIT}")
        self.install(
            _DIND_HOST_DIR / "user-manager-egress.conf",
            path=f"{_UNIT_DIR}/{self.user_manager}.d/egress.conf",
        )
        self.install(_TEST_DIR / "connect.py", path=_CONNECT_SCRIPT)
        self.run_on_host("systemctl", "daemon-reload")

    def test_rejects_a_packet_of_dockerbot_to_a_private_address(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.assertEqual(self.connect(_OTHER_PORT, user="dockerbot"), _REJECTED)

    def test_accepts_a_packet_of_dockerbot_to_port_53_of_a_name_server(self):
        self.start_user_manager(name_server=self.peer_address)
        self.assertEqual(self.connect(_NAME_SERVER_PORT, user="dockerbot"), _CONNECTED)

    def test_rejects_a_packet_of_dockerbot_to_another_port_of_a_name_server(self):
        self.start_user_manager(name_server=self.peer_address)
        self.assertEqual(self.connect(_OTHER_PORT, user="dockerbot"), _REJECTED)

    def test_accepts_a_packet_of_another_user_to_a_private_address(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.assertEqual(self.connect(_OTHER_PORT, user="bystander"), _CONNECTED)

    def test_rejects_a_packet_of_a_subordinate_uid_of_dockerbot(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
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
            self.connect(_OTHER_PORT, user="dockerbot", prefix=as_subordinate_uid), _REJECTED
        )

    def test_rejects_a_packet_of_dockerbot_over_ipv6(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        outcomes = {
            user: self.connect(_OTHER_PORT, user=user, address=_IPV6_LOOPBACK)
            for user in ("dockerbot", "bystander")
        }
        self.assertEqual(outcomes, {"dockerbot": _REJECTED_OVER_IPV6, "bystander": _REFUSED})

    def test_a_program_behind_slirp4netns_of_dockerbot_cannot_connect_to_a_private_address(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.assertEqual(self.connect_behind_slirp4netns(user="dockerbot"), _TIMED_OUT)

    def test_a_program_behind_slirp4netns_of_another_user_connects_to_a_private_address(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.assertEqual(self.connect_behind_slirp4netns(user="bystander"), _CONNECTED)

    def test_a_flush_of_the_ruleset_keeps_the_rules(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.run_on_host("nft", "flush", "ruleset")
        self.assertEqual(self.connect(_OTHER_PORT, user="dockerbot"), _REJECTED)

    def test_a_deletion_of_the_table_by_root_keeps_the_rules(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.run_on_host("nft", "delete", "table", "inet", "dockerbot-egress", check=False)
        self.assertEqual(self.connect(_OTHER_PORT, user="dockerbot"), _REJECTED)

    def test_the_end_of_the_program_removes_the_table_and_stops_the_user_manager(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.assertEqual(self.state(self.user_manager), "active")
        self.run_on_host("systemctl", "kill", "--signal=KILL", _UNIT)

        def the_user_manager_has_stopped():
            return self.state(self.user_manager) == "inactive"

        self.wait_until(the_user_manager_has_stopped)
        self.assertNotIn("dockerbot-egress", self.tables())

    def test_the_user_manager_does_not_start_when_a_name_server_is_not_an_address(self):
        self.set_name_server("resolver.example")
        self.run_on_host("systemctl", "start", self.user_manager, check=False)
        self.assertEqual(self.state(self.user_manager), "inactive")
        self.assertNotIn("dockerbot-egress", self.tables())

    def test_the_user_manager_does_not_start_when_dockerbot_has_no_subordinate_uid(self):
        self.set_name_server(_UNUSED_NAME_SERVER)
        self.write("/etc/subuid", text="")
        self.run_on_host("systemctl", "start", self.user_manager, check=False)
        self.assertEqual(self.state(self.user_manager), "inactive")
        self.assertNotIn("dockerbot-egress", self.tables())

    def test_a_reload_applies_a_change_of_the_subordinate_uids(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.write("/etc/subuid", text="dockerbot:30000:1000\n")
        self.reload()
        table = self.run_on_host("nft", "list", "table", "inet", "dockerbot-egress").stdout
        self.assertIn("30000-30999", table)

    def test_a_reload_applies_a_change_of_the_name_servers(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.assertEqual(self.connect(_NAME_SERVER_PORT, user="dockerbot"), _REJECTED)
        self.set_name_server(self.peer_address)
        self.reload()
        self.assertEqual(self.connect(_NAME_SERVER_PORT, user="dockerbot"), _CONNECTED)

    def test_a_reload_fails_and_keeps_the_rules_when_a_name_server_is_not_an_address(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.set_name_server("resolver.example")
        self.assertNotEqual(self.reload(check=False).returncode, 0)
        self.assertEqual(self.state(self.user_manager), "active")
        self.assertEqual(self.connect(_OTHER_PORT, user="dockerbot"), _REJECTED)

    def test_a_reload_fails_and_keeps_the_rules_when_dockerbot_has_no_subordinate_uid(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.write("/etc/subuid", text="")
        self.assertNotEqual(self.reload(check=False).returncode, 0)
        self.assertEqual(self.state(self.user_manager), "active")
        self.assertEqual(self.connect(_OTHER_PORT, user="dockerbot"), _REJECTED)

    def test_a_reload_fails_and_keeps_the_rules_when_nft_refuses_them(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        # nft refuses a set that has a range without a UID.
        self.write("/etc/subuid", text="dockerbot:30000:0\n")
        self.assertNotEqual(self.reload(check=False).returncode, 0)
        self.wait_until(self.the_program_has_reported_kept_rules)
        self.assertEqual(self.state(self.user_manager), "active")
        self.assertEqual(self.connect(_OTHER_PORT, user="dockerbot"), _REJECTED)

    def test_a_reload_fails_and_the_program_runs_when_dockerbot_does_not_exist(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.run_on_host("sed", "-i", "/^dockerbot:/d", "/etc/passwd")
        self.assertNotEqual(self.reload(check=False).returncode, 0)
        self.assertEqual(self.state(_UNIT), "active")

    def test_a_reload_after_a_failed_reload_applies_the_change(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.set_name_server("resolver.example")
        self.assertNotEqual(self.reload(check=False).returncode, 0)
        self.set_name_server(self.peer_address)
        self.reload()
        self.assertEqual(self.connect(_NAME_SERVER_PORT, user="dockerbot"), _CONNECTED)

    def test_the_program_runs_after_a_sighup(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.run_on_host("systemctl", "kill", "--signal=HUP", _UNIT)
        # The reload succeeds only when the program has answered it, which
        # is after the signal.
        self.reload()

    def test_the_program_runs_after_a_requester_that_does_not_wait(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.make_getsubids_wait()
        self.run_on_host("python3", "-c", _CONNECT_AND_CLOSE_SCRIPT)
        # The program sends its answer after this, which is after the
        # requester has closed its connection.
        self.run_on_host("touch", _GETSUBIDS_CONTINUES_FILE)
        # The program answers the requests in their order, so this reload
        # succeeds only after the program has handled the first request.
        self.reload()

    def test_a_request_reports_a_program_that_ends_without_an_answer(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.make_getsubids_wait()
        self.run_on_host(
            "sh",
            "-c",
            f"({_EGRESS_PROGRAM} --reload > {_REQUEST_OUTPUT_FILE} 2>&1;"
            f" echo status=$? >> {_REQUEST_OUTPUT_FILE}) &",
        )

        def the_program_handles_the_request():
            return self.run_on_host("pgrep", "-f", _GETSUBIDS, check=False).returncode == 0

        self.wait_until(the_program_handles_the_request)
        self.run_on_host("systemctl", "kill", "--signal=KILL", _UNIT)

        def read_request_output():
            return self.run_on_host("cat", _REQUEST_OUTPUT_FILE).stdout

        def the_request_has_ended():
            return "status=" in read_request_output()

        self.wait_until(the_request_has_ended)
        self.assertEqual(
            read_request_output(),
            "The running program closed the connection without an answer.\nstatus=1\n",
        )

    def test_a_user_other_than_root_cannot_request_a_reload(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        request = self.run_on_host(_EGRESS_PROGRAM, "--reload", user="dockerbot", check=False)
        self.assertIn("PermissionError", request.stderr)


@needs_docker
class DindUnitTest(HostTestCase):
    """Tests dockerbot-dind with a program that replaces Docker and its rootless daemon."""

    def setUp(self):
        self.start_host()
        home = self.run_on_host("sh", "-c", "echo ~dockerbot").stdout.strip()
        self.config_dir = f"{home}/.config"
        self.install(_DIND_HOST_DIR / "dockerbot_dind.py", path=_DIND_PROGRAM)
        self.install(_TEST_DIR / "fake_docker.py", path="/usr/bin/docker")
        self.install(_TEST_DIR / "fake_docker.py", path=_FAKE_DOCKERD_ROOTLESS)
        self.write(
            "/etc/sudoers.d/dockerbot-dind",
            text=f"{_TOOLS_USER} ALL=(dockerbot) NOPASSWD: {_DIND_PROGRAM}\n",
        )
        self.run_on_host("chmod", "0440", "/etc/sudoers.d/dockerbot-dind")
        self.run_on_host("install", "-d", "-o", "dockerbot", "/run/dockerbot")
        self.run_on_host("loginctl", "enable-linger", "dockerbot")
        self.run_on_host("systemctl", "start", self.user_manager)

    def end_process(self, process):
        process.kill()
        process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            stream.close()

    def start_run(self, name="ws"):
        """Starts the action `run` in the way of normalbox, and returns its process."""
        process = subprocess.Popen(
            ["docker", "exec", "-i", "-u", _TOOLS_USER, self.host, *_COMMAND, "run", name],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(self.end_process, process)
        return process

    def start_ready_run(self, name="ws"):
        process = self.start_run(name)
        self.assertEqual(process.stdout.readline(), "READY\n")
        return process

    def end_input(self, process):
        """Closes the standard input of `process`, and returns its exit status."""
        process.stdin.close()
        return process.wait(timeout=_TIMEOUT_IN_SECONDS)

    def stop(self):
        """Runs the action `stop` in the way of normalbox, and returns its result."""
        return self.run_on_host(*_COMMAND, "stop", "ws", user=_TOOLS_USER, check=False)

    def run_as_dockerbot(self, *arguments):
        return self.run_on_host(_DIND_PROGRAM, *arguments, user="dockerbot", check=False)

    def kill_on_host(self, pattern, *, signal="KILL"):
        self.run_on_host("pkill", f"-{signal}", "-f", pattern)

    def no_program_runs(self):
        pattern = "|".join(_PROGRAM_PATTERNS)
        return self.run_on_host("pgrep", "-f", pattern, check=False).returncode != 0

    def run_systemctl_of_dockerbot(self, *arguments):
        return self.run_on_host(
            "env",
            f"XDG_RUNTIME_DIR=/run/user/{self.dockerbot_uid}",
            "systemctl",
            "--user",
            *arguments,
            user="dockerbot",
            check=False,
        )

    def unit_state(self, unit):
        return self.run_systemctl_of_dockerbot("is-active", unit).stdout.strip()

    def dind_state(self):
        return self.unit_state("dind-ws.service")

    def the_socket_exists(self):
        return self.run_on_host("test", "-S", _DIND_SOCKET, check=False).returncode == 0

    def the_container_runs(self, name="ws"):
        script = f"kill -0 $(cat {fake_docker.build_pid_path(name)})"
        return self.run_on_host("sh", "-c", script, check=False).returncode == 0

    def the_dind_has_stopped(self):
        states = {unit: self.unit_state(unit) for unit in ("dind-ws.service", _DAEMON_UNIT, _SLICE)}
        return set(states.values()) == {"inactive"} and not self.the_container_runs()

    def test_prints_ready_after_the_dind_has_created_its_socket(self):
        self.start_ready_run()
        self.assertTrue(self.the_socket_exists())
        self.assertEqual(self.dind_state(), "active")

    def test_runs_the_daemon_and_the_container_in_the_slice_of_the_workspace(self):
        self.start_ready_run()
        for unit in (_DAEMON_UNIT, fake_docker.build_container_unit_name("ws")):
            with self.subTest(unit=unit):
                slice_of_unit = self.run_systemctl_of_dockerbot(
                    "show", "--property=Slice", "--value", unit
                ).stdout.strip()
                self.assertEqual(slice_of_unit, _SLICE)

    def test_returns_after_the_dind_has_stopped_when_the_input_ends(self):
        process = self.start_ready_run()
        self.assertTrue(self.the_container_runs())
        self.assertEqual(self.end_input(process), 0)
        self.assertTrue(self.the_dind_has_stopped())

    def test_prints_only_the_line_ready(self):
        process = self.start_ready_run()
        self.assertEqual(self.end_input(process), 0)
        self.assertEqual(process.stdout.read(), "")

    def start_unit_that_refuses_a_stop(self):
        self.run_on_host(
            "env",
            f"XDG_RUNTIME_DIR=/run/user/{self.dockerbot_uid}",
            "systemd-run",
            "--user",
            "--unit=dind-ws.service",
            "--property=RefuseManualStop=yes",
            "/bin/sleep",
            "infinity",
            user="dockerbot",
        )

    def test_fails_when_the_unit_of_an_earlier_run_does_not_stop(self):
        self.start_unit_that_refuses_a_stop()
        process = self.start_run()
        self.assertEqual(process.stdout.readline(), "")
        self.assertNotEqual(process.wait(timeout=_TIMEOUT_IN_SECONDS), 0)
        self.assertIn("dockerbot-dind: dind-ws.service did not stop: ", process.stderr.read())
        self.assertFalse(self.the_container_runs())

    def test_fails_when_the_rootless_daemon_does_not_start(self):
        self.write(str(fake_docker.MODE_PATH), text="fail-daemon\n")
        process = self.start_run()
        # The input stays open, so the program ends because the unit failed.
        self.assertEqual(process.stdout.readline(), "")
        self.assertNotEqual(process.wait(timeout=_TIMEOUT_IN_SECONDS), 0)
        self.assertIn(f"the start of {_DAEMON_UNIT} returned 1", process.stderr.read())
        self.assertTrue(self.the_dind_has_stopped())

    def test_fails_when_the_user_manager_does_not_run(self):
        self.run_on_host("systemctl", "stop", self.user_manager)
        process = self.start_run()
        self.assertEqual(process.stdout.readline(), "")
        self.assertNotEqual(process.wait(timeout=_TIMEOUT_IN_SECONDS), 0)
        self.assertIn("dockerbot-dind: ", process.stderr.read())

    def test_the_journal_has_the_output_of_the_docker_commands(self):
        process = self.start_ready_run()
        self.assertEqual(self.end_input(process), 0)
        journal = self.run_on_host(
            "journalctl", "--identifier=dind-ws", "--output=cat", "--no-pager"
        ).stdout
        for source in ("the daemon", "rm", "network", "run", "stop"):
            self.assertIn(f"output of {source}\n", journal)

    def test_refuses_the_action_of_the_unit_in_another_process(self):
        result = self.run_as_dockerbot("run-in-unit", "ws")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must be the process of dind-ws.service", result.stderr)
        self.assertFalse(self.the_container_runs())

    def test_refuses_the_action_of_the_unit_while_the_unit_runs(self):
        self.start_ready_run()
        result = self.run_as_dockerbot("run-in-unit", "ws")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must be the process of dind-ws.service", result.stderr)

    def test_the_dind_stops_when_the_process_that_holds_the_input_is_killed(self):
        process = self.start_ready_run()
        process.kill()
        self.wait_until(self.the_dind_has_stopped)

    def test_the_dind_runs_until_the_input_ends_after_the_program_is_killed(self):
        process = self.start_ready_run()
        for pattern in _PROGRAM_PATTERNS:
            self.kill_on_host(pattern)
        self.wait_until(self.no_program_runs)
        # The premise of the last step is that the DinD still runs.
        self.assertEqual(self.dind_state(), "active")
        self.assertTrue(self.the_container_runs())
        process.stdin.close()
        self.wait_until(self.the_dind_has_stopped)

    def test_the_dind_stops_when_the_process_of_the_unit_is_killed(self):
        process = self.start_ready_run()
        self.kill_on_host(_UNIT_PROCESS_PATTERN)
        self.assertNotEqual(process.wait(timeout=_TIMEOUT_IN_SECONDS), 0)
        self.assertTrue(self.the_dind_has_stopped())

    def test_the_dind_stops_when_the_client_of_the_container_is_killed(self):
        process = self.start_ready_run()
        self.kill_on_host(_CONTAINER_CLIENT_PATTERN)
        self.assertNotEqual(process.wait(timeout=_TIMEOUT_IN_SECONDS), 0)
        self.assertIn("the command of the DinD container returned -9", process.stderr.read())
        self.assertTrue(self.the_dind_has_stopped())

    def test_fails_when_the_container_fails_and_an_earlier_run_left_its_socket(self):
        self.assertEqual(self.end_input(self.start_ready_run()), 0)
        # The premise of the test is that the earlier run left its socket.
        self.assertTrue(self.the_socket_exists())
        self.write(str(fake_docker.MODE_PATH), text="fail\n")
        process = self.start_run()
        # The input stays open, so the program ends because the unit failed.
        self.assertEqual(process.stdout.readline(), "")
        self.assertNotEqual(process.wait(timeout=_TIMEOUT_IN_SECONDS), 0)
        self.assertIn("systemd-run returned 1 for dind-ws.service", process.stderr.read())
        self.assertFalse(self.the_socket_exists())

    def test_removes_a_directory_at_the_path_of_the_socket(self):
        self.run_on_host("mkdir", "-p", f"{_DIND_SOCKET}/directory", user="dockerbot")
        self.start_ready_run()
        self.assertTrue(self.the_socket_exists())

    def test_a_user_other_than_dockerbot_can_create_a_file_in_the_directory_of_the_dind(self):
        # The DinD creates its socket with a subordinate UID of dockerbot.
        self.start_ready_run()
        self.run_on_host("touch", f"{_DIND_DIR}/file", user=_TOOLS_USER)

    def start_run_and_wait_for_state_of_daemon(self, state):
        process = self.start_run()

        def the_daemon_has_the_state():
            return self.unit_state(_DAEMON_UNIT) == state

        self.wait_until(the_daemon_has_the_state)
        return process

    def test_returns_when_the_input_ends_while_the_daemon_does_not_get_ready(self):
        self.write(str(fake_docker.MODE_PATH), text="hang-daemon\n")
        process = self.start_run_and_wait_for_state_of_daemon("activating")
        process.stdin.close()
        self.assertEqual(process.stdout.readline(), "")
        self.assertEqual(process.wait(timeout=_TIMEOUT_IN_SECONDS), 0)
        self.assertTrue(self.the_dind_has_stopped())

    def test_returns_when_the_input_ends_before_the_dind_is_ready(self):
        process = self.start_run_and_wait_for_state_of_daemon("active")
        process.stdin.close()
        self.assertEqual(process.stdout.readline(), "")
        self.assertEqual(process.wait(timeout=_TIMEOUT_IN_SECONDS), 0)
        self.assertTrue(self.the_dind_has_stopped())

    def test_fails_when_the_dind_fails_while_it_runs(self):
        process = self.start_ready_run()
        self.run_on_host("sh", "-c", f"kill -KILL $(cat {fake_docker.build_pid_path('ws')})")
        # The input stays open, so the program ends because the unit failed.
        self.assertNotEqual(process.wait(timeout=_TIMEOUT_IN_SECONDS), 0)
        self.assertIn("systemd-run returned 1 for dind-ws.service", process.stderr.read())

    def test_the_stop_of_the_slice_ends_a_container_that_the_stop_command_left(self):
        process = self.start_ready_run()
        self.write(str(fake_docker.MODE_PATH), text="ignore-stop\n")
        self.assertEqual(self.end_input(process), 0)
        self.assertTrue(self.the_dind_has_stopped())

    def test_the_dind_of_a_workspace_with_a_longer_name_runs_after_the_stop(self):
        self.start_ready_run(_LONGER_NAME)
        self.assertEqual(self.end_input(self.start_ready_run()), 0)
        self.assertTrue(self.the_container_runs(_LONGER_NAME))

    def make_the_slice_refuse_a_stop(self):
        self.write(
            f"{self.config_dir}/systemd/user/{_SLICE}", text="[Unit]\nRefuseManualStop=yes\n"
        )
        # The user manager of dockerbot reads the file, and root wrote it.
        self.run_on_host("chown", "-R", "dockerbot", self.config_dir)
        self.run_systemctl_of_dockerbot("daemon-reload")

    def test_fails_when_the_slice_does_not_stop(self):
        process = self.start_ready_run()
        self.make_the_slice_refuse_a_stop()
        self.assertNotEqual(self.end_input(process), 0)
        self.assertIn(f"dockerbot-dind: {_SLICE} did not stop: ", process.stderr.read())

    def test_the_stop_fails_when_the_slice_does_not_stop(self):
        self.start_ready_run()
        self.make_the_slice_refuse_a_stop()
        result = self.stop()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"dockerbot-dind: {_SLICE} did not stop: ", result.stderr)

    def test_the_stop_stops_a_dind_that_runs(self):
        process = self.start_ready_run()
        self.assertEqual(self.stop().returncode, 0)
        self.assertTrue(self.the_dind_has_stopped())
        process.wait(timeout=_TIMEOUT_IN_SECONDS)

    def test_the_stop_succeeds_when_no_dind_ran(self):
        result = self.stop()
        self.assertEqual((result.returncode, result.stdout), (0, ""))

    def test_the_stop_succeeds_after_the_process_that_holds_the_input_is_killed(self):
        process = self.start_ready_run()
        process.kill()
        self.assertEqual(self.stop().returncode, 0)
        self.assertTrue(self.the_dind_has_stopped())

    def test_the_stop_fails_when_the_unit_does_not_stop(self):
        self.start_unit_that_refuses_a_stop()
        result = self.stop()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dockerbot-dind: dind-ws.service did not stop: ", result.stderr)

    def test_stops_the_dind_after_an_interrupt(self):
        process = self.start_ready_run()
        self.kill_on_host(_RUN_PROGRAM_PATTERN, signal="INT")
        self.assertEqual(process.wait(timeout=_TIMEOUT_IN_SECONDS), _INTERRUPTED_STATUS)
        self.assertTrue(self.the_dind_has_stopped())

    def test_refuses_a_name_that_is_not_the_name_of_a_workspace(self):
        process = self.start_run("..")
        _, errors = process.communicate(timeout=_TIMEOUT_IN_SECONDS)
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("'..' is not the name of a workspace", errors)


# The skip needs its own variable, so that the tests fail, and are not
# skipped, when a container of the daemon cannot create a socket of vsock.
needs_vsock_in_containers = unittest.skipIf(
    os.environ.get("NORMALBOX_DOCKER_VSOCK_TESTS") == "skip",
    "NORMALBOX_DOCKER_VSOCK_TESTS=skip states that a container of the Docker daemon cannot"
    " create a socket of vsock",
)


# The variable of the tests of vsock cannot serve this skip, because a
# daemon whose containers cannot create a socket of vsock can let them call
# the system calls of the kernel keyrings.
needs_keyrings_in_containers = unittest.skipIf(
    os.environ.get("NORMALBOX_DOCKER_KEYRING_TESTS") == "skip",
    "NORMALBOX_DOCKER_KEYRING_TESTS=skip states that a container of the Docker daemon cannot"
    " call the system calls of the kernel keyrings",
)


class DockerdSeccompTestCase(HostTestCase):
    """A test of dockerd-seccomp with a program that replaces dockerd."""

    def start_host_with(self, script_name):
        self.start_host()
        self.install(_DIND_HOST_DIR / "dockerd_seccomp.py", path=_SECCOMP_PROGRAM)
        self.install(_TEST_DIR / script_name, path=_FAKE_DOCKERD)


@needs_docker
class DockerdSeccompTest(DockerdSeccompTestCase):
    def setUp(self):
        self.start_host_with("create_socket.py")

    def outcome_of_socket_creation(self, family, *, program):
        """Returns the outcome that create_socket.py prints when `program` runs it."""
        return self.run_on_host(program, str(family)).stdout

    def assert_only_the_filter_refuses(self, family):
        # A daemon whose containers cannot create the socket gives the same
        # error as the filter.
        outcome_without_filter = self.outcome_of_socket_creation(family, program=_FAKE_DOCKERD)
        self.assertEqual(outcome_without_filter, _CREATED)
        outcome_with_filter = self.outcome_of_socket_creation(family, program=_SECCOMP_PROGRAM)
        self.assertEqual(outcome_with_filter, _UNSUPPORTED_FAMILY)

    @needs_vsock_in_containers
    def test_refuses_a_socket_of_vsock(self):
        self.assert_only_the_filter_refuses(socket.AF_VSOCK)

    @needs_vsock_in_containers
    def test_refuses_a_socket_of_vsock_whose_family_has_a_set_bit_in_the_upper_32_bits(self):
        for bit in (32, 63):
            with self.subTest(bit=bit):
                self.assert_only_the_filter_refuses((1 << bit) | socket.AF_VSOCK)

    def test_creates_a_socket_of_another_family(self):
        outcome = self.outcome_of_socket_creation(socket.AF_UNIX, program=_SECCOMP_PROGRAM)
        self.assertEqual(outcome, _CREATED)


@needs_docker
@needs_keyrings_in_containers
class DockerdSeccompKeyringTest(DockerdSeccompTestCase):
    def setUp(self):
        self.start_host_with("call_keyring.py")

    def test_refuses_the_system_calls_of_the_keyrings(self):
        for name in _KEYRING_SYSTEM_CALLS:
            with self.subTest(name=name):
                outcome_without_filter = self.run_on_host(_FAKE_DOCKERD, name).stdout
                self.assertNotEqual(outcome_without_filter, _NOT_IMPLEMENTED)
                outcome_with_filter = self.run_on_host(_SECCOMP_PROGRAM, name).stdout
                self.assertEqual(outcome_with_filter, _NOT_IMPLEMENTED)


if __name__ == "__main__":
    unittest.main()
