import ipaddress
import json
import subprocess
import unittest
from pathlib import Path
from types import MappingProxyType
from unittest import mock

from normalbox import project_containers
from normalbox.errors import CommandError
from normalbox.nftables import DestinationPortTranslation
from tests.docker_client_fixtures import TEST_DOCKER_CLIENT
from tests.process_results import completed
from tests.workspace_case import WorkspaceTestCase

_EGRESS_IMAGE_ID = "sha256:" + "e" * 64
_NETWORK_HOLDER = "reserved_network-holder"
_APP_GATEWAY_PROXY = "reserved_app-gateway-proxy"
_CREDENTIAL_PROXY = "reserved_credential-proxy"
_COMPOSE_PREFIX_LENGTH = 4


def _compose_arguments(run):
    """Returns the arguments that each call of `run` gave after the options of the project."""
    return [call.args[0][_COMPOSE_PREFIX_LENGTH:] for call in run.call_args_list]


def _fake_subprocess_run(*, running_services=(), networks_by_container=MappingProxyType({})):
    """Returns a fake of subprocess.run that answers for the containers of a project."""

    def run(command, **kwargs):
        if command[_COMPOSE_PREFIX_LENGTH:-1] == ["ps", "-q", "--status", "running"]:
            service = command[-1]
            return completed(stdout=f"{service}-id\n" if service in running_services else "\n")
        if command[:2] == ["docker", "inspect"]:
            return completed(stdout=json.dumps(networks_by_container[command[-1]]) + "\n")
        return completed()

    return mock.Mock(side_effect=run)


def _fake_subprocess_run_for_start(*, running_services, credential_proxy_networks=None):
    """Returns a fake of subprocess.run in which the network holder has an address."""
    networks_by_container = {
        f"{_NETWORK_HOLDER}-id": {"normalbox-my-ws_default": {"IPAddress": "172.18.0.2"}}
    }
    if credential_proxy_networks is not None:
        networks_by_container[f"{_CREDENTIAL_PROXY}-id"] = credential_proxy_networks
    return _fake_subprocess_run(
        running_services=running_services, networks_by_container=networks_by_container
    )


def _build_run_that_records_each_up(*, events, run):
    """Returns a function that calls `run` after it records a `compose up`.

    The function adds the arguments of each `compose up` to `events`.
    """

    def run_and_record(command, **kwargs):
        arguments = command[_COMPOSE_PREFIX_LENGTH:]
        if "up" in arguments:
            events.append(arguments)
        return run(command, **kwargs)

    return run_and_record


