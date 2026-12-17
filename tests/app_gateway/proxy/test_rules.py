import ipaddress
import unittest
from unittest import mock

from normalbox.app_gateway.proxy import rules
from normalbox.docker_client import DockerClient
from normalbox.nftables import DestinationPortTranslation
from tests import TESTS_ROOT
from tests.docker_fixtures import DOCKER_TIMEOUT_IN_SECONDS
from tests.egress_fixtures import FAKE_IMAGE, addresses
from tests.process_results import completed

_RULESET = (TESTS_ROOT / "app_gateway" / "proxy" / "ruleset.nft").read_text()
_APP_PORT_TRANSLATION = DestinationPortTranslation(
    address=ipaddress.IPv4Address("172.18.0.2"), requested_port=80, target_port=8000
)


class BuildRulesetTest(unittest.TestCase):
    def test_the_rules_change_the_port_of_the_app_and_reject_the_non_public_destinations(self):
        self.assertEqual(
            rules.build_ruleset(
                app_port_translation=_APP_PORT_TRANSLATION, name_servers=addresses("127.0.0.11")
            ),
            _RULESET,
        )


class LoadCommandTest(unittest.TestCase):
    def test_the_proxy_gets_its_rules_with_the_name_servers_of_the_container(self):
        results = [completed(stdout="nameserver 127.0.0.11\n"), completed()]
        with mock.patch("subprocess.run", side_effect=results) as run:
            rules.load(
                container="proxy-id",
                image=FAKE_IMAGE,
                app_port_translation=_APP_PORT_TRANSLATION,
                docker_client=DockerClient(environment=None),
                timeout_in_seconds=DOCKER_TIMEOUT_IN_SECONDS,
            )
        self.assertEqual(run.call_args.kwargs["input"], _RULESET)
        for call in run.call_args_list:
            self.assertIn("container:proxy-id", call.args[0])
            self.assertIn(FAKE_IMAGE, call.args[0])
            self.assertEqual(call.kwargs["timeout"], DOCKER_TIMEOUT_IN_SECONDS)


if __name__ == "__main__":
    unittest.main()
