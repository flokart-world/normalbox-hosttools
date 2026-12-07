import errno
import os
import socket
import subprocess
import threading
import time
import unittest
from unittest import mock

from normalbox import forward, sidecar_image
from normalbox.errors import CommandError
from normalbox.forward import Forward, ForwardChange, ForwardRegistry
from tests.connections import (
    RECEIVE_SIZE,
    WAIT_IN_SECONDS,
    assert_port_in_use,
    free_port,
    free_ports,
    open_connection,
    receive_all,
)

_PROJECT = "normalbox-test"
_IMAGE = "sha256:" + "0" * 64
_BOX_ID = "box-id"
_FAKE_SIDECAR_LIFETIME_IN_SECONDS = 60
_DOCKER_TIMEOUT_IN_SECONDS = 30
_REQUEST_RETRY_INTERVAL_IN_SECONDS = 0.1


class ComputeBoxPortsAfterTest(unittest.TestCase):
    def compute(self, current, **change):
        return forward.compute_box_ports_after(current=current, change=ForwardChange(**change))

    def test_creates_a_forward(self):
        self.assertEqual(
            self.compute(
                {8080: 3000}, forwards_to_create=(Forward(host_port=9090, box_port=4000),)
            ),
            {8080: 3000, 9090: 4000},
        )

    def test_a_create_of_an_existing_forward_changes_nothing(self):
        self.assertEqual(
            self.compute(
                {8080: 3000}, forwards_to_create=(Forward(host_port=8080, box_port=3000),)
            ),
            {8080: 3000},
        )

    def test_refuses_a_create_on_a_host_port_of_another_forward(self):
        with self.assertRaisesRegex(
            CommandError, r"port 8080 on the host is used by the forward 127\.0\.0\.1:8080 -> 3000"
        ):
            self.compute({8080: 3000}, forwards_to_create=(Forward(host_port=8080, box_port=4000),))

    def test_refuses_2_creates_on_1_host_port(self):
        with self.assertRaisesRegex(CommandError, "port 8080 on the host is used"):
            self.compute(
                {},
                forwards_to_create=(
                    Forward(host_port=8080, box_port=3000),
                    Forward(host_port=8080, box_port=4000),
                ),
            )

    def test_deletes_before_it_creates(self):
        self.assertEqual(
            self.compute(
                {8080: 3000},
                host_ports_to_delete=(8080,),
                forwards_to_create=(Forward(host_port=8080, box_port=4000),),
            ),
            {8080: 4000},
        )

    def test_refuses_a_delete_without_a_forward(self):
        with self.assertRaisesRegex(CommandError, "no forward uses port 9090 on the host"):
            self.compute({8080: 3000}, host_ports_to_delete=(9090,))

    def test_refuses_a_second_delete_of_the_same_port(self):
        with self.assertRaisesRegex(CommandError, "no forward uses port 8080 on the host"):
            self.compute({8080: 3000}, host_ports_to_delete=(8080, 8080))

    def test_deletes_all_before_the_deletes(self):
        with self.assertRaisesRegex(CommandError, "no forward uses port 8080 on the host"):
            self.compute({8080: 3000}, delete_all=True, host_ports_to_delete=(8080,))

    def test_deletes_all_before_it_creates(self):
        self.assertEqual(
            self.compute(
                {8080: 3000, 9090: 4000},
                delete_all=True,
                forwards_to_create=(Forward(host_port=9090, box_port=4000),),
            ),
            {9090: 4000},
        )

    def test_refuses_a_port_out_of_range(self):
        for change in (
            {"host_ports_to_delete": (0,)},
            {"forwards_to_create": (Forward(host_port=0, box_port=3000),)},
            {"forwards_to_create": (Forward(host_port=8080, box_port=65536),)},
        ):
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(CommandError, "is not in the range from 1 to 65535"),
            ):
                self.compute({}, **change)

    def test_formats_a_forward_with_the_host_port_first(self):
        self.assertEqual(str(Forward(host_port=8080, box_port=3000)), "127.0.0.1:8080 -> 3000")