class StartTest(WorkspaceTestCase):
    def start(
        self,
        *,
        credential_proxy_config,
        run,
        restrict_box_egress,
        load_app_gateway_proxy_rules=None,
        writable_bind_sources=(),
    ):
        with (
            mock.patch.object(
                project_containers, "write_plan", return_value=Path("/run/compose.json")
            ),
            mock.patch("subprocess.run", run),
            mock.patch.object(project_containers.box_egress, "restrict", restrict_box_egress),
            mock.patch.object(
                project_containers.app_gateway_proxy_rules,
                "load",
                load_app_gateway_proxy_rules or mock.Mock(),
            ),
        ):
            project_containers.start(
                self.ws,
                plan=mock.Mock(
                    credential_proxy_config=credential_proxy_config,
                    writable_bind_sources=writable_bind_sources,
                ),
                egress_image_id=_EGRESS_IMAGE_ID,
                docker_client=TEST_DOCKER_CLIENT,
            )

    def test_no_container_starts_when_another_user_can_reach_a_path_that_the_box_writes(self):
        run = mock.Mock()
        sources = (Path("/home/user/ws"), Path("/run/dockerbot/ws"))
        refusal = CommandError("another user of the host can reach '/run/dockerbot/ws'")
        with (
            mock.patch.object(
                project_containers, "check_writable_bind_source", side_effect=[None, refusal]
            ) as check,
            self.assertRaises(CommandError) as raised,
        ):
            self.start(
                credential_proxy_config=None,
                run=run,
                restrict_box_egress=mock.Mock(),
                writable_bind_sources=sources,
            )
        self.assertIs(raised.exception, refusal)
        self.assertEqual([call.args[0] for call in check.call_args_list], list(sources))
        run.assert_not_called()

    def test_the_box_starts_after_the_rules_are_in_both_network_namespaces(self):
        run = _fake_subprocess_run_for_start(running_services={_NETWORK_HOLDER, _APP_GATEWAY_PROXY})
        events = []
        run.side_effect = _build_run_that_records_each_up(events=events, run=run.side_effect)
        restrict_box_egress = mock.Mock(
            side_effect=lambda **kwargs: events.append("egress limits of the box")
        )
        load_app_gateway_proxy_rules = mock.Mock(
            side_effect=lambda **kwargs: events.append("rules of the proxy of the app gateway")
        )
        self.start(
            credential_proxy_config=None,
            run=run,
            restrict_box_egress=restrict_box_egress,
            load_app_gateway_proxy_rules=load_app_gateway_proxy_rules,
        )
        up_arguments = ["-f", "/run/compose.json", "up", "-d", "--remove-orphans"]
        self.assertEqual(
            events,
            [
                [*up_arguments, _NETWORK_HOLDER, _APP_GATEWAY_PROXY],
                "rules of the proxy of the app gateway",
                "egress limits of the box",
                up_arguments,
            ],
        )
        restrict_box_egress.assert_called_once_with(
            container=f"{_NETWORK_HOLDER}-id",
            image=_EGRESS_IMAGE_ID,
            allowed_addresses=[],
            docker_client=TEST_DOCKER_CLIENT,
            timeout_in_seconds=30,
        )

    def test_the_rules_of_the_proxy_of_the_app_gateway_send_the_port_of_the_app_url_to_the_box(
        self,
    ):
        run = _fake_subprocess_run_for_start(running_services={_NETWORK_HOLDER, _APP_GATEWAY_PROXY})
        load_app_gateway_proxy_rules = mock.Mock()
        self.start(
            credential_proxy_config=None,
            run=run,
            restrict_box_egress=mock.Mock(),
            load_app_gateway_proxy_rules=load_app_gateway_proxy_rules,
        )
        load_app_gateway_proxy_rules.assert_called_once_with(
            container=f"{_APP_GATEWAY_PROXY}-id",
            image=_EGRESS_IMAGE_ID,
            app_port_translation=DestinationPortTranslation(
                address=ipaddress.IPv4Address("172.18.0.2"), requested_port=80, target_port=8000
            ),
            docker_client=TEST_DOCKER_CLIENT,
            timeout_in_seconds=30,
        )

    def test_the_egress_limits_allow_the_address_of_the_credential_proxy(self):
        run = _fake_subprocess_run_for_start(
            running_services={_NETWORK_HOLDER, _APP_GATEWAY_PROXY, _CREDENTIAL_PROXY},
            credential_proxy_networks={"normalbox-my-ws_default": {"IPAddress": "172.18.0.3"}},
        )
        restrict_box_egress = mock.Mock()
        self.start(
            credential_proxy_config="server {}", run=run, restrict_box_egress=restrict_box_egress
        )
        self.assertEqual(
            _compose_arguments(run)[0],
            [
                "-f",
                "/run/compose.json",
                "up",
                "-d",
                "--remove-orphans",
                _NETWORK_HOLDER,
                _APP_GATEWAY_PROXY,
                _CREDENTIAL_PROXY,
            ],
        )
        self.assertEqual(
            restrict_box_egress.call_args.kwargs["allowed_addresses"],
            [ipaddress.ip_address("172.18.0.3")],
        )

    def assert_only_the_services_before_the_box_started(self, run):
        up_arguments = [arguments for arguments in _compose_arguments(run) if "up" in arguments]
        self.assertEqual(len(up_arguments), 1)
        self.assertIn(_NETWORK_HOLDER, up_arguments[0])

    def test_the_box_does_not_start_when_the_egress_limits_cannot_be_loaded(self):
        run = _fake_subprocess_run_for_start(running_services={_NETWORK_HOLDER, _APP_GATEWAY_PROXY})
        restrict_box_egress = mock.Mock(side_effect=CommandError("nft failed"))
        with self.assertRaisesRegex(CommandError, "^nft failed$"):
            self.start(
                credential_proxy_config=None, run=run, restrict_box_egress=restrict_box_egress
            )
        self.assert_only_the_services_before_the_box_started(run)

    def test_the_box_does_not_start_when_the_rules_of_the_proxy_of_the_app_gateway_cannot_be_loaded(
        self,
    ):
        run = _fake_subprocess_run_for_start(running_services={_NETWORK_HOLDER, _APP_GATEWAY_PROXY})
        restrict_box_egress = mock.Mock()
        with self.assertRaisesRegex(CommandError, "^nft failed$"):
            self.start(
                credential_proxy_config=None,
                run=run,
                restrict_box_egress=restrict_box_egress,
                load_app_gateway_proxy_rules=mock.Mock(side_effect=CommandError("nft failed")),
            )
        self.assert_only_the_services_before_the_box_started(run)

    def test_the_box_does_not_start_when_a_service_before_it_does_not_run(self):
        cases = {
            "the network holder": {_APP_GATEWAY_PROXY, _CREDENTIAL_PROXY},
            "the proxy of the app gateway": {_NETWORK_HOLDER, _CREDENTIAL_PROXY},
            "the credential proxy": {_NETWORK_HOLDER, _APP_GATEWAY_PROXY},
        }
        for description, running_services in cases.items():
            run = _fake_subprocess_run_for_start(running_services=running_services)
            restrict_box_egress = mock.Mock()
            with (
                self.subTest(description),
                self.assertRaisesRegex(CommandError, f"^{description} does not run$"),
            ):
                self.start(
                    credential_proxy_config="server {}",
                    run=run,
                    restrict_box_egress=restrict_box_egress,
                )
            restrict_box_egress.assert_not_called()
            self.assert_only_the_services_before_the_box_started(run)


