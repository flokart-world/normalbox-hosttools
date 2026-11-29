import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox import browser
from normalbox.errors import CommandError
from normalbox.trust import WorkspaceGrant
from normalbox.workspace import Workspace

TOKEN = "0123456789abcdef"
PORT = 47100
TOKEN_URL = f"http://localhost:{PORT}/?tkn={TOKEN}"
EDITOR_URL = f"http://localhost:{PORT}/"
PROFILE_SETUP_ARGS = [
    "--headless",
    "--accept-lang=en-US",
    "--virtual-time-budget=10000",
]


def _page(literal: str) -> str:
    """Returns the launch page that passes `literal` to location.replace."""
    return (
        f'<!doctype html>\n<meta charset="utf-8">\n<script>location.replace({literal});</script>\n'
    )


class _FakeWindows:
    """Answers the calls of cmd.exe and wslpath in place of Windows."""

    def __init__(
        self,
        base: Path,
        *,
        variables=None,
        linux_paths=None,
        unc=None,
        page_conversion_fails=False,
        wslpath_cannot_run=None,
        has_cmd=True,
        cmd_error=None,
        cmd_output=None,
    ):
        self.variables = {"LOCALAPPDATA": "C:\\Local"} if variables is None else variables
        self.linux_paths = linux_paths or {}
        self.unc = unc
        self.page_conversion_fails = page_conversion_fails
        self.wslpath_cannot_run = wslpath_cannot_run
        self.cmd = str(base / "System32" / "cmd.exe") if has_cmd else None
        self.cmd_error = cmd_error
        self.cmd_output = cmd_output
        self.cmd_cwds = []
        self.read_names = []

    def which(self, name):
        return self.cmd if name == "cmd.exe" else None

    def run(self, command, **kwargs):
        if command[0] == self.cmd:
            self.cmd_cwds.append(kwargs["cwd"])
            if self.cmd_error:
                raise self.cmd_error
            name = re.fullmatch(r"echo %(.*)%", command[-1])[1]
            self.read_names.append(name)
            output = self.variables.get(name, f"%{name}%") + "\r\n"
            return mock.Mock(stdout=self.cmd_output or output.encode("utf-16-le"))
        if command[0] == "wslpath" and self.wslpath_cannot_run:
            raise self.wslpath_cannot_run
        if command[:2] == ["wslpath", "-u"]:
            if command[2] not in self.linux_paths:
                raise subprocess.CalledProcessError(1, command)
            return mock.Mock(stdout=(self.linux_paths[command[2]] + "\n").encode())
        if command[:2] == ["wslpath", "-w"]:
            if self.page_conversion_fails:
                raise subprocess.CalledProcessError(1, command)
            unc = self.unc or "\\\\wsl.localhost\\My Distro" + command[2].replace("/", "\\")
            return mock.Mock(stdout=(unc + "\n").encode())
        raise AssertionError(f"unexpected command: {command}")


# The status of a process that SIGKILL ends.
KILLED_STATUS = -9


class _FakeProcess:
    """A process of Chrome whose waits give `wait_results` in order.

    A result that is an exception is raised.
    """

    def __init__(self, name, events, wait_results):
        self.name = name
        self.events = events
        self.wait_results = list(wait_results)
        self.timeouts = []
        self.running = True

    def wait(self, timeout=None):
        self.events.append(f"wait {self.name}")
        self.timeouts.append(timeout)
        result = self.wait_results.pop(0)
        if isinstance(result, BaseException):
            raise result
        self.running = False
        return result

    def poll(self):
        return None if self.running else 0

    def kill(self):
        self.events.append(f"kill {self.name}")


