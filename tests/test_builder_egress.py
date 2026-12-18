import unittest
from unittest import mock

from normalbox import builder_egress
from normalbox.docker_client import prepare_docker_client
from tests.docker_client_fixtures import TEST_DOCKER_CLIENT
from tests.docker_fixtures import DOCKER_TIMEOUT_IN_SECONDS
from tests.egress_fixtures import FAKE_IMAGE, TEST_DIR, EgressTestCase, addresses
from tests.process_results import completed


class BuildBuilderRulesetTest(unittest.TestCase):
    def test_the_rules_drop_the_non_public_destinations_on_each_device(self):
        self.assertEqual(
            builder_egress.build_ruleset(
                devices=["eth0", "eth1"], name_servers=addresses("192.168.1.1")
            ),
            (TEST_DIR / "builder-ruleset.nft").read_text(),
        )


class RestrictBuilderEgressCommandTest(unittest.TestCase):
    def test_the_builder_gets_its_rules_for_each_device_except_the_loopback_one(self):
        results = [
            completed(stdout="eth0\nlo\n"),
            completed(stdout="nameserver 8.8.8.8\n"),
            completed(),
        ]
        with mock.patch("subprocess.run", side_effect=results) as run:
            builder_egress.restrict(
                container="holder-id",
                image=FAKE_IMAGE,
                docker_client=TEST_DOCKER_CLIENT,
                timeout_in_seconds=DOCKER_TIMEOUT_IN_SECONDS,
            )
        self.assertEqual(
            run.call_args.kwargs["input"],
            builder_egress.build_ruleset(devices=["eth0"], name_servers=addresses("8.8.8.8")),
        )
        for call in run.call_args_list:
            self.assertIn("container:holder-id", call.args[0])
            self.assertIn(FAKE_IMAGE, call.args[0])
            self.assertEqual(call.kwargs["timeout"], DOCKER_TIMEOUT_IN_SECONDS)


class _BuilderEgressTestCase(EgressTestCase):
    def restrict(self):
        builder_egress.restrict(
            container=self.holder,
            image=self.image,
            docker_client=prepare_docker_client(),
            timeout_in_seconds=DOCKER_TIMEOUT_IN_SECONDS,
        )


class RestrictBuilderEgressTest(_BuilderEgressTestCase):
    def test_the_rules_stop_a_udp_socket_and_a_packet_socket(self):
        self.assertEqual(self.send_frame("frame-before").returncode, 0)
        self.restrict()
        self.send_udp("udp-after")
        self.send_frame("frame-after")
        self.send_frame("frame-after-without-queue", script_options=("--bypass-qdisc",))
        self.assertTrue(self.connect("example.com", port=80))
        self.assertEqual(self.payloads_of_the_other_peer(), ["frame-before"])


class RestrictBuilderEgressOverIpv6Test(_BuilderEgressTestCase):
    network_options = ("--ipv6",)
    address_field = "GlobalIPv6Address"

    def test_the_rules_drop_a_packet_over_ipv6(self):
        self.assertTrue(self.send_udp("before"))
        self.restrict()
        self.send_udp("after")
        self.assertEqual(self.payloads_of_the_other_peer(), ["before"])


if __name__ == "__main__":
    unittest.main()
