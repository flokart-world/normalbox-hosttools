"""Tests the egress limits of dockerbot in a container that runs systemd."""

import os
import time
import unittest

from normalbox import HOSTTOOLS_ROOT
from tests import TESTS_ROOT
from tests.docker_fixtures import inspect_network_field, run_docker, start_container

_IMAGE = "normalbox-dind-host-test"
_TEST_DIR = TESTS_ROOT / "dind_host"
_DIND_HOST_DIR = HOSTTOOLS_ROOT / "dind_host"
_UNIT = "dockerbot-egress.service"
_UNIT_DIR = "/etc/systemd/system"
_CONNECT_SCRIPT = "/usr/local/libexec/connect.py"
_IPV6_LOOPBACK = "::1"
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
_REJECTED_OVER_IPV6 = "EACCES\n"
_REFUSED = "ECONNREFUSED\n"

needs_docker = unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to run a privileged container with systemd",
)


@needs_docker
class DockerbotEgressTest(unittest.TestCase):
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

    def set_name_server(self, name_server):
        self.write("/etc/resolv.conf", text=f"nameserver {name_server}\n")

    def state(self, unit):
        return self.run_on_host("systemctl", "is-active", unit, check=False).stdout.strip()

    def start_user_manager(self, *, name_server):
        """Starts the user manager of dockerbot, which starts the program first."""
        self.set_name_server(name_server)
        self.run_on_host("systemctl", "start", self.user_manager)
        self.assertEqual(self.state(_UNIT), "active")

    def reload(self, *, check=True):
        # `systemctl reload` returns before the program has loaded the rules.
        return self.run_on_host("systemctl", "reload", _UNIT, check=check)

    def send_sighup(self):
        self.run_on_host("systemctl", "kill", "--signal=HUP", _UNIT)

    def tables(self):
        return self.run_on_host("nft", "list", "tables").stdout

    def report_count(self):
        journal = self.run_on_host("journalctl", f"--unit={_UNIT}", "--no-pager").stdout
        return journal.count("The rules keep their last state")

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
        uid = self.run_on_host("id", "-u", "dockerbot").stdout.strip()
        self.user_manager = f"user@{uid}.service"
        self.install(
            _DIND_HOST_DIR / "dockerbot_egress.py", path="/usr/local/libexec/dockerbot-egress"
        )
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

        def the_table_has_the_new_range():
            table = self.run_on_host("nft", "list", "table", "inet", "dockerbot-egress").stdout
            return "30000-30999" in table

        self.wait_until(the_table_has_the_new_range)

    def test_a_reload_applies_a_change_of_the_name_servers(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.assertEqual(self.connect(_NAME_SERVER_PORT, user="dockerbot"), _REJECTED)
        self.set_name_server(self.peer_address)
        self.reload()

        def dockerbot_connects_to_the_name_server():
            return self.connect(_NAME_SERVER_PORT, user="dockerbot") == _CONNECTED

        self.wait_until(dockerbot_connects_to_the_name_server)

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

    def test_a_sighup_keeps_the_rules_when_the_program_cannot_read_them(self):
        # The check of the reload can pass before a file changes, so the
        # program must also handle a failed read after SIGHUP.
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.set_name_server("resolver.example")
        self.send_sighup()

        def the_program_has_reported_the_file():
            return self.report_count() == 1

        self.wait_until(the_program_has_reported_the_file)
        self.assertEqual(self.state(self.user_manager), "active")
        self.assertEqual(self.connect(_OTHER_PORT, user="dockerbot"), _REJECTED)

    def test_a_reload_after_a_failed_reload_applies_the_change(self):
        self.start_user_manager(name_server=_UNUSED_NAME_SERVER)
        self.set_name_server("resolver.example")
        self.assertNotEqual(self.reload(check=False).returncode, 0)
        self.set_name_server(self.peer_address)
        self.reload()

        def dockerbot_connects_to_the_name_server():
            return self.connect(_NAME_SERVER_PORT, user="dockerbot") == _CONNECTED

        self.wait_until(dockerbot_connects_to_the_name_server)


if __name__ == "__main__":
    unittest.main()