class IsWslTest(unittest.TestCase):
    def test_detects_wsl(self):
        cases = {
            "variable": ({"WSL_DISTRO_NAME": "Ubuntu"}, "6.1.0-generic"),
            "kernel": ({}, "6.6.87.2-microsoft-standard-WSL2"),
        }
        for label, (env, release) in cases.items():
            with (
                self.subTest(label),
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(browser.Path, "read_text", return_value=release),
            ):
                self.assertTrue(browser.is_wsl())

    def test_detects_other_linux(self):
        cases = {"kernel": None, "no file": FileNotFoundError("osrelease")}
        for label, error in cases.items():
            with (
                self.subTest(label),
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(
                    browser.Path, "read_text", return_value="6.1.0-generic", side_effect=error
                ),
            ):
                self.assertFalse(browser.is_wsl())


class BrowserTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.chrome = self.base / "chrome"
        env = {
            "HOME": str(self.base / "home"),
            "XDG_DATA_HOME": str(self.base / "data"),
            "XDG_RUNTIME_DIR": str(self.base / "run"),
            "NORMALBOX_CHROME": str(self.chrome),
        }
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ws = Workspace(WorkspaceGrant(name="my-ws", path=self.base / "ws"))
        self.page = self.base / "run" / "normalbox" / "my-ws" / "launch.html"

    def fake_popen(self, *, popen_error=None, headless_waits=(0,), window_waits=(0,)):
        """Returns a mock of Popen that starts a _FakeProcess for each command.

        The starts and the waits are recorded in self.events, and the
        processes in self.processes by the names "headless" and "window".
        """
        self.events = []
        self.processes = {}

        def start(command, **kwargs):
            if popen_error:
                raise popen_error
            name = "headless" if "--headless" in command else "window"
            self.events.append(f"start {name}")
            waits = headless_waits if name == "headless" else window_waits
            self.processes[name] = _FakeProcess(name, self.events, waits)
            return self.processes[name]

        return mock.Mock(side_effect=start)

    def run_editor(self, *, wsl: bool, popen_error=None, window_exit_status=0, headless_waits=(0,)):
        """Runs run_editor_window, and returns the mock of Popen."""
        popen = self.fake_popen(
            popen_error=popen_error,
            headless_waits=headless_waits,
            window_waits=(window_exit_status,),
        )
        with (
            mock.patch.object(browser, "is_wsl", return_value=wsl),
            mock.patch.object(browser.subprocess, "Popen", popen),
        ):
            browser.run_editor_window(self.ws, port=PORT, token=TOKEN)
        return popen

    def open_another(self):
        popen = self.fake_popen()
        with (
            mock.patch.object(browser, "is_wsl", return_value=False),
            mock.patch.object(browser.subprocess, "Popen", popen),
        ):
            browser.open_another_window(self.ws, port=PORT)
        return popen

    def commands(self, popen):
        return [call.args[0] for call in popen.call_args_list]

    def run_wsl(self, windows):
        """Runs run_editor_window for WSL, with `windows` in place of Windows."""
        with (
            mock.patch.object(browser.shutil, "which", side_effect=windows.which),
            mock.patch.object(browser.subprocess, "run", side_effect=windows.run),
        ):
            return self.run_editor(wsl=True)

    def test_the_page_navigates_the_browser_to_the_url(self):
        self.run_editor(wsl=False)
        self.assertEqual(self.page.read_text(), _page(f'"{TOKEN_URL}"'))
        self.assertEqual(os.stat(self.page).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.page.parent).st_mode & 0o777, 0o700)

    def test_the_page_escapes_the_end_of_the_script(self):
        page = browser._render_launch_page('http://localhost:47100/?x="</script>')
        self.assertEqual(page, _page('"http://localhost:47100/?x=\\"\\u003c/script>"'))

    def test_linux_chrome_sets_up_the_profile_with_the_page_and_opens_the_editor_without_the_token(
        self,
    ):
        popen = self.run_editor(wsl=False)
        profile = self.base / "data" / "normalbox" / "my-ws" / "chrome"
        common = [
            str(self.chrome),
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--deny-permission-prompts",
        ]
        self.assertEqual(
            self.commands(popen),
            [[*common, *PROFILE_SETUP_ARGS, self.page.as_uri()], [*common, f"--app={EDITOR_URL}"]],
        )
        self.assertEqual([call.kwargs["cwd"] for call in popen.call_args_list], [None, None])
        # The profile keeps the token cookie.
        self.assertEqual(os.stat(profile).st_mode & 0o777, 0o700)

    def test_windows_chrome_gets_the_page_through_wslpath_and_not_the_token(self):
        windows = _FakeWindows(self.base)
        with mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "D:\\p\\normalbox"}):
            popen = self.run_wsl(windows)
        common = [
            str(self.chrome),
            "--user-data-dir=D:\\p\\normalbox\\my-ws",
            "--no-first-run",
            "--no-default-browser-check",
            "--deny-permission-prompts",
        ]
        page_url = "file://wsl.localhost/My%20Distro" + self.page.as_uri()[len("file://") :]
        self.assertEqual(
            self.commands(popen),
            [[*common, *PROFILE_SETUP_ARGS, page_url], [*common, f"--app={EDITOR_URL}"]],
        )
        self.assertEqual(
            [call.kwargs["cwd"] for call in popen.call_args_list], [str(self.base)] * 2
        )

    def test_another_window_requires_the_profile_setup_marker(self):
        with self.assertRaisesRegex(CommandError, "the profile of my-ws does not have the token"):
            self.open_another()
        self.assertEqual(self.events, [])

    def test_another_window_opens_the_editor_without_the_page(self):
        browser.profile_setup_marker_path(self.ws).parent.mkdir(parents=True)
        browser.profile_setup_marker_path(self.ws).write_text("")
        popen = self.open_another()
        self.assertEqual([command[-1] for command in self.commands(popen)], [f"--app={EDITOR_URL}"])
        self.assertEqual(self.events, ["start window"])
        self.assertFalse(self.page.exists())

    def test_the_window_opens_after_headless_chrome_exits(self):
        self.run_editor(wsl=False)
        self.assertEqual(
            self.events, ["start headless", "wait headless", "start window", "wait window"]
        )
        self.assertEqual(self.processes["headless"].timeouts, [60])

    def test_reports_headless_chrome_that_fails_and_removes_the_page(self):
        with self.assertRaisesRegex(CommandError, "headless .*chrome exited with status 3"):
            self.run_editor(wsl=False, headless_waits=(3,))
        self.assertEqual(self.events, ["start headless", "wait headless"])
        self.assertFalse(self.page.exists())

    def test_stops_headless_chrome_that_does_not_exit_or_is_interrupted(self):
        cases = {
            "timeout": (
                subprocess.TimeoutExpired("chrome", 60),
                CommandError,
                "headless .*chrome did not exit in 60 seconds",
            ),
            "interrupt": (KeyboardInterrupt(), KeyboardInterrupt, ""),
        }
        for label, (error, raised, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(raised, message):
                self.run_editor(wsl=False, headless_waits=(error, KILLED_STATUS))
            self.assertEqual(
                self.events,
                ["start headless", "wait headless", "kill headless", "wait headless"],
            )
            self.assertFalse(self.page.exists())

    def test_the_files_stay_for_the_browser_that_opens_the_page_later(self):
        self.run_editor(wsl=False)
        self.assertTrue(self.page.exists())
        self.assertTrue(browser.headless_chrome_exited_normally(self.ws))

    def test_the_marker_of_a_killed_run_is_removed_before_the_profile_setup(self):
        browser.profile_setup_marker_path(self.ws).parent.mkdir(parents=True)
        browser.profile_setup_marker_path(self.ws).write_text("")
        popen = self.fake_popen()
        marker_present_at_each_start = []

        def start(command, **kwargs):
            marker_present_at_each_start.append(browser.headless_chrome_exited_normally(self.ws))
            return popen(command, **kwargs)

        with (
            mock.patch.object(browser, "is_wsl", return_value=False),
            mock.patch.object(browser.subprocess, "Popen", side_effect=start),
        ):
            browser.run_editor_window(self.ws, port=PORT, token=TOKEN)
        self.assertEqual(marker_present_at_each_start, [False, True])

    def test_no_marker_stays_after_a_failed_start(self):
        with self.assertRaises(CommandError):
            self.run_editor(wsl=False, headless_waits=(3,))
        self.assertFalse(browser.headless_chrome_exited_normally(self.ws))

    def test_reports_a_browser_that_cannot_start_and_removes_the_page(self):
        windows = _FakeWindows(self.base)
        for wsl in (True, False):
            with (
                self.subTest(wsl=wsl),
                mock.patch.object(browser.shutil, "which", side_effect=windows.which),
                mock.patch.object(browser.subprocess, "run", side_effect=windows.run),
                self.assertRaisesRegex(
                    CommandError, "cannot start .*chrome: no file. Set NORMALBOX_CHROME"
                ),
            ):
                self.run_editor(wsl=wsl, popen_error=FileNotFoundError("no file"))
            self.assertFalse(self.page.exists())

    def test_reports_a_browser_that_fails(self):
        with self.assertRaisesRegex(CommandError, "chrome exited with status 21"):
            self.run_editor(wsl=False, window_exit_status=21)

    def test_linux_finds_chrome_on_the_path(self):
        os.environ.pop("NORMALBOX_CHROME")
        found = {"chromium": "/usr/bin/chromium"}
        with mock.patch.object(browser.shutil, "which", side_effect=found.get):
            popen = self.run_editor(wsl=False)
        self.assertEqual({command[0] for command in self.commands(popen)}, {"/usr/bin/chromium"})

    def test_linux_reports_that_no_chrome_is_found(self):
        os.environ.pop("NORMALBOX_CHROME")
        with (
            mock.patch.object(browser.shutil, "which", return_value=None),
            self.assertRaisesRegex(CommandError, "no Chrome or Chromium is found"),
        ):
            self.run_editor(wsl=False)
        self.assertFalse(self.page.exists())

    def test_wsl_puts_the_profile_in_local_app_data(self):
        windows = _FakeWindows(self.base, variables={"LOCALAPPDATA": "D:\\Users\\坂原\\Local"})
        popen = self.run_wsl(windows)
        self.assertIn(
            "--user-data-dir=D:\\Users\\坂原\\Local\\normalbox\\my-ws", self.commands(popen)[-1]
        )
        self.assertEqual(windows.cmd_cwds, [os.path.dirname(windows.cmd)])

    def test_wsl_finds_chrome_from_the_variables_of_windows(self):
        cases = {
            "ProgramFiles": "E:\\Program Files",
            "ProgramFiles(x86)": "E:\\Program Files (x86)",
            "LOCALAPPDATA": "E:\\Users\\p\\AppData\\Local",
        }
        os.environ.pop("NORMALBOX_CHROME")
        for name, base in cases.items():
            with self.subTest(name):
                chrome = self.base / name / "chrome.exe"
                chrome.parent.mkdir()
                chrome.write_text("")
                windows = _FakeWindows(
                    self.base,
                    variables={name: base},
                    linux_paths={f"{base}\\Google\\Chrome\\Application\\chrome.exe": str(chrome)},
                )
                with mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}):
                    popen = self.run_wsl(windows)
                self.assertEqual(self.commands(popen)[-1][0], str(chrome))
                self.assertEqual(popen.call_args.kwargs["cwd"], str(chrome.parent))

    def test_wsl_reports_that_no_chrome_is_found(self):
        os.environ.pop("NORMALBOX_CHROME")
        # wslpath rejects the first path, and the file of the second is missing.
        windows = _FakeWindows(
            self.base,
            variables={"ProgramFiles": "Z:\\Program Files", "LOCALAPPDATA": "C:\\Local"},
            linux_paths={"C:\\Local\\Google\\Chrome\\Application\\chrome.exe": "/none"},
        )
        with (
            mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}),
            self.assertRaisesRegex(
                CommandError, r"Chrome is not found in %ProgramFiles%, .*Set NORMALBOX_CHROME"
            ),
        ):
            self.run_wsl(windows)
        self.assertFalse(self.page.exists())

    def test_wsl_reports_a_wslpath_that_cannot_run(self):
        os.environ.pop("NORMALBOX_CHROME")
        cases = {
            "missing": FileNotFoundError("wslpath"),
            "timeout": subprocess.TimeoutExpired("wslpath", 30),
        }
        for label, error in cases.items():
            windows = _FakeWindows(
                self.base, variables={"ProgramFiles": "C:\\P"}, wslpath_cannot_run=error
            )
            with (
                self.subTest(label),
                self.assertRaisesRegex(
                    CommandError, r"cannot convert C:\\P\\.* to a WSL path.*Set NORMALBOX_CHROME"
                ),
            ):
                self.run_wsl(windows)
            self.assertFalse(self.page.exists())

    def test_wsl_reads_each_variable_of_windows_once(self):
        os.environ.pop("NORMALBOX_CHROME")
        chrome = self.base / "chrome.exe"
        chrome.write_text("")
        windows = _FakeWindows(
            self.base,
            variables={"LOCALAPPDATA": "C:\\Local"},
            linux_paths={"C:\\Local\\Google\\Chrome\\Application\\chrome.exe": str(chrome)},
        )
        self.run_wsl(windows)
        self.assertEqual(windows.read_names, ["ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"])

    def test_wsl_reports_an_unusable_local_app_data(self):
        cases = {
            "unset": {"variables": {}},
            "empty": {"variables": {"LOCALAPPDATA": ""}},
            "no cmd.exe": {"has_cmd": False},
            "failed": {"cmd_error": subprocess.CalledProcessError(1, "cmd.exe")},
            "timeout": {"cmd_error": subprocess.TimeoutExpired("cmd.exe", 30)},
            "not UTF-16": {"cmd_output": b"x"},
        }
        for label, case in cases.items():
            with (
                self.subTest(label),
                self.assertRaisesRegex(CommandError, "LOCALAPPDATA.*Set NORMALBOX_PROFILE_ROOT"),
            ):
                self.run_wsl(_FakeWindows(self.base, **case))
            self.assertFalse(self.page.exists())

    def test_wsl_rejects_a_profile_root_that_is_not_a_windows_path(self):
        cases = {
            '"C:\\Users\\p"': "must not contain quotes",
            'C:\\Users\\a"b': "must not contain quotes",
            "/home/p": "must be a path on a Windows drive",
            "C:Users": "must be a path on a Windows drive",
            "1:\\p": "must be a path on a Windows drive",
            "\\\\server\\share": "must be a path on a Windows drive",
        }
        for root, message in cases.items():
            with (
                self.subTest(root=root),
                mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": root}),
                self.assertRaisesRegex(CommandError, message),
            ):
                self.run_wsl(_FakeWindows(self.base))
            self.assertFalse(self.page.exists())

    def test_wsl_reports_a_page_without_a_windows_path(self):
        cases = {
            "failed": {"page_conversion_fails": True},
            "relative": {"unc": "x\\launch.html"},
        }
        for label, case in cases.items():
            with (
                self.subTest(label),
                mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}),
                self.assertRaisesRegex(CommandError, "cannot convert .* to a Windows path"),
            ):
                self.run_wsl(_FakeWindows(self.base, **case))
            self.assertFalse(self.page.exists())

    def test_remove_profile_setup_files_deletes_the_files(self):
        self.run_editor(wsl=False)
        browser.remove_profile_setup_files(self.ws)
        self.assertFalse(self.page.exists())
        self.assertFalse(browser.headless_chrome_exited_normally(self.ws))

    def test_remove_profile_setup_files_accepts_missing_files(self):
        browser.remove_profile_setup_files(self.ws)


if __name__ == "__main__":
    unittest.main()