class BoxTest(WorkspaceTestCase):
    def test_the_box_runs_when_compose_lists_its_running_container(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="box-id\n")) as run:
            self.assertTrue(
                project_containers.is_box_running(self.ws, docker_client=TEST_DOCKER_CLIENT)
            )
        self.assertEqual(
            _compose_arguments(run), [["ps", "-q", "--status", "running", "reserved_box"]]
        )

    def test_the_box_does_not_run_when_compose_lists_no_running_container(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="\n")):
            self.assertFalse(
                project_containers.is_box_running(self.ws, docker_client=TEST_DOCKER_CLIENT)
            )

    def test_returns_the_id_of_the_running_box(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="box-id\n")) as run:
            self.assertEqual(
                project_containers.require_box_id(self.ws, docker_client=TEST_DOCKER_CLIENT),
                "box-id",
            )
        self.assertEqual(
            _compose_arguments(run), [["ps", "-q", "--status", "running", "reserved_box"]]
        )

    def test_reports_a_box_that_does_not_run(self):
        with (
            mock.patch("subprocess.run", return_value=completed(stdout="\n")),
            self.assertRaisesRegex(CommandError, "^the box does not run$"),
        ):
            project_containers.require_box_id(self.ws, docker_client=TEST_DOCKER_CLIENT)

    def test_returns_what_the_box_has_printed(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="box failed\n")) as run:
            self.assertEqual(
                project_containers.read_box_log(self.ws, docker_client=TEST_DOCKER_CLIENT),
                "box failed\n",
            )
        self.assertEqual(_compose_arguments(run), [["logs", "--no-color", "reserved_box"]])

    def test_runs_a_command_in_the_box_without_showing_its_output(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="output\n")) as run:
            project_containers.run_in_box(
                self.ws,
                ["bash", "stop.sh"],
                docker_client=TEST_DOCKER_CLIENT,
                timeout_in_seconds=120,
            )
        self.assertEqual(
            _compose_arguments(run), [["exec", "-T", "reserved_box", "bash", "stop.sh"]]
        )
        self.assertEqual(run.call_args.kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.PIPE)
        self.assertEqual(run.call_args.kwargs["timeout"], 120)

    def test_reports_a_command_in_the_box_that_fails(self):
        with (
            mock.patch("subprocess.run", return_value=completed(returncode=3)),
            self.assertRaisesRegex(CommandError, "failed with status 3"),
        ):
            project_containers.run_in_box(
                self.ws,
                ["bash", "stop.sh"],
                docker_client=TEST_DOCKER_CLIENT,
                timeout_in_seconds=120,
            )


