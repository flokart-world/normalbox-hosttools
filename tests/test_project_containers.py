import ipaddress
import json
import subprocess
import unittest
from pathlib import Path
from types import MappingProxyType
from unittest import mock

from normalbox import project_containers
from normalbox.errors import CommandError
from tests.process_results import completed
from tests.workspace_case import WorkspaceTestCase

_EGRESS_IMAGE_ID = "sha256:" + "e" * 64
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


class StartTest(WorkspaceTestCase):
    def start(self, *, credential_proxy_config, run, restrict_box_egress, writable_bind_sources=()):
        with (
            mock.patch.object(
                project_containers, "write_plan", return_value=Path("/run/compose.json")
            ),
            mock.patch("subprocess.run", run),
            mock.patch.object(project_containers.box_egress, "restrict", restrict_box_egress),
        ):
            project_containers.start(
                self.ws,
                plan=mock.Mock(
                    credential_proxy_config=credential_proxy_config,
                    writable_bind_sources=writable_bind_sources,
                ),
                egress_image_id=_EGRESS_IMAGE_ID,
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

    def test_the_box_starts_after_the_egress_limits_are_in_its_network_namespace(self):
        run = _fake_subprocess_run(running_services={"reserved_network-holder"})
        command_counts_at_the_limits = []
        restrict_box_egress = mock.Mock(
            side_effect=lambda **kwargs: command_counts_at_the_limits.append(run.call_count)
        )
        self.start(credential_proxy_config=None, run=run, restrict_box_egress=restrict_box_egress)
        up_arguments = ["-f", "/run/compose.json", "up", "-d", "--remove-orphans"]
        self.assertEqual(
            _compose_arguments(run),
            [
                [*up_arguments, "reserved_network-holder"],
                ["ps", "-q", "--status", "running", "reserved_network-holder"],
                up_arguments,
            ],
        )
        self.assertEqual(command_counts_at_the_limits, [2])
        restrict_box_egress.assert_called_once_with(
            container="reserved_network-holder-id",
            image=_EGRESS_IMAGE_ID,
            allowed_addresses=[],
            timeout_in_seconds=30,
        )

    def test_the_egress_limits_allow_the_address_of_the_credential_proxy(self):
        networks = {"normalbox-my-ws_default": {"IPAddress": "172.18.0.3"}}
        run = _fake_subprocess_run(
            running_services={"reserved_network-holder", "reserved_credential-proxy"},
            networks_by_container={"reserved_credential-proxy-id": networks},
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
                "reserved_network-holder",
                "reserved_credential-proxy",
            ],
        )
        self.assertEqual(
            restrict_box_egress.call_args.kwargs["allowed_addresses"],
            [ipaddress.ip_address("172.18.0.3")],
        )

    def test_the_box_does_not_start_when_the_egress_limits_cannot_be_loaded(self):
        run = _fake_subprocess_run(running_services={"reserved_network-holder"})
        restrict_box_egress = mock.Mock(side_effect=CommandError("nft failed"))
        with self.assertRaisesRegex(CommandError, "^nft failed$"):
            self.start(
                credential_proxy_config=None, run=run, restrict_box_egress=restrict_box_egress
            )
        self.assertEqual(run.call_count, 2)

    def test_the_box_does_not_start_when_the_network_holder_does_not_run(self):
        run = _fake_subprocess_run()
        restrict_box_egress = mock.Mock()
        with self.assertRaisesRegex(CommandError, "^the network holder does not run$"):
            self.start(
                credential_proxy_config=None, run=run, restrict_box_egress=restrict_box_egress
            )
        restrict_box_egress.assert_not_called()
        self.assertEqual(run.call_count, 2)

    def test_the_box_does_not_start_when_the_credential_proxy_does_not_run(self):
        run = _fake_subprocess_run(running_services={"reserved_network-holder"})
        restrict_box_egress = mock.Mock()
        with self.assertRaisesRegex(CommandError, "^the credential proxy does not run$"):
            self.start(
                credential_proxy_config="server {}",
                run=run,
                restrict_box_egress=restrict_box_egress,
            )
        restrict_box_egress.assert_not_called()
        self.assertEqual(run.call_count, 2)


