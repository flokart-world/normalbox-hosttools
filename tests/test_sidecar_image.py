import threading
import unittest
from pathlib import Path
from unittest import mock

from normalbox import HOSTTOOLS_ROOT, sidecar_image
from normalbox.errors import CommandError
from tests.docker_client_fixtures import TEST_DOCKER_CLIENT
from tests.process_results import completed

_WAIT_IN_SECONDS = 10


class BuildTest(unittest.TestCase):
    def test_builds_the_image_of_the_sidecars(self):
        with mock.patch.object(sidecar_image.shared_images, "build") as build:
            image_id = sidecar_image.build(no_cache=True, docker_client=TEST_DOCKER_CLIENT)
        self.assertIs(image_id, build.return_value)
        build.assert_called_once_with(
            context=HOSTTOOLS_ROOT / "normalbox" / "sidecar_image" / "image",
            tag="normalbox-sidecar",
            no_cache=True,
            docker_client=TEST_DOCKER_CLIENT,
        )


class _ObservedLock:
    def __init__(self):
        self._lock = threading.Lock()
        self.contended = threading.Event()

    def __enter__(self):
        if not self._lock.acquire(blocking=False):
            self.contended.set()
            self._lock.acquire()
        return self

    def __exit__(self, *exc_info):
        self._lock.release()


class LazySidecarImageTest(unittest.TestCase):
    def setUp(self):
        self.results = []
        self.commands = []

    def run_build(self, command, **kwargs):
        self.commands.append(command)
        result = self.results.pop(0)
        if result.returncode == 0:
            Path(command[command.index("--iidfile") + 1]).write_text(f"sha256:{len(self.commands)}")
        return result

    def test_builds_at_the_first_call_only(self):
        self.results = [completed()]
        with mock.patch("subprocess.run", side_effect=self.run_build):
            lazy_image = sidecar_image.LazySidecarImage(
                no_cache=True, docker_client=TEST_DOCKER_CLIENT
            )
            self.assertEqual(self.commands, [])
            self.assertEqual(lazy_image.get_id(), "sha256:1")
            self.assertEqual(lazy_image.get_id(), "sha256:1")
        self.assertEqual(len(self.commands), 1)
        self.assertIn("--no-cache", self.commands[0])

    def test_builds_through_its_docker_client(self):
        with mock.patch.object(sidecar_image.shared_images, "build") as build:
            sidecar_image.LazySidecarImage(
                no_cache=False, docker_client=TEST_DOCKER_CLIENT
            ).get_id()
        self.assertIs(build.call_args.kwargs["docker_client"], TEST_DOCKER_CLIENT)

    def test_builds_again_after_a_failed_build(self):
        self.results = [completed(returncode=1), completed()]
        lazy_image = sidecar_image.LazySidecarImage(
            no_cache=False, docker_client=TEST_DOCKER_CLIENT
        )
        with mock.patch("subprocess.run", side_effect=self.run_build):
            with self.assertRaises(CommandError):
                lazy_image.get_id()
            self.assertEqual(lazy_image.get_id(), "sha256:2")
        self.assertEqual(len(self.commands), 2)

    def test_a_call_during_a_build_uses_that_build(self):
        self.results = [completed(), completed()]
        first_build_started = threading.Event()
        build_may_end = threading.Event()
        # The threads end after a failed assertion too, because the cleanup
        # lets the builds end.
        self.addCleanup(build_may_end.set)

        def run_blocked_build(command, **kwargs):
            result = self.run_build(command, **kwargs)
            first_build_started.set()
            build_may_end.wait()
            return result

        lock = _ObservedLock()
        with mock.patch.object(sidecar_image.threading, "Lock", return_value=lock):
            lazy_image = sidecar_image.LazySidecarImage(
                no_cache=False, docker_client=TEST_DOCKER_CLIENT
            )
        image_ids = []
        with mock.patch("subprocess.run", side_effect=run_blocked_build):
            threads = [
                threading.Thread(target=lambda: image_ids.append(lazy_image.get_id()))
                for _ in range(2)
            ]
            threads[0].start()
            self.assertTrue(first_build_started.wait(_WAIT_IN_SECONDS))
            threads[1].start()
            self.assertTrue(lock.contended.wait(_WAIT_IN_SECONDS))
            build_may_end.set()
            for thread in threads:
                thread.join()
        self.assertEqual(image_ids, ["sha256:1", "sha256:1"])
        self.assertEqual(len(self.commands), 1)


if __name__ == "__main__":
    unittest.main()