class AppGatewayProxyAddressTest(WorkspaceTestCase):
    def test_returns_the_address_of_the_running_proxy_of_the_app_gateway(self):
        networks = {"normalbox-my-ws_default": {"IPAddress": "172.18.0.4", "Gateway": "172.18.0.1"}}
        run = _fake_subprocess_run(
            running_services={_APP_GATEWAY_PROXY},
            networks_by_container={f"{_APP_GATEWAY_PROXY}-id": networks},
        )
        with mock.patch("subprocess.run", run):
            self.assertEqual(
                project_containers.inspect_app_gateway_proxy_ip_address(
                    self.ws, docker_client=TEST_DOCKER_CLIENT
                ),
                ipaddress.IPv4Address("172.18.0.4"),
            )
        ps_call, inspect_call = run.call_args_list
        self.assertEqual(
            ps_call.args[0][_COMPOSE_PREFIX_LENGTH:],
            ["ps", "-q", "--status", "running", _APP_GATEWAY_PROXY],
        )
        self.assertEqual(
            inspect_call.args[0],
            [
                "docker",
                "inspect",
                "--format",
                "{{json .NetworkSettings.Networks}}",
                "--",
                f"{_APP_GATEWAY_PROXY}-id",
            ],
        )

    def test_reports_a_proxy_of_the_app_gateway_that_does_not_run(self):
        with (
            mock.patch("subprocess.run", _fake_subprocess_run()),
            self.assertRaisesRegex(CommandError, "^the proxy of the app gateway does not run$"),
        ):
            project_containers.inspect_app_gateway_proxy_ip_address(
                self.ws, docker_client=TEST_DOCKER_CLIENT
            )

    def test_reports_a_container_without_1_address(self):
        cases = {
            "no network": {},
            "2 networks": {"a": {"IPAddress": "172.18.0.2"}, "b": {"IPAddress": "172.19.0.2"}},
            "no address": {"a": {"IPAddress": ""}},
            "no address field": {"a": {}},
            "an IPv6 address": {"a": {"IPAddress": "fd00::2"}},
        }
        for label, networks in cases.items():
            run = _fake_subprocess_run(
                running_services={_APP_GATEWAY_PROXY},
                networks_by_container={f"{_APP_GATEWAY_PROXY}-id": networks},
            )
            with (
                self.subTest(label),
                mock.patch("subprocess.run", run),
                self.assertRaisesRegex(
                    CommandError,
                    f"^Docker did not give 1 address of the container {_APP_GATEWAY_PROXY}-id: ",
                ),
            ):
                project_containers.inspect_app_gateway_proxy_ip_address(
                    self.ws, docker_client=TEST_DOCKER_CLIENT
                )


