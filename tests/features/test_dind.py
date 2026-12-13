import contextlib
import io
import os
import re
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from normalbox.builtin_registry import BUILTIN_UNSCOPED_REGISTRY
from normalbox.errors import CommandError
from normalbox.features import dind
from normalbox.features.base import CleanupSpec, RecipeSpec
from normalbox.features.dind import DindGlobalConfiguration
from normalbox.parsing import MissingKey
from tests.trust_fixtures import scope_builtin_feature_globally
from tests.workspace_dependency_set_fixtures import DIND_COMMAND, dind_config

# The parts of a command of the setting `command`. The arguments of the
# command are the root, the action and the name of the workspace.
_DIRECTORY_SCRIPT = (
    "import pathlib, sys\n"
    "directory = pathlib.Path(sys.argv[1], sys.argv[3])\n"
    "directory.mkdir(parents=True)\n"
)
_READY_STATEMENT = "print('READY', flush=True)\n"
_READY_SCRIPT = _DIRECTORY_SCRIPT + _READY_STATEMENT
# A command that reports that the DinD is ready without its directory,
# and then waits for the end of its input.
_READY_WITHOUT_DIRECTORY_SCRIPT = "import sys\n" + _READY_STATEMENT + "sys.stdin.read()\n"
# A command that also writes the file `stopped` when its input ends.
_RUN_SCRIPT = _READY_SCRIPT + "sys.stdin.read()\n(directory / 'stopped').write_text('')\n"


_TIMEOUT_IN_SECONDS = 10
_POLL_INTERVAL_IN_SECONDS = 0.01
_SHORT_STOP_TIMEOUT_IN_SECONDS = 0.2
_NO_RETURN_PATTERN = (
    rf"did not return in {re.escape(str(_SHORT_STOP_TIMEOUT_IN_SECONDS))} seconds"
    r" after the end of its input$"
)
_INTERRUPT_DELAY_IN_SECONDS = 0.2
# The time for which a command that must not return sleeps.
_LONGER_THAN_A_TEST_IN_SECONDS = 600
# The end of the command line in a message. The quote of the command line
# depends on the quotes in the script.
_COMMAND_LINE_END = r""" run my-ws["']"""
# A count of bytes that a write to a pipe without a reader cannot complete.
_MORE_THAN_A_PIPE_HOLDS = 1_000_000


def _scope_globally(config):
    return scope_builtin_feature_globally("dind", config=config)


def _scope_to_flavor(global_config, *, config=None):
    return _scope_globally(global_config).scope_to_flavor(
        config={} if config is None else config, context="flavors.f.configurations.dind"
    )


class DindGlobalConfigurationTest(unittest.TestCase):
    def test_the_configuration_gives_the_root_and_the_command(self):
        self.assertEqual(
            _scope_globally(dind_config(Path("/run/dockerbot"))).configuration,
            DindGlobalConfiguration(root=Path("/run/dockerbot"), command=DIND_COMMAND),
        )

    def test_an_empty_configuration_records_the_missing_keys(self):
        self.assertEqual(
            _scope_globally({}).configuration,
            DindGlobalConfiguration(
                root=MissingKey(context="configurations.dind", key="root"),
                command=MissingKey(context="configurations.dind", key="command"),
            ),
        )

    def test_the_feature_takes_no_configuration_in_a_flavor(self):
        with self.assertRaisesRegex(
            CommandError,
            r"^flavors\.f\.configurations\.dind is not allowed, because feature dind has no"
            " settings in a flavor$",
        ):
            _scope_to_flavor({}, config={"root": "/run"})

    def test_rejects_an_unknown_key(self):
        with self.assertRaisesRegex(CommandError, r"configurations\.dind has unknown keys: 'sock'"):
            _scope_globally({"root": "/run/dockerbot", "sock": "/a"})

    def test_rejects_a_command_that_is_not_a_list_with_an_item(self):
        for command in ("sudo dind-control", []):
            with (
                self.subTest(command=command),
                self.assertRaisesRegex(
                    CommandError,
                    r"^configurations\.dind\.command must be a list with 1 or more items$",
                ),
            ):
                _scope_globally({"command": command})

    def test_rejects_an_item_of_a_command_that_is_not_a_string(self):
        with self.assertRaisesRegex(
            CommandError, r"^configurations\.dind\.command has an item of type int$"
        ):
            _scope_globally({"command": ["dind-control", 1]})


class DindCleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.arguments_path = Path(self.tmp.name) / "arguments"

    def clean_up(self, script, *, timeout_in_seconds=_TIMEOUT_IN_SECONDS):
        config = {"command": [sys.executable, "-c", script, str(self.arguments_path)]}
        _scope_globally(config).cleanup().run(
            CleanupSpec(workspace_name="my-ws", timeout_in_seconds=timeout_in_seconds)
        )

    def test_the_part_runs_the_action_stop_for_the_workspace(self):
        self.clean_up(
            "import os, pathlib, sys\n"
            "pathlib.Path(sys.argv[1]).write_text(' '.join([os.getcwd(), *sys.argv[2:]]))\n"
        )
        self.assertEqual(self.arguments_path.read_text(), "/ stop my-ws")

    def test_the_part_reports_a_command_that_fails(self):
        with self.assertRaisesRegex(
            CommandError, r""" stop my-ws["'] failed with status 1: 'the container remains'$"""
        ):
            self.clean_up("import sys; sys.exit('the container remains')")

    def test_the_part_ends_a_command_that_does_not_return(self):
        with self.assertRaisesRegex(
            CommandError,
            rf"did not finish in {re.escape(str(_SHORT_STOP_TIMEOUT_IN_SECONDS))} seconds$",
        ):
            self.clean_up(
                f"import time; time.sleep({_LONGER_THAN_A_TEST_IN_SECONDS})",
                timeout_in_seconds=_SHORT_STOP_TIMEOUT_IN_SECONDS,
            )

    def test_the_part_requires_the_command(self):
        with self.assertRaisesRegex(
            CommandError, r"^configurations\.dind must have the keys: command$"
        ):
            _scope_globally({}).cleanup().run(
                CleanupSpec(workspace_name="my-ws", timeout_in_seconds=_TIMEOUT_IN_SECONDS)
            )


class DindContainerRecipeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dind_root = Path(self.tmp.name).resolve() / "dind"
        self.dind_dir = self.dind_root / "my-ws"
        self.warnings = []
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def config_value(self, script=_RUN_SCRIPT):
        return {
            "root": str(self.dind_root),
            "command": [sys.executable, "-c", script, str(self.dind_root)],
        }

    def contribute(self, config=None):
        feature = _scope_to_flavor(self.config_value() if config is None else config)
        return feature.container_recipe().contribute(
            RecipeSpec(
                workspace_name="my-ws",
                container_root="/workspaces/my-ws",
                container_home="/home/dev",
                runtime_dir=Path("/run/normalbox/ws/features/dind"),
                warn=self.warnings.append,
                integrations=(),
            )
        )

    def worker(self, script=_RUN_SCRIPT):
        (worker,) = self.contribute(self.config_value(script)).workers
        return worker

    def test_the_recipe_mounts_the_directory_of_the_dind_and_sets_docker_host(self):
        contribution = self.contribute()
        self.assertEqual(
            [(mount.source, mount.target, mount.read_only) for mount in contribution.bind_mounts],
            [(self.dind_dir, "/run/dind", False)],
        )
        self.assertEqual(
            {
                BUILTIN_UNSCOPED_REGISTRY.env_ledger[handle].env_name: value
                for handle, value in contribution.env.items()
            },
            {"DOCKER_HOST": "unix:///run/dind/docker.sock"},
        )

    def test_the_recipe_requires_each_key(self):
        for key in ("root", "command"):
            config = {name: value for name, value in self.config_value().items() if name != key}
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(
                    CommandError, rf"^configurations\.dind must have the keys: {key}$"
                ),
            ):
                self.contribute(config)

    def test_the_recipe_runs_no_command(self):
        with mock.patch("subprocess.Popen") as popen:
            self.contribute()
        popen.assert_not_called()

    def test_the_worker_runs_the_dind_until_it_stops(self):
        with self.worker():
            self.assertTrue(self.dind_dir.is_dir())
            self.assertFalse((self.dind_dir / "stopped").exists())
        self.assertTrue((self.dind_dir / "stopped").exists())
        self.assertEqual(self.warnings, [])

    def run_until_a_warning(self, script):
        """Runs a worker until it warns, and returns the error of its stop."""
        with self.assertRaises(CommandError) as raised, self.worker(script):
            deadline = time.monotonic() + _TIMEOUT_IN_SECONDS
            while not self.warnings and time.monotonic() < deadline:
                time.sleep(_POLL_INTERVAL_IN_SECONDS)
        return str(raised.exception)

    def test_the_worker_warns_when_the_command_returns_while_the_workspace_runs(self):
        script = _READY_SCRIPT + "sys.exit('the DinD failed')\n"
        stop_error = self.run_until_a_warning(script)
        (warning,) = self.warnings
        self.assertRegex(
            warning,
            r"""^workspace my-ws has no DinD, because .*"""
            + _COMMAND_LINE_END
            + r""" returned with status 1"""
            r" while the workspace runs$",
        )
        self.assertRegex(
            stop_error,
            _COMMAND_LINE_END + r""" returned with status 1 while the workspace ran:"""
            r" 'the DinD failed'$",
        )

    def test_the_warning_and_the_stop_give_the_same_status_for_a_command_that_a_signal_ended(self):
        script = _READY_SCRIPT + "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n"
        stop_error = self.run_until_a_warning(script)
        (warning,) = self.warnings
        self.assertRegex(warning, r" returned with status -9 while the workspace runs$")
        self.assertRegex(stop_error, r" returned with status -9 while the workspace ran$")

    def test_the_stop_fails_when_the_command_returned_with_the_status_0(self):
        stop_error = self.run_until_a_warning(_READY_SCRIPT)
        self.assertEqual(len(self.warnings), 1)
        self.assertRegex(
            stop_error, _COMMAND_LINE_END + r""" returned with status 0 while the workspace ran$"""
        )

    def test_the_command_runs_in_a_directory_that_the_box_cannot_write(self):
        script = _RUN_SCRIPT + "(directory / 'cwd').write_text(__import__('os').getcwd())\n"
        with self.worker(script):
            pass
        self.assertEqual((self.dind_dir / "cwd").read_text(), "/")

    def test_the_worker_reports_a_command_that_cannot_run(self):
        config = {"root": str(self.dind_root), "command": [str(self.dind_root / "missing")]}
        (worker,) = self.contribute(config).workers
        with self.assertRaisesRegex(CommandError, r"^cannot run '.*missing': "), worker:
            pass

    def test_the_worker_reports_a_command_that_ends_before_it_is_ready(self):
        script = "import sys; sys.exit('no such unit')"
        with (
            self.assertRaisesRegex(
                CommandError,
                _COMMAND_LINE_END + r""" ended its output before it printed 'READY'$""",
            ),
            self.worker(script),
        ):
            pass
        (warning,) = self.warnings
        self.assertRegex(warning, _COMMAND_LINE_END + r""" failed with status 1: 'no such unit'$""")

    def test_the_worker_gives_no_warning_when_such_a_command_returns_the_status_0(self):
        with self.assertRaisesRegex(CommandError, "before it printed 'READY'$"), self.worker(""):
            pass
        self.assertEqual(self.warnings, [])

    def test_the_worker_reports_another_first_line(self):
        script = "import sys; print('password:', flush=True); sys.stdin.read()"
        with (
            self.assertRaisesRegex(
                CommandError,
                _COMMAND_LINE_END + r""" printed 'password:' in place of 'READY'$""",
            ),
            self.worker(script),
        ):
            pass

    def test_the_worker_warns_when_the_command_fails_after_another_first_line(self):
        script = "import sys; print('password:', flush=True); sys.stdin.read(); sys.exit(4)"
        with self.assertRaisesRegex(CommandError, "in place of 'READY'$"), self.worker(script):
            pass
        (warning,) = self.warnings
        self.assertRegex(warning, _COMMAND_LINE_END + r""" failed with status 4$""")

    def test_the_worker_tells_that_it_waits_for_the_dind_and_that_the_dind_is_ready(self):
        with self.worker():
            pass
        self.assertEqual(
            self.output.getvalue(),
            "normalbox: waiting for the DinD\nnormalbox: the DinD is ready\n",
        )

    def test_the_worker_does_not_tell_that_the_dind_is_ready_when_the_start_fails(self):
        self.dind_root.mkdir()
        with self.assertRaises(CommandError), self.worker(_READY_WITHOUT_DIRECTORY_SCRIPT):
            pass
        self.assertEqual(self.output.getvalue(), "normalbox: waiting for the DinD\n")

    def test_an_error_after_the_line_ends_the_command(self):
        with (
            mock.patch.object(dind, "say", side_effect=[None, RuntimeError("no output")]),
            self.assertRaisesRegex(RuntimeError, "^no output$"),
            self.worker(),
        ):
            pass
        self.assertTrue((self.dind_dir / "stopped").exists())

    def test_an_interrupt_of_the_wait_ends_the_command(self):
        script = (
            "import pathlib, sys; sys.stdin.read();"
            " pathlib.Path(sys.argv[1], 'ended').write_text('')"
        )
        self.dind_root.mkdir()
        interrupt = threading.Timer(
            _INTERRUPT_DELAY_IN_SECONDS, os.kill, args=(os.getpid(), signal.SIGINT)
        )
        interrupt.start()
        self.addCleanup(interrupt.cancel)
        with self.assertRaises(KeyboardInterrupt), self.worker(script):
            pass
        self.assertTrue((self.dind_root / "ended").exists())
        self.assertEqual(self.warnings, [])

    def test_the_worker_ends_the_command_when_the_start_fails(self):
        script = (
            _READY_WITHOUT_DIRECTORY_SCRIPT + "import pathlib\n"
            "pathlib.Path(sys.argv[1], 'ended').write_text('')\n"
        )
        self.dind_root.mkdir()
        with (
            self.assertRaisesRegex(
                CommandError,
                r"my-ws' does not exist after the start of the DinD of workspace my-ws\."
                r" The action `run` of the command must create the directory, and the setting"
                r" `root` of feature dind must name the directory that holds it\.$",
            ),
            self.worker(script),
        ):
            pass
        self.assertTrue((self.dind_root / "ended").exists())
        self.assertEqual(self.warnings, [])

    def test_the_worker_warns_when_the_command_fails_after_a_start_that_failed(self):
        script = _READY_WITHOUT_DIRECTORY_SCRIPT + "sys.exit('the container remains')\n"
        self.dind_root.mkdir()
        with (
            self.assertRaisesRegex(CommandError, r"must name the directory that holds it\.$"),
            self.worker(script),
        ):
            pass
        (warning,) = self.warnings
        self.assertRegex(
            warning, _COMMAND_LINE_END + r""" failed with status 1: 'the container remains'$"""
        )

    def test_the_worker_warns_when_the_command_does_not_return_after_a_start_that_failed(self):
        script = (
            "import time\n" + _READY_STATEMENT + f"time.sleep({_LONGER_THAN_A_TEST_IN_SECONDS})\n"
        )
        self.dind_root.mkdir()
        with (
            mock.patch.object(dind, "_STOP_TIMEOUT_IN_SECONDS", _SHORT_STOP_TIMEOUT_IN_SECONDS),
            self.assertRaisesRegex(CommandError, r"must name the directory that holds it\.$"),
            self.worker(script),
        ):
            pass
        (warning,) = self.warnings
        self.assertRegex(warning, _NO_RETURN_PATTERN)

    def test_the_stop_does_not_wait_when_the_command_prints_after_the_line(self):
        script = (
            _READY_SCRIPT + "sys.stdin.read()\n"
            "try:\n"
            f"    sys.stdout.write('x' * {_MORE_THAN_A_PIPE_HOLDS})\n"
            "    sys.stdout.flush()\n"
            "except BrokenPipeError:\n"
            "    sys.stdout = None\n"
            "    sys.exit(3)\n"
        )
        with (
            self.assertRaisesRegex(CommandError, _COMMAND_LINE_END + r""" failed with status 3$"""),
            self.worker(script),
        ):
            pass

    def test_the_stop_reports_a_command_that_fails(self):
        script = _RUN_SCRIPT + "sys.exit('the container remains')\n"
        with (
            self.assertRaisesRegex(
                CommandError,
                _COMMAND_LINE_END + r""" failed with status 1: 'the container remains'$""",
            ),
            self.worker(script),
        ):
            pass

    def test_the_stop_kills_a_command_that_does_not_return(self):
        script = (
            "import os, time\n"
            + _DIRECTORY_SCRIPT
            + "(directory / 'pid').write_text(str(os.getpid()))\n"
            + _READY_STATEMENT
            + f"time.sleep({_LONGER_THAN_A_TEST_IN_SECONDS})\n"
        )
        with (
            mock.patch.object(dind, "_STOP_TIMEOUT_IN_SECONDS", _SHORT_STOP_TIMEOUT_IN_SECONDS),
            self.assertRaisesRegex(CommandError, _NO_RETURN_PATTERN),
            self.worker(script),
        ):
            pass
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.dind_dir / "pid").read_text()), 0)

    def test_the_stop_does_not_wait_for_a_program_that_the_command_started(self):
        # The program inherits the output of the command, as the programs
        # that `sudo` starts do.
        script = (
            "import subprocess, time\n"
            + _DIRECTORY_SCRIPT
            + f"program = subprocess.Popen(['sleep', '{_LONGER_THAN_A_TEST_IN_SECONDS}'])\n"
            "(directory / 'pid').write_text(str(program.pid))\n"
            + _READY_STATEMENT
            + f"time.sleep({_LONGER_THAN_A_TEST_IN_SECONDS})\n"
        )
        with (
            mock.patch.object(dind, "_STOP_TIMEOUT_IN_SECONDS", _SHORT_STOP_TIMEOUT_IN_SECONDS),
            self.assertRaisesRegex(CommandError, _NO_RETURN_PATTERN),
            self.worker(script),
        ):
            pass
        # The premise of the test is that the program still runs.
        os.kill(int((self.dind_dir / "pid").read_text()), signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
