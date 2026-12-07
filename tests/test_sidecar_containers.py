import unittest
from unittest import mock

from normalbox import sidecar_containers


class BuildSidecarOptionsTest(unittest.TestCase):
    def test_runs_in_the_network_of_the_box_without_privileges(self):
        options = sidecar_containers.build_sidecar_options(box_id="c0ffee", project="normalbox-ws")
        for option in (
            ["--label", "world.flokart.normalbox.project=normalbox-ws"],
            ["--network", "container:c0ffee"],
            ["--cap-drop", "ALL"],
            ["--security-opt", "no-new-privileges"],
            ["--read-only"],
            ["--user", "65534:65534"],
            ["--log-driver", "none"],
            ["--init"],
        ):
            with self.subTest(option=option):
                start = options.index(option[0])
                self.assertEqual(options[start : start + len(option)], option)


class SidecarsTest(unittest.TestCase):
    def test_finds_the_sidecars_by_the_label_of_the_project(self):
        with mock.patch.object(
            sidecar_containers, "capture_checked", return_value="aaa\nbbb\n"
        ) as capture:
            ids = sidecar_containers.find_sidecars(project="normalbox-ws", timeout_in_seconds=5)
        self.assertEqual(ids, ["aaa", "bbb"])
        capture.assert_called_once_with(
            [
                "docker",
                "ps",
                "-a",
                "-q",
                "--filter",
                "label=world.flokart.normalbox.project=normalbox-ws",
            ],
            timeout_in_seconds=5,
        )

    def test_removes_the_sidecars_by_force(self):
        with mock.patch.object(sidecar_containers, "run_checked") as run:
            sidecar_containers.remove_sidecars(["aaa", "bbb"], timeout_in_seconds=5)
        run.assert_called_once_with(
            ["docker", "rm", "-f", "--", "aaa", "bbb"], timeout_in_seconds=5
        )

    def test_runs_no_command_without_a_sidecar(self):
        with mock.patch.object(sidecar_containers, "run_checked") as run:
            sidecar_containers.remove_sidecars([], timeout_in_seconds=5)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
