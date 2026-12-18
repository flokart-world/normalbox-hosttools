import unittest
from unittest import mock

from normalbox import box_egress
from normalbox.docker_client import prepare_docker_client
from tests.docker_client_fixtures import TEST_DOCKER_CLIENT
from tests.docker_fixtures import (
    DOCKER_TIMEOUT_IN_SECONDS,
    PEER_PORT,
    inspect_network_field,
    run_docker,
    start_container,
)
from tests.egress_fixtures import FAKE_IMAGE, TEST_DIR, EgressTestCase, addresses
from tests.process_results import completed

_PORT_IN_NAMESPACE = 8000


class BuildBoxRulesetTest(unittest.TestCase):
    def test_the_rules_reject_the_non_public_destinations_of_sent_packets(self):
        self.assertEqual(
            box_egress.build_ruleset(allowed_addresses=(), name_servers=()),
            (TEST_DIR / "box-ruleset.nft").read_text(),
        )

    def test_the_rules_accept_the_allowed_addresses_and_the_name_servers(self):
        ruleset = box_egress.build_ruleset(
            allowed_addresses=addresses("172.18.0.3", "fd00::3", "172.18.0.4"),
            name_servers=addresses("192.168.1.1", "fe80::1"),
        )
        accept_rules = (
            "    ct state established accept\n"
            "    ip daddr { 172.18.0.3, 172.18.0.4 } accept\n"
            "    ip6 daddr { fd00::3 } accept\n"
            "    ip daddr { 192.168.1.1 } meta l4proto { tcp, udp } th dport 53 accept\n"
            "    ip6 daddr { fe80::1 } meta l4proto { tcp, udp } th dport 53 accept\n"
        )
        self.assertIn(accept_rules, ruleset)


class RestrictBoxEgressCommandTest(unittest.TestCase):
    def test_the_box_gets_its_rules_with_the_name_servers_of_the_container(self):
        results = [completed(stdout="nameserver 192.168.1.1\n"), completed()]
        with mock.patch("subprocess.run", side_effect=results) as run:
            box_egress.restrict(
                container="holder-id",
                image=FAKE_IMAGE,
                allowed_addresses=addresses("172.18.0.3"),
                docker_client=TEST_DOCKER_CLIENT,
                timeout_in_seconds=DOCKER_TIMEOUT_IN_SECONDS,
            )
        self.assertEqual(
            run.call_args.kwargs["input"],
            box_egress.build_ruleset(
                allowed_addresses=addresses("172.18.0.3"),
                name_servers=addresses("192.168.1.1"),
            ),
        )
        for call in run.call_args_list:
            self.assertIn("container:holder-id", call.args[0])
            self.assertIn(FAKE_IMAGE, call.args[0])
            self.assertEqual(call.kwargs["timeout"], DOCKER_TIMEOUT_IN_SECONDS)


class _BoxEgressTestCase(EgressTestCase):
    def restrict(self):
        box_egress.restrict(
            container=self.holder,
            image=self.image,
            allowed_addresses=[self.allowed_address],
            docker_client=prepare_docker_client(),
            timeout_in_seconds=DOCKER_TIMEOUT_IN_SECONDS,
        )


class RestrictBoxEgressTest(_BoxEgressTestCase):
    def test_the_rules_let_a_program_reach_only_public_and_allowed_addresses(self):
        self.assertTrue(self.send_udp("before"))
        self.restrict()
        self.assertFalse(self.send_udp("after"))
        self.assertTrue(self.connect(self.allowed_address, port=PEER_PORT))
        self.assertTrue(self.connect("example.com", port=80))
        self.assertEqual(self.payloads_of_the_other_peer(), ["before"])

    def test_a_packet_socket_passes_the_rules_only_with_net_raw(self):
        self.restrict()
        self.assertEqual(self.send_frame("with-net-raw").returncode, 0)
        without_net_raw = self.send_frame("without-net-raw", options=("--cap-drop", "NET_RAW"))
        self.assertIn("PermissionError", without_net_raw.stderr)
        self.assertEqual(self.payloads_of_the_other_peer(), ["with-net-raw"])

    def test_root_in_the_namespace_cannot_change_the_rules(self):
        self.restrict()
        for command in ("list ruleset", "flush ruleset", "delete table inet normalbox"):
            with self.subTest(command):
                result = self.run_in_namespace("nft", *command.split(), image=self.image)
                self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.send_udp("after"))

    def test_a_program_in_the_namespace_answers_a_private_address(self):
        self.restrict()
        start_container(
            self,
            "ncat",
            "-lk",
            str(_PORT_IN_NAMESPACE),
            "-c",
            "echo answer",
            image=self.ncat_image,
            options=("--network", f"container:{self.holder}"),
        )
        holder_address = inspect_network_field(self.holder, field="IPAddress")
        connect = f"ncat -w 5 {holder_address} {_PORT_IN_NAMESPACE} < /dev/null"
        answer = run_docker(
            "exec",
            self.allowed_peer,
            "sh",
            "-c",
            f"for attempt in 1 2 3 4 5; do {connect} && break; sleep 1; done",
        )
        self.assertEqual(answer.stdout, "answer\n")

    def test_the_containers_that_load_the_rules_do_not_remain(self):
        def list_containers():
            return set(run_docker("ps", "-a", "-q").stdout.split())

        containers_before = list_containers()
        self.restrict()
        self.assertEqual(list_containers() - containers_before, set())


class RestrictBoxEgressOverIpv6Test(_BoxEgressTestCase):
    network_options = ("--ipv6",)
    address_field = "GlobalIPv6Address"

    def test_the_rules_reject_a_packet_over_ipv6(self):
        self.assertTrue(self.send_udp("before"))
        self.restrict()
        self.assertFalse(self.send_udp("after"))
        self.assertTrue(self.connect(self.allowed_address, port=PEER_PORT))
        self.assertEqual(self.payloads_of_the_other_peer(), ["before"])


if __name__ == "__main__":
    unittest.main()