class ForwardRegistryTest(unittest.TestCase):
    """Runs the registry with a local command in place of each Docker command."""

    def setUp(self):
        self.warnings = []
        self.started_sidecars = []
        self.removed_sidecars = []
        self.start_errors = {}
        self.remove_error = None
        self.image_request_count = 0
        self.box_request_count = 0
        self.enterContext(mock.patch.object(forward, "_start_sidecar", self.start_sidecar))
        self.enterContext(
            mock.patch.object(forward.sidecar_containers, "remove_sidecars", self.remove_sidecars)
        )
        # The command answers with the sidecar and the box port, and keeps
        # the connection open until its end.
        self.enterContext(
            mock.patch.object(
                forward,
                "_build_exec_command",
                lambda *, sidecar_id, box_port: [
                    "sh",
                    "-c",
                    f"echo {sidecar_id} {box_port}; exec sleep {_FAKE_SIDECAR_LIFETIME_IN_SECONDS}",
                ],
            )
        )
        self.use_registry(find_box_id=self.find_box_id, provide_image=self.provide_image)

    def use_registry(self, *, find_box_id, provide_image):
        """Replaces the registry of the test with a registry that uses the callables."""
        self.registry = ForwardRegistry(
            project=_PROJECT,
            find_box_id=find_box_id,
            provide_image=provide_image,
            warn=self.warnings.append,
        )
        self.addCleanup(self.registry.close)

    def find_box_id(self):
        self.box_request_count += 1
        return _BOX_ID

    def provide_image(self):
        self.image_request_count += 1
        return _IMAGE

    def start_sidecar(self, *, box_id, project, image):
        self.assertEqual((box_id, project, image), (_BOX_ID, _PROJECT, _IMAGE))
        sidecar_id = f"sidecar-{len(self.started_sidecars) + 1}"
        if sidecar_id in self.start_errors:
            raise self.start_errors[sidecar_id]
        self.started_sidecars.append(sidecar_id)
        return sidecar_id

    def remove_sidecars(self, sidecar_ids, *, timeout_in_seconds):
        if self.remove_error is not None and sidecar_ids:
            raise self.remove_error
        self.removed_sidecars.extend(sidecar_ids)

    def create(self, *forwards):
        self.registry.apply(ForwardChange(forwards_to_create=forwards))

    def answer(self, connection):
        return connection.recv(RECEIVE_SIZE)

    def assert_kept_forward_serves(self, port):
        """Asserts that the first forward, on `port`, still serves after a change failed."""
        self.assertEqual(self.answer(open_connection(test=self, port=port)), b"sidecar-1 3000\n")

    def assert_port_is_free(self, port):
        with socket.create_server(("127.0.0.1", port)):
            pass

    def test_relays_a_connection_through_the_sidecar_of_the_forward(self):
        host_port = free_port()
        self.create(Forward(host_port=host_port, box_port=3000))
        self.assertEqual(self.registry.snapshot(), (Forward(host_port=host_port, box_port=3000),))
        self.assertEqual(
            self.answer(open_connection(test=self, port=host_port)), b"sidecar-1 3000\n"
        )
        self.assertEqual(self.warnings, [])

    def test_lists_the_forwards_in_the_order_of_the_host_ports(self):
        low, high = sorted(free_ports(2))
        forwards = (Forward(host_port=low, box_port=4000), Forward(host_port=high, box_port=3000))
        created = self.registry.apply(ForwardChange(forwards_to_create=tuple(reversed(forwards))))
        self.assertEqual(created, forwards)
        self.assertEqual(self.registry.snapshot(), forwards)

    def test_a_change_returns_the_forwards_after_it(self):
        low, high = sorted(free_ports(2))
        self.create(Forward(host_port=low, box_port=4000), Forward(host_port=high, box_port=3000))
        self.assertEqual(
            self.registry.apply(ForwardChange(host_ports_to_delete=(low,))),
            (Forward(host_port=high, box_port=3000),),
        )

    def test_a_snapshot_does_not_wait_for_a_change_that_runs(self):
        kept_port, new_port = free_ports(2)
        box_requested = threading.Event()
        box_released = threading.Event()
        self.addCleanup(box_released.set)

        def find_box_id():
            # The change after the first one waits in its preparation.
            if self.started_sidecars:
                box_requested.set()
                box_released.wait(WAIT_IN_SECONDS)
            return _BOX_ID

        self.use_registry(find_box_id=find_box_id, provide_image=self.provide_image)
        kept = Forward(host_port=kept_port, box_port=3000)
        new = Forward(host_port=new_port, box_port=4000)
        self.create(kept)
        change = threading.Thread(target=self.create, args=(new,))
        change.start()
        self.assertTrue(box_requested.wait(WAIT_IN_SECONDS))
        self.assertEqual(self.registry.snapshot(), (kept,))
        box_released.set()
        change.join(WAIT_IN_SECONDS)
        self.assertEqual(self.registry.snapshot(), tuple(sorted([kept, new])))

    def test_a_change_without_a_create_needs_no_image_and_no_box(self):
        host_port = free_port()
        self.create(Forward(host_port=host_port, box_port=3000))
        counts_after_the_create = (self.image_request_count, self.box_request_count)
        self.registry.apply(ForwardChange(host_ports_to_delete=(host_port,)))
        self.registry.apply(ForwardChange(delete_all=True))
        self.assertEqual(
            (self.image_request_count, self.box_request_count), counts_after_the_create
        )

    def test_a_create_of_an_existing_forward_starts_nothing(self):
        host_port = free_port()
        self.create(Forward(host_port=host_port, box_port=3000))
        self.create(Forward(host_port=host_port, box_port=3000))
        self.assertEqual(self.started_sidecars, ["sidecar-1"])
        self.assertEqual((self.image_request_count, self.box_request_count), (1, 1))

    def test_a_change_that_is_not_valid_builds_no_image(self):
        host_port = free_port()
        self.create(Forward(host_port=host_port, box_port=3000))
        with self.assertRaisesRegex(CommandError, "is used by the forward"):
            self.create(Forward(host_port=host_port, box_port=4000))
        self.assertEqual(self.image_request_count, 1)

    def test_a_delete_ends_the_connections_and_frees_the_port(self):
        host_port = free_port()
        self.create(Forward(host_port=host_port, box_port=3000))
        connection = open_connection(test=self, port=host_port)
        self.assertEqual(self.answer(connection), b"sidecar-1 3000\n")
        self.registry.apply(ForwardChange(host_ports_to_delete=(host_port,)))
        self.assertEqual(receive_all(connection), b"")
        self.assertEqual(self.removed_sidecars, ["sidecar-1"])
        self.assertEqual(self.registry.snapshot(), ())
        self.assert_port_is_free(host_port)

    def test_a_new_forward_takes_the_port_of_a_deleted_forward(self):
        host_port = free_port()
        self.create(Forward(host_port=host_port, box_port=3000))
        old_connection = open_connection(test=self, port=host_port)
        self.assertEqual(self.answer(old_connection), b"sidecar-1 3000\n")
        self.registry.apply(
            ForwardChange(
                host_ports_to_delete=(host_port,),
                forwards_to_create=(Forward(host_port=host_port, box_port=4000),),
            )
        )
        self.assertEqual(receive_all(old_connection), b"")
        self.assertEqual(
            self.answer(open_connection(test=self, port=host_port)), b"sidecar-2 4000\n"
        )
        self.assertEqual(self.removed_sidecars, ["sidecar-1"])
        self.assertEqual(self.registry.snapshot(), (Forward(host_port=host_port, box_port=4000),))

    def test_a_forward_that_is_deleted_and_created_again_keeps_its_connections(self):
        host_port = free_port()
        self.create(Forward(host_port=host_port, box_port=3000))
        connection = open_connection(test=self, port=host_port)
        self.assertEqual(self.answer(connection), b"sidecar-1 3000\n")
        self.registry.apply(
            ForwardChange(
                host_ports_to_delete=(host_port,),
                forwards_to_create=(Forward(host_port=host_port, box_port=3000),),
            )
        )
        connection.setblocking(False)
        with self.assertRaises(BlockingIOError):
            connection.recv(RECEIVE_SIZE)
        self.assertEqual(self.started_sidecars, ["sidecar-1"])
        self.assertEqual(self.removed_sidecars, [])

    def test_close_does_not_wait_for_the_build_of_the_image(self):
        build_started = threading.Event()
        build_may_end = threading.Event()

        def build_slowly():
            build_started.set()
            self.assertTrue(build_may_end.wait(WAIT_IN_SECONDS))
            return _IMAGE

        self.use_registry(find_box_id=self.find_box_id, provide_image=build_slowly)
        errors = []

        def create():
            try:
                self.create(Forward(host_port=free_port(), box_port=3000))
            except CommandError as create_error:
                errors.append(str(create_error))

        creator = threading.Thread(target=create)
        creator.start()
        self.assertTrue(build_started.wait(WAIT_IN_SECONDS))
        closer = threading.Thread(target=self.registry.close)
        closer.start()
        closer.join(WAIT_IN_SECONDS)
        self.assertFalse(closer.is_alive())
        build_may_end.set()
        creator.join(WAIT_IN_SECONDS)
        self.assertEqual(errors, ["the forwards are closed, because the workspace is stopping"])
        self.assertEqual(self.started_sidecars, [])

    def test_a_create_that_another_change_made_during_the_build_starts_nothing(self):
        forward_to_create = Forward(host_port=free_port(), box_port=3000)
        other_change_ran = False

        def build_while_another_change_creates():
            nonlocal other_change_ran
            # The other change runs while the first change waits for the
            # build, and it needs the image too.
            if not other_change_ran:
                other_change_ran = True
                self.create(forward_to_create)
            return self.provide_image()

        self.use_registry(
            find_box_id=self.find_box_id, provide_image=build_while_another_change_creates
        )
        self.create(forward_to_create)
        self.assertEqual(self.registry.snapshot(), (forward_to_create,))
        self.assertEqual(self.started_sidecars, ["sidecar-1"])
        self.assertEqual(self.box_request_count, 1)

    def stop_relay(self, host_port):
        """Stops the relay of the forward on `host_port` with an error of the accept."""
        relay = self.registry._forwards[host_port].relay
        not_permitted = OSError(errno.EPERM, "Operation not permitted")
        with mock.patch.object(socket.socket, "accept", side_effect=not_permitted):
            # The relay accepts when a client waits.
            open_connection(test=self, port=host_port)
            self.assertTrue(relay.wait_until_stopped(WAIT_IN_SECONDS))

    def test_a_create_remakes_a_forward_whose_relay_has_stopped(self):
        host_port = free_port()
        self.create(Forward(host_port=host_port, box_port=3000))
        self.stop_relay(host_port)
        assert_port_in_use(test=self, port=host_port)
        self.assertEqual(self.registry.snapshot(), (Forward(host_port=host_port, box_port=3000),))
        self.create(Forward(host_port=host_port, box_port=3000))
        self.assertEqual(self.started_sidecars, ["sidecar-1", "sidecar-2"])
        self.assertEqual(self.removed_sidecars, ["sidecar-1"])
        self.assertEqual(self.registry.snapshot(), (Forward(host_port=host_port, box_port=3000),))
        self.assertEqual(
            self.answer(open_connection(test=self, port=host_port)), b"sidecar-2 3000\n"
        )
        self.assertEqual(
            self.warnings,
            [
                f"the forward 127.0.0.1:{host_port} -> 3000 stopped:"
                " [Errno 1] Operation not permitted"
            ],
        )

    def test_a_delete_and_a_create_remake_a_forward_whose_relay_has_stopped(self):
        host_port = free_port()
        self.create(Forward(host_port=host_port, box_port=3000))
        self.stop_relay(host_port)
        self.registry.apply(
            ForwardChange(
                host_ports_to_delete=(host_port,),
                forwards_to_create=(Forward(host_port=host_port, box_port=3000),),
            )
        )
        self.assertEqual(self.started_sidecars, ["sidecar-1", "sidecar-2"])
        self.assertEqual(self.removed_sidecars, ["sidecar-1"])
        self.assertEqual(
            self.answer(open_connection(test=self, port=host_port)), b"sidecar-2 3000\n"
        )

    def test_a_port_in_use_changes_nothing(self):
        kept_port, free, used = free_ports(3)
        self.create(Forward(host_port=kept_port, box_port=3000))
        with (
            socket.create_server(("127.0.0.1", used)),
            self.assertRaises(CommandError) as raised,
        ):
            self.registry.apply(
                ForwardChange(
                    host_ports_to_delete=(kept_port,),
                    forwards_to_create=(
                        Forward(host_port=free, box_port=4000),
                        Forward(host_port=used, box_port=5000),
                    ),
                )
            )
        self.assertRegex(str(raised.exception), f"cannot listen on 127.0.0.1:{used}: ")
        self.assertEqual(self.registry.snapshot(), (Forward(host_port=kept_port, box_port=3000),))
        # The ports are bound before any sidecar starts.
        self.assertEqual(self.started_sidecars, ["sidecar-1"])
        self.assert_port_is_free(free)
        self.assert_kept_forward_serves(kept_port)

    def test_a_sidecar_that_cannot_start_changes_nothing(self):
        kept_port, first, second = free_ports(3)
        self.create(Forward(host_port=kept_port, box_port=3000))
        self.start_errors["sidecar-3"] = CommandError("docker run failed")
        with self.assertRaisesRegex(CommandError, "docker run failed"):
            self.registry.apply(
                ForwardChange(
                    host_ports_to_delete=(kept_port,),
                    forwards_to_create=(
                        Forward(host_port=kept_port, box_port=4000),
                        Forward(host_port=first, box_port=5000),
                        Forward(host_port=second, box_port=6000),
                    ),
                )
            )
        self.assertEqual(self.registry.snapshot(), (Forward(host_port=kept_port, box_port=3000),))
        self.assertEqual(self.removed_sidecars, ["sidecar-2"])
        self.assert_port_is_free(first)
        self.assert_port_is_free(second)
        self.assert_kept_forward_serves(kept_port)

    def test_a_box_that_does_not_run_changes_nothing(self):
        host_port = free_port()
        self.use_registry(
            find_box_id=mock.Mock(side_effect=CommandError("the box does not run")),
            provide_image=self.provide_image,
        )
        with self.assertRaisesRegex(CommandError, "the box does not run"):
            self.create(Forward(host_port=host_port, box_port=3000))
        self.assertEqual(self.registry.snapshot(), ())
        self.assert_port_is_free(host_port)

    def test_warns_when_the_sidecar_of_a_deleted_forward_cannot_be_removed(self):
        host_port = free_port()
        self.create(Forward(host_port=host_port, box_port=3000))
        self.remove_error = CommandError("docker rm failed")
        self.registry.apply(ForwardChange(host_ports_to_delete=(host_port,)))
        self.assertEqual(self.registry.snapshot(), ())
        self.assertEqual(
            self.warnings, ["cannot remove the sidecars of the deleted forwards: docker rm failed"]
        )
        self.assert_port_is_free(host_port)

    def test_close_ends_the_forwards_and_refuses_a_later_change(self):
        host_port = free_port()
        self.create(Forward(host_port=host_port, box_port=3000))
        connection = open_connection(test=self, port=host_port)
        self.assertEqual(self.answer(connection), b"sidecar-1 3000\n")
        self.registry.close()
        self.assertEqual(self.registry.snapshot(), ())
        self.assertEqual(receive_all(connection), b"")
        self.assertEqual(self.removed_sidecars, ["sidecar-1"])
        self.assert_port_is_free(host_port)
        with self.assertRaisesRegex(CommandError, "the workspace is stopping"):
            self.create(Forward(host_port=host_port, box_port=3000))

    def test_warns_when_the_sidecar_of_a_failed_forward_cannot_be_removed(self):
        first, second = free_ports(2)
        self.start_errors["sidecar-2"] = CommandError("docker run failed")
        self.remove_error = CommandError("docker rm failed")
        with self.assertRaisesRegex(CommandError, "docker run failed"):
            self.create(
                Forward(host_port=first, box_port=3000), Forward(host_port=second, box_port=4000)
            )
        self.assertEqual(
            self.warnings, ["cannot remove the sidecars of the failed forwards: docker rm failed"]
        )
        self.assert_port_is_free(first)
        self.assert_port_is_free(second)

    def test_close_raises_when_a_sidecar_cannot_be_removed(self):
        host_port = free_port()
        self.create(Forward(host_port=host_port, box_port=3000))
        self.remove_error = CommandError("docker rm failed")
        with self.assertRaisesRegex(CommandError, "docker rm failed"):
            self.registry.close()
        self.assert_port_is_free(host_port)


