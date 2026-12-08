import threading
import unittest
from pathlib import Path
from unittest import mock

from normalbox import HOSTTOOLS_ROOT, sidecar_image
from normalbox.errors import CommandError
from tests.process_results import completed

_WAIT_IN_SECONDS = 10


class BuildTest(unittest.TestCase):
    def test_pulls_the_base_and_tags_the_shared_image(self):
        command = sidecar_image.build_command(image_id_file=Path("/t/id"), no_cache=False)
        self.assertEqual(command[:3], ["docker", "build", "--pull"])
        self.assertNotIn("--no-cache", command)
        self.assertEqual(command[command.index("--iidfile") + 1], "/t/id")
        self.assertEqual(command[command.index("-t") + 1], "normalbox-sidecar")
        self.assertEqual(
            Path(command[-1]), HOSTTOOLS_ROOT / "normalbox" / "sidecar_image" / "image"
        )

    def test_rebuild_does_not_use_the_cache(self):
        command = sidecar_image.build_command(image_id_file=Path("/t/id"), no_cache=True)
        self.assertIn("--no-cache", command)

    def test_returns_the_id_that_the_build_wrote(self):
        def run(command, **kwargs):
            Path(command[command.index("--iidfile") + 1]).write_text("sha256:" + "e" * 64)
            return completed()

        with mock.patch("subprocess.run", side_effect=run):
            self.assertEqual(sidecar_image.build(no_cache=False), "sha256:" + "e" * 64)


class _ObservedLock:
    """A lock that sets `contended` when a thread finds it held by another thread."""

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
            lazy_image = sidecar_image.LazySidecarImage(no_cache=True)
            self.assertEqual(self.commands, [])
            self.assertEqual(lazy_image.get_id(), "sha256:1")
            self.assertEqual(lazy_image.get_id(), "sha256:1")
        self.assertEqual(len(self.commands), 1)
        self.assertIn("--no-cache", self.commands[0])

    def test_builds_again_after_a_failed_build(self):
        self.results = [completed(returncode=1), completed()]
        lazy_image = sidecar_image.LazySidecarImage(no_cache=False)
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
            lazy_image = sidecar_image.LazySidecarImage(no_cache=False)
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