class BoxTest(WorkspaceTestCase):
    def test_the_box_runs_when_compose_lists_its_running_container(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="box-id\n")) as run:
            self.assertTrue(project_containers.is_box_running(self.ws))
        self.assertEqual(
            _compose_arguments(run), [["ps", "-q", "--status", "running", "reserved_box"]]
        )

    def test_the_box_does_not_run_when_compose_lists_no_running_container(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="\n")):
            self.assertFalse(project_containers.is_box_running(self.ws))

    def test_returns_the_id_of_the_running_box(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="box-id\n")) as run:
            self.assertEqual(project_containers.require_box_id(self.ws), "box-id")
        self.assertEqual(
            _compose_arguments(run), [["ps", "-q", "--status", "running", "reserved_box"]]
        )

    def test_reports_a_box_that_does_not_run(self):
        with (
            mock.patch("subprocess.run", return_value=completed(stdout="\n")),
            self.assertRaisesRegex(CommandError, "^the box does not run$"),
        ):
            project_containers.require_box_id(self.ws)

    def test_returns_what_the_box_has_printed(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="box failed\n")) as run:
            self.assertEqual(project_containers.read_box_log(self.ws), "box failed\n")
        self.assertEqual(_compose_arguments(run), [["logs", "--no-color", "reserved_box"]])

    def test_runs_a_command_in_the_box_without_showing_its_output(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="output\n")) as run:
            project_containers.run_in_box(self.ws, ["bash", "stop.sh"], timeout_in_seconds=120)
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
            project_containers.run_in_box(self.ws, ["bash", "stop.sh"], timeout_in_seconds=120)


class NetworkHolderAddressTest(WorkspaceTestCase):
    def test_returns_the_address_of_the_running_network_holder(self):
        networks = {"normalbox-my-ws_default": {"IPAddress": "172.18.0.2", "Gateway": "172.18.0.1"}}
        run = _fake_subprocess_run(
            running_services={"reserved_network-holder"},
            networks_by_container={"reserved_network-holder-id": networks},
        )
        with mock.patch("subprocess.run", run):
            self.assertEqual(
                project_containers.inspect_network_holder_ip_address(self.ws),
                ipaddress.ip_address("172.18.0.2"),
            )
        ps_call, inspect_call = run.call_args_list
        self.assertEqual(
            ps_call.args[0][_COMPOSE_PREFIX_LENGTH:],
            ["ps", "-q", "--status", "running", "reserved_network-holder"],
        )
        self.assertEqual(
            inspect_call.args[0],
            [
                "docker",
                "inspect",
                "--format",
                "{{json .NetworkSettings.Networks}}",
                "--",
                "reserved_network-holder-id",
            ],
        )

    def test_reports_a_network_holder_that_does_not_run(self):
        with (
            mock.patch("subprocess.run", _fake_subprocess_run()),
            self.assertRaisesRegex(CommandError, "^the network holder does not run$"),
        ):
            project_containers.inspect_network_holder_ip_address(self.ws)

    def test_reports_a_container_without_1_address(self):
        cases = {
            "no network": {},
            "2 networks": {"a": {"IPAddress": "172.18.0.2"}, "b": {"IPAddress": "172.19.0.2"}},
            "no address": {"a": {"IPAddress": ""}},
            "no address field": {"a": {}},
        }
        for label, networks in cases.items():
            run = _fake_subprocess_run(
                running_services={"reserved_network-holder"},
                networks_by_container={"reserved_network-holder-id": networks},
            )
            with (
                self.subTest(label),
                mock.patch("subprocess.run", run),
                self.assertRaisesRegex(
                    CommandError,
                    "^Docker did not give 1 address of the container reserved_network-holder-id: ",
                ),
            ):
                project_containers.inspect_network_holder_ip_address(self.ws)


class HasContainersTest(WorkspaceTestCase):
    def test_a_project_with_a_stopped_container_has_containers(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="id\n")) as run:
            self.assertTrue(project_containers.has_containers(self.ws))
        self.assertEqual(_compose_arguments(run), [["ps", "-a", "-q"]])

    def test_a_project_that_compose_lists_no_container_of_has_no_containers(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="\n")):
            self.assertFalse(project_containers.has_containers(self.ws))


class RemoveTest(WorkspaceTestCase):
    def setUp(self):
        super().setUp()
        self.project_has_containers_or_networks = self.enterContext(
            mock.patch.object(
                project_containers,
                "compose_project_has_containers_or_networks",
                return_value=True,
            )
        )
        self.run = self.enterContext(mock.patch("subprocess.run", return_value=completed()))

    def test_runs_down_with_the_given_limit(self):
        project_containers.remove(self.ws, timeout_in_seconds=300)
        self.assertEqual(_compose_arguments(self.run), [["down", "--remove-orphans"]])
        self.assertEqual(self.run.call_args.kwargs["timeout"], 300)

    def test_does_not_run_down_for_a_project_without_containers_or_networks(self):
        self.project_has_containers_or_networks.return_value = False
        project_containers.remove(self.ws, timeout_in_seconds=300)
        self.run.assert_not_called()
        self.project_has_containers_or_networks.assert_called_once_with(
            project="normalbox-my-ws", timeout_in_seconds=30
        )

    def test_runs_down_when_the_containers_and_networks_cannot_be_listed(self):
        self.project_has_containers_or_networks.side_effect = CommandError("cannot connect")
        project_containers.remove(self.ws, timeout_in_seconds=300)
        self.assertEqual(_compose_arguments(self.run), [["down", "--remove-orphans"]])
        self.assertEqual(self.stderr.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