class CommandsTest(unittest.TestCase):
    def test_starts_an_idle_sidecar_in_the_network_of_the_box(self):
        with mock.patch.object(forward, "capture_checked", return_value="sidecar-id\n") as capture:
            sidecar_id = forward._start_sidecar(box_id=_BOX_ID, project=_PROJECT, image=_IMAGE)
        self.assertEqual(sidecar_id, "sidecar-id")
        command = capture.call_args.args[0]
        self.assertEqual(command[:3], ["docker", "run", "-d"])
        start = command.index("--network")
        self.assertEqual(command[start : start + 2], ["--network", f"container:{_BOX_ID}"])
        label = command.index("--label")
        self.assertEqual(
            command[label : label + 2], ["--label", f"world.flokart.normalbox.project={_PROJECT}"]
        )
        self.assertEqual(command[command.index(_IMAGE) + 1 :], ["sleep", "inf"])

    def test_connects_through_the_sidecar(self):
        self.assertEqual(
            forward._build_exec_command(sidecar_id="sidecar-id", box_port=3000),
            [
                "docker",
                "exec",
                "-i",
                "--user",
                "65534:65534",
                "sidecar-id",
                "ncat",
                "127.0.0.1",
                "3000",
            ],
        )


def _run_docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=True).stdout


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to run the sidecars with Docker",
)
class ForwardOnDockerTest(unittest.TestCase):
    """Runs the real sidecars against a program in a container that represents the box."""

    @classmethod
    def setUpClass(cls):
        cls.image_id = sidecar_image.build(no_cache=False)

    def setUp(self):
        self.box_port = 3000
        self.project = f"normalbox-test-{os.getpid()}"
        # nc reads each connection to its end, and then answers and closes it.
        self.box_id = _run_docker(
            "run",
            "-d",
            "--rm",
            "alpine:3",
            "sh",
            "-c",
            f"while true; do nc -l -s 127.0.0.1 -p {self.box_port}"
            " -e sh -c 'cat >/dev/null; echo got-eof'; done",
        ).strip()
        self.addCleanup(_run_docker, "rm", "-f", self.box_id)
        self.warnings = []
        self.registry = ForwardRegistry(
            project=self.project,
            find_box_id=lambda: self.box_id,
            provide_image=lambda: self.image_id,
            warn=self.warnings.append,
        )
        self.addCleanup(self.registry.close)

    def sidecar_ids(self):
        return forward.sidecar_containers.find_sidecars(
            project=self.project, timeout_in_seconds=_DOCKER_TIMEOUT_IN_SECONDS
        )

    def request(self, host_port):
        """Sends a request and its end, and returns the answer."""
        deadline = time.monotonic() + WAIT_IN_SECONDS
        while True:
            connection = open_connection(test=self, port=host_port)
            connection.sendall(b"request")
            connection.shutdown(socket.SHUT_WR)
            answer = receive_all(connection)
            # The box can answer nothing before nc listens.
            if answer or time.monotonic() > deadline:
                return answer
            time.sleep(_REQUEST_RETRY_INTERVAL_IN_SECONDS)

    def test_passes_the_end_of_the_request_to_the_box(self):
        host_port = free_port()
        self.registry.apply(
            ForwardChange(
                forwards_to_create=(Forward(host_port=host_port, box_port=self.box_port),)
            )
        )
        self.assertEqual(self.request(host_port), b"got-eof\n")
        self.assertEqual(len(self.sidecar_ids()), 1)

    def test_a_delete_removes_the_sidecar(self):
        host_port = free_port()
        self.registry.apply(
            ForwardChange(
                forwards_to_create=(Forward(host_port=host_port, box_port=self.box_port),)
            )
        )
        self.registry.apply(ForwardChange(host_ports_to_delete=(host_port,)))
        self.assertEqual(self.sidecar_ids(), [])
        with self.assertRaises(OSError) as raised:
            socket.create_connection(("127.0.0.1", host_port), timeout=WAIT_IN_SECONDS)
        self.assertEqual(raised.exception.errno, errno.ECONNREFUSED)
        self.assertEqual(self.warnings, [])


if __name__ == "__main__":
    unittest.main()