class HasContainersTest(WorkspaceTestCase):
    def test_a_project_with_a_stopped_container_has_containers(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="id\n")) as run:
            self.assertTrue(
                project_containers.has_containers(self.ws, docker_client=TEST_DOCKER_CLIENT)
            )
        self.assertEqual(_compose_arguments(run), [["ps", "-a", "-q"]])

    def test_compose_lists_the_containers_of_the_project_from_the_root_directory(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="id\n")) as run:
            project_containers.has_containers(self.ws, docker_client=TEST_DOCKER_CLIENT)
        self.assertEqual(
            run.call_args.args[0][:_COMPOSE_PREFIX_LENGTH],
            ["docker", "compose", "-p", "normalbox-my-ws"],
        )
        self.assertEqual(run.call_args.kwargs["cwd"], "/")

    def test_a_project_that_compose_lists_no_container_of_has_no_containers(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="\n")):
            self.assertFalse(
                project_containers.has_containers(self.ws, docker_client=TEST_DOCKER_CLIENT)
            )


class HasContainersOrNetworksTest(WorkspaceTestCase):
    def has_containers_or_networks(self):
        return project_containers._has_containers_or_networks(
            self.ws, docker_client=TEST_DOCKER_CLIENT
        )

    def test_a_project_without_containers_and_networks_is_found_empty(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="\n")) as run:
            self.assertFalse(self.has_containers_or_networks())
        label_filter = ["--filter", "label=com.docker.compose.project=normalbox-my-ws"]
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [
                ["docker", "ps", "-a", "-q", *label_filter],
                ["docker", "network", "ls", "-q", *label_filter],
            ],
        )
        self.assertEqual({call.kwargs["timeout"] for call in run.call_args_list}, {30})

    def test_a_container_of_the_project_is_found(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="c1\n")) as run:
            self.assertTrue(self.has_containers_or_networks())
        self.assertEqual(run.call_count, 1)

    def test_a_network_of_the_project_without_containers_is_found(self):
        results = [completed(stdout=""), completed(stdout="n1\n")]
        with mock.patch("subprocess.run", side_effect=results):
            self.assertTrue(self.has_containers_or_networks())

    def test_a_failed_listing_of_the_containers_raises(self):
        with (
            mock.patch("subprocess.run", return_value=completed(returncode=1, stderr="no daemon")),
            self.assertRaisesRegex(CommandError, "no daemon"),
        ):
            self.has_containers_or_networks()


class RemoveTest(WorkspaceTestCase):
    def setUp(self):
        super().setUp()
        self.project_has_containers_or_networks = self.enterContext(
            mock.patch.object(project_containers, "_has_containers_or_networks", return_value=True)
        )
        self.run = self.enterContext(mock.patch("subprocess.run", return_value=completed()))

    def test_runs_down_with_the_given_limit(self):
        project_containers.remove(self.ws, docker_client=TEST_DOCKER_CLIENT, timeout_in_seconds=300)
        self.assertEqual(_compose_arguments(self.run), [["down", "--remove-orphans"]])
        self.assertEqual(self.run.call_args.kwargs["timeout"], 300)

    def test_compose_removes_the_containers_of_the_project_from_the_root_directory(self):
        project_containers.remove(self.ws, docker_client=TEST_DOCKER_CLIENT, timeout_in_seconds=300)
        self.assertEqual(
            self.run.call_args.args[0][:_COMPOSE_PREFIX_LENGTH],
            ["docker", "compose", "-p", "normalbox-my-ws"],
        )
        self.assertEqual(self.run.call_args.kwargs["cwd"], "/")

    def test_does_not_run_down_for_a_project_without_containers_or_networks(self):
        self.project_has_containers_or_networks.return_value = False
        project_containers.remove(self.ws, docker_client=TEST_DOCKER_CLIENT, timeout_in_seconds=300)
        self.run.assert_not_called()
        self.project_has_containers_or_networks.assert_called_once_with(
            self.ws, docker_client=TEST_DOCKER_CLIENT
        )

    def test_runs_down_when_the_containers_and_networks_cannot_be_listed(self):
        self.project_has_containers_or_networks.side_effect = CommandError("cannot connect")
        project_containers.remove(self.ws, docker_client=TEST_DOCKER_CLIENT, timeout_in_seconds=300)
        self.assertEqual(_compose_arguments(self.run), [["down", "--remove-orphans"]])
        self.assertEqual(self.stderr.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
