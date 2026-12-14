import base64
import gzip
import io
import itertools
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from normalbox import browser, chrome_bridge
from normalbox.errors import CommandError
from normalbox.event_conjunction import EventConjunction
from normalbox.workspace import Workspace
from tests import TESTS_ROOT
from tests.app_fixtures import ENDPOINT, GATEWAY_PORT, FakeApp
from tests.event_conjunction_fixtures import is_set_now
from tests.grant_fixtures import make_grant

_TIMEOUT_IN_SEC = 5
_HOOK_WAIT_TIMEOUT_IN_SEC = 30

TOKEN = "0123456789abcdef"
APP = FakeApp()
TOKEN_URL = APP.token_url(endpoint=ENDPOINT, token=TOKEN)
APP_URL = APP.window_url(ENDPOINT)
GATEWAY_ARGS = [
    f"--proxy-server=http://127.0.0.1:{GATEWAY_PORT}",
    "--proxy-bypass-list=<-loopback>",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
]
LINK_HOOK_ARGS = ["--disable-features=Prerender2"]
PROFILE_SETUP_ARGS = [
    "--headless",
    "--accept-lang=en-US",
    "--virtual-time-budget=10000",
]


def _decode_bridge_script(command: list[str]) -> str:
    return base64.b64decode(command[-1]).decode("utf-16-le")


def _decode_bridge_data(*, script: str, name: str) -> bytes:
    encoded = re.search(
        "^" + re.escape(f"${name} = '") + "([A-Za-z0-9+/=]*)'$", script, re.MULTILINE
    )
    return base64.b64decode(encoded[1])


def _page(literal: str) -> str:
    return (
        f'<!doctype html>\n<meta charset="utf-8">\n<script>location.replace({literal});</script>\n'
    )


class _FakeWindows:
    def __init__(
        self,
        *,
        base: Path,
        variables=None,
        linux_paths=None,
        unc=None,
        unconvertible_paths=(),
        wslpath_cannot_run=None,
        has_cmd=True,
        cmd_error=None,
        cmd_output=None,
    ):
        self.base = base
        self.variables = {"LOCALAPPDATA": "C:\\Local"} if variables is None else variables
        self.linux_paths = linux_paths or {}
        self.unc = unc
        self.unconvertible_paths = unconvertible_paths
        self.wslpath_cannot_run = wslpath_cannot_run
        self.cmd = str(base / "System32" / "cmd.exe") if has_cmd else None
        self.powershell = str(base / "System32" / "WindowsPowerShell" / "powershell.exe")
        self.cmd_error = cmd_error
        self.cmd_output = cmd_output
        self.cmd_cwds = []
        self.read_names = []

    def which(self, name):
        return {"cmd.exe": self.cmd, "powershell.exe": self.powershell}.get(name)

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
            windows_path = command[2]
            if windows_path in self.linux_paths:
                linux_path = self.linux_paths[windows_path]
            elif windows_path.endswith("chrome.exe"):
                raise subprocess.CalledProcessError(1, command)
            else:
                drive, rest = windows_path[0].lower(), windows_path[3:].replace("\\", "/")
                linux_path = f"{self.base}/mnt/{drive}/{rest}"
            return mock.Mock(stdout=(linux_path + "\n").encode())
        if command[:2] == ["wslpath", "-w"]:
            if command[2] in self.unconvertible_paths:
                raise subprocess.CalledProcessError(1, command)
            unc = self.unc or "\\\\wsl.localhost\\My Distro" + command[2].replace("/", "\\")
            return mock.Mock(stdout=(unc + "\n").encode())
        raise AssertionError(f"unexpected command: {command}")


KILLED_STATUS = -9


class _FakeProcess:
    def __init__(self, *, name, events, wait_results, exited=False):
        self.name = name
        self.events = events
        self.wait_results = list(wait_results)
        self.timeouts = []
        self.running = not exited
        self._exited = threading.Event()
        if exited:
            self._exited.set()
        # The pipe of the bridge on WSL, which ends immediately.
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO()

    def wait(self, timeout=None):
        # The waits of the main thread follow `wait_results`. A wait of
        # another thread lasts until 1 of them ends the process.
        if threading.current_thread() is not threading.main_thread():
            self._exited.wait()
            return 0
        self.events.append(f"wait {self.name}")
        self.timeouts.append(timeout)
        result = self.wait_results.pop(0)
        if isinstance(result, BaseException):
            raise result
        self.running = False
        self._exited.set()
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
        self.ws = Workspace(make_grant(name="my-ws", path=self.base / "ws"))
        self.check_profile_root = mock.Mock()
        self.page = self.base / "run" / "normalbox" / "my-ws" / "launch.html"
        self.warnings = []
        self.before_open = mock.Mock()
        self.all_hooks_work = EventConjunction()

    def fake_popen(
        self,
        *,
        popen_errors=None,
        headless_waits=(0,),
        window_waits=(0,),
        bridge_errors=b"",
    ):
        self.events = []
        self.processes = {}

        def start(command, **kwargs):
            # The first Chrome of a window has no window. On WSL, the
            # command of the bridge does not show the switch.
            if "--headless" in command:
                name = "headless"
            elif "windowless" not in self.processes:
                name = "windowless"
            else:
                name = "window"
            if name in (popen_errors or {}):
                raise popen_errors[name]
            self.events.append(f"start {name}")
            if name == "window" and hasattr(kwargs.get("stderr"), "write"):
                kwargs["stderr"].write(bridge_errors)
            waits = {"headless": headless_waits, "windowless": (0,), "window": window_waits}[name]
            # The Chrome without a window has exited, as it does when it
            # gives its request to a running Chrome. So its event leaves
            # `all_hooks_work`, and the Chrome with the window starts.
            self.processes[name] = _FakeProcess(
                name=name, events=self.events, wait_results=waits, exited=name == "windowless"
            )
            return self.processes[name]

        return mock.Mock(side_effect=start)

    def assert_page_kept_for_the_cleanup(self):
        self.assertTrue(self.page.exists())

    def window_opener_of(self, launcher):
        return browser.AppWindowOpener(
            launcher=launcher,
            app=APP,
            all_hooks_work=self.all_hooks_work,
            before_open=self.before_open,
            warn=self.warnings.append,
        )

    def open_window(self, launcher):
        """Opens a window, and returns the Chrome without a window and the Chrome with it."""
        held = []
        self.window_opener_of(launcher).run(hold=held.append)
        windowless_chrome, windowed_chrome = held
        return windowless_chrome, windowed_chrome

    def close_pipes_after_the_test(self, start_link_hook):
        for call in start_link_hook.call_args_list:
            self.addCleanup(call.kwargs["from_chrome"].close)
            self.addCleanup(call.kwargs["to_chrome"].close)

    def prepare_launcher(self, *, wsl: bool):
        if wsl:
            return browser.prepare_wsl_launcher(
                self.ws, endpoint=ENDPOINT, check_profile_root=self.check_profile_root
            )
        return browser.prepare_native_launcher(self.ws, endpoint=ENDPOINT)

    def run_chrome_with_link_hook(
        self,
        *,
        wsl: bool,
        popen_errors=None,
        window_exit_status=0,
        headless_waits=(0,),
        bridge_errors=b"",
    ):
        popen = self.fake_popen(
            popen_errors=popen_errors,
            headless_waits=headless_waits,
            window_waits=(window_exit_status,),
            bridge_errors=bridge_errors,
        )
        with (
            mock.patch.object(browser, "is_wsl", return_value=wsl),
            mock.patch.object(browser.subprocess, "Popen", popen),
        ):
            launcher = self.prepare_launcher(wsl=wsl)
            browser.set_up_profile(launcher=launcher, app=APP, token=TOKEN)
            # On WSL, each Chrome keeps a temporary file for the errors of its
            # bridge, and ChromeWithLinkHook.wait closes the file. So the
            # helper waits for the Chrome without a window too.
            for chrome in self.open_window(launcher):
                chrome.wait()
        return popen

    def commands(self, popen):
        return [call.args[0] for call in popen.call_args_list]

    def run_wsl(self, windows, **kwargs):
        with (
            mock.patch.object(browser.shutil, "which", side_effect=windows.which),
            mock.patch.object(browser.subprocess, "run", side_effect=windows.run),
        ):
            return self.run_chrome_with_link_hook(wsl=True, **kwargs)

    def test_the_page_navigates_the_browser_to_the_url(self):
        self.run_chrome_with_link_hook(wsl=False)
        self.assertEqual(self.page.read_text(), _page(f'"{TOKEN_URL}"'))
        self.assertEqual(os.stat(self.page).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.page.parent).st_mode & 0o777, 0o700)

    def test_the_page_escapes_the_end_of_the_script(self):
        page = browser._render_launch_page('http://localhost:47100/?x="</script>')
        self.assertEqual(page, _page('"http://localhost:47100/?x=\\"\\u003c/script>"'))

    def test_linux_chrome_sets_up_the_profile_with_the_page_and_opens_the_app_without_the_token(
        self,
    ):
        popen = self.run_chrome_with_link_hook(wsl=False)
        profile = self.base / "data" / "normalbox" / "my-ws" / "chrome"
        command_prefix = [
            str(self.chrome),
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--deny-permission-prompts",
            *GATEWAY_ARGS,
            *LINK_HOOK_ARGS,
        ]
        self.assertEqual(
            self.commands(popen),
            [
                [*command_prefix, *PROFILE_SETUP_ARGS, self.page.as_uri()],
                [*command_prefix, "--no-startup-window", "--remote-debugging-pipe"],
                [*command_prefix, f"--app={APP_URL}", "--remote-debugging-pipe"],
            ],
        )
        headless_call, *piped_calls = popen.call_args_list
        self.assertEqual(headless_call.kwargs["cwd"], None)
        for piped_call in piped_calls:
            self.assertEqual(piped_call.kwargs["pass_fds"], (3, 4))
        # The profile keeps the token cookie.
        self.assertEqual(os.stat(profile).st_mode & 0o777, 0o700)

    def test_windows_chrome_gets_the_page_through_wslpath_and_not_the_token(self):
        windows = _FakeWindows(base=self.base)
        with mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "D:\\p\\normalbox"}):
            popen = self.run_wsl(windows)
        page_url = "file://wsl.localhost/My%20Distro" + self.page.as_uri()[len("file://") :]
        headless_command = self.commands(popen)[0]
        self.assertEqual(
            headless_command,
            [
                str(self.chrome),
                "--user-data-dir=D:\\p\\normalbox\\my-ws",
                "--no-first-run",
                "--no-default-browser-check",
                "--deny-permission-prompts",
                *GATEWAY_ARGS,
                *LINK_HOOK_ARGS,
                *PROFILE_SETUP_ARGS,
                page_url,
            ],
        )
        self.assertEqual(popen.call_args_list[0].kwargs["cwd"], str(self.base))

    def test_the_window_of_windows_chrome_starts_through_the_bridge(self):
        windows = _FakeWindows(base=self.base)
        with mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "D:\\p q\\normalbox"}):
            popen = self.run_wsl(windows)
        window = self.commands(popen)[-1]
        self.assertEqual(
            window[:-1], [windows.powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand"]
        )
        self.assertEqual(
            popen.call_args_list[-1].kwargs["cwd"], os.path.dirname(windows.powershell)
        )
        script = _decode_bridge_script(window)
        self.assertEqual(
            _decode_bridge_data(script=script, name="ChromePathBase64").decode(),
            "\\\\wsl.localhost\\My Distro" + str(self.chrome).replace("/", "\\"),
        )
        self.assertEqual(
            _decode_bridge_data(script=script, name="ChromeArgumentsBase64").decode(),
            '"--user-data-dir=D:\\p q\\normalbox\\my-ws" --no-first-run'
            " --no-default-browser-check --deny-permission-prompts"
            f" {' '.join(GATEWAY_ARGS + LINK_HOOK_ARGS)} --app={APP_URL}",
        )
        self.assertEqual(
            gzip.decompress(_decode_bridge_data(script=script, name="BridgeSourceGzipBase64")),
            chrome_bridge.BRIDGE_SOURCE_PATH.read_bytes(),
        )
        self.assertIn("exit ([Normalbox.ChromeBridge]::Run($chromeCommand))", script)

    def test_the_bridge_keeps_quotes_in_the_path_of_chrome(self):
        # PowerShell reads U+2018 to U+201B as single quotes too.
        for path in ("C:\\Users\\O'Neil\\chrome.exe", "C:\\Users\\O\u2019Neil\\chrome.exe"):
            with (
                self.subTest(path),
                mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}),
            ):
                popen = self.run_wsl(_FakeWindows(base=self.base, unc=path))
                script = _decode_bridge_script(self.commands(popen)[-1])
                self.assertEqual(
                    _decode_bridge_data(script=script, name="ChromePathBase64").decode(), path
                )
                # The only quotes of the line are the 2 of the template.
                path_line = next(
                    candidate
                    for candidate in script.splitlines()
                    if candidate.startswith("$ChromePathBase64")
                )
                self.assertEqual(path_line.count("'"), 2)
                self.assertFalse(set("\u2018\u2019\u201a\u201b") & set(path_line))

    def test_the_bridge_fits_in_a_command_line_of_windows(self):
        # CreateProcess takes a command line of at most 32767 characters.
        root = "C:\\" + "p" * 200
        with mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": root}):
            popen = self.run_wsl(_FakeWindows(base=self.base))
        self.assertLess(len(subprocess.list2cmdline(self.commands(popen)[-1])), 32767)

    def test_reports_the_errors_of_the_bridge(self):
        status = 3
        with (
            mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}),
            self.assertRaisesRegex(
                CommandError,
                f"the bridge of '.*chrome' exited with status {status}: no handle list$",
            ),
        ):
            self.run_wsl(
                _FakeWindows(base=self.base),
                window_exit_status=status,
                bridge_errors=b"no handle list\r\n",
            )

    def test_reports_windows_chrome_that_fails_without_errors_of_the_bridge(self):
        status = 21
        with (
            mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}),
            self.assertRaisesRegex(CommandError, f"^'[^ ]*chrome' exited with status {status}$"),
        ):
            self.run_wsl(_FakeWindows(base=self.base), window_exit_status=status)

    def test_wsl_reports_a_missing_powershell(self):
        windows = _FakeWindows(base=self.base)
        windows.powershell = None
        with (
            mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}),
            self.assertRaisesRegex(CommandError, "powershell.exe is not found"),
        ):
            self.run_wsl(windows)
        self.assert_page_kept_for_the_cleanup()

    def test_wsl_reports_a_bridge_that_cannot_start(self):
        with (
            mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}),
            self.assertRaisesRegex(CommandError, "cannot start '.*powershell.exe': denied$"),
        ):
            self.run_wsl(
                _FakeWindows(base=self.base), popen_errors={"windowless": PermissionError("denied")}
            )
        self.assert_page_kept_for_the_cleanup()

    def test_wsl_reports_a_chrome_without_a_windows_path(self):
        windows = _FakeWindows(base=self.base, unconvertible_paths=(str(self.chrome),))
        with (
            mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}),
            self.assertRaisesRegex(CommandError, "cannot convert '.*chrome' to a Windows path"),
        ):
            self.run_wsl(windows)
        self.assert_page_kept_for_the_cleanup()

    def test_each_chrome_of_a_window_sends_through_its_link_hook(self):
        piped_chrome = mock.MagicMock()
        launcher = mock.Mock()
        launcher.start_with_pipe.return_value = piped_chrome
        with (
            mock.patch.object(browser, "start_link_hook") as start_link_hook,
            mock.patch.object(browser, "ChromeWithLinkHook") as chrome_class,
        ):
            self.open_window(launcher)
        chrome_with_its_hook = mock.call(
            piped_chrome=piped_chrome,
            send_command=start_link_hook.return_value,
            warn=self.warnings.append,
        )
        self.assertEqual(chrome_class.call_args_list, [chrome_with_its_hook, chrome_with_its_hook])

    def terminate_chrome_after_a_hook_failure(self, process):
        piped_chrome = mock.MagicMock(process=process, executable="/opt/chrome")
        launcher = mock.Mock()
        launcher.start_with_pipe.return_value = piped_chrome
        with (
            mock.patch.object(browser, "start_link_hook") as start_link_hook,
            # The thread that waits for the exit of the process would call
            # the wait of the mock.
            mock.patch.object(browser.threading, "Thread"),
            # Without that thread, the event of the Chrome without a window
            # stays in `all_hooks_work`, and the wait for the events would
            # end only at its time limit.
            mock.patch.object(self.all_hooks_work, "wait", return_value=True),
        ):
            self.open_window(launcher)
        threads_before = set(threading.enumerate())
        start_link_hook.call_args.kwargs["terminate_chrome"]()
        for thread in set(threading.enumerate()) - threads_before:
            thread.join(_TIMEOUT_IN_SEC)
            self.assertFalse(thread.is_alive())

    def test_leaves_chrome_that_exits_after_the_link_hook_fails(self):
        process = mock.Mock()
        self.terminate_chrome_after_a_hook_failure(process)
        process.wait.assert_called_once_with(timeout=15)
        process.kill.assert_not_called()
        self.assertEqual(self.warnings, [])

    def test_terminates_chrome_that_does_not_exit_after_the_link_hook_fails(self):
        process = mock.Mock(**{"wait.side_effect": subprocess.TimeoutExpired("chrome", 15)})
        self.terminate_chrome_after_a_hook_failure(process)
        process.kill.assert_called_once_with()
        self.assertEqual(
            self.warnings,
            [
                "'/opt/chrome' did not exit in 15 seconds after the link hook died, so normalbox"
                " terminated its process"
            ],
        )

    def test_the_request_to_terminate_chrome_returns_before_chrome_exits(self):
        exit_allowed = threading.Event()
        wait_ended = threading.Event()

        def wait(timeout):
            exit_allowed.wait(_TIMEOUT_IN_SEC)
            wait_ended.set()

        process = mock.Mock(**{"wait.side_effect": wait})
        piped_chrome = mock.MagicMock(process=process)
        launcher = mock.Mock()
        launcher.start_with_pipe.return_value = piped_chrome
        with (
            mock.patch.object(browser, "start_link_hook") as start_link_hook,
            # The thread that waits for the exit of the process would call
            # the wait of the mock.
            mock.patch.object(browser.threading, "Thread"),
            # Without that thread, the event of the Chrome without a window
            # stays in `all_hooks_work`, and the wait for the events would
            # end only at its time limit.
            mock.patch.object(self.all_hooks_work, "wait", return_value=True),
        ):
            self.open_window(launcher)
        start_link_hook.call_args.kwargs["terminate_chrome"]()
        self.assertFalse(wait_ended.is_set())
        exit_allowed.set()
        self.assertTrue(wait_ended.wait(_TIMEOUT_IN_SEC))

    def test_ends_chrome_when_the_link_hook_cannot_start(self):
        piped_chrome = mock.MagicMock()
        launcher = mock.Mock()
        launcher.start_with_pipe.return_value = piped_chrome
        with (
            mock.patch.object(browser, "start_link_hook", side_effect=RuntimeError("no thread")),
            self.assertRaisesRegex(RuntimeError, "no thread"),
        ):
            self.open_window(launcher)
        piped_chrome.process.kill.assert_called_once_with()
        piped_chrome.from_chrome.close.assert_called_once_with()
        piped_chrome.to_chrome.close.assert_called_once_with()
        piped_chrome.__exit__.assert_called_once()

    def test_the_hook_gets_the_pipe_of_linux_chrome(self):
        with mock.patch.object(browser, "start_link_hook") as start_link_hook:
            self.run_chrome_with_link_hook(wsl=False)
        self.close_pipes_after_the_test(start_link_hook)
        reader = start_link_hook.call_args.kwargs["from_chrome"]
        writer = start_link_hook.call_args.kwargs["to_chrome"]
        self.assertEqual((reader.mode, writer.mode), ("rb", "wb"))
        self.assertEqual(
            start_link_hook.call_args.kwargs,
            {
                "from_chrome": reader,
                "to_chrome": writer,
                "app_url": APP_URL,
                "before_open": self.before_open,
                "terminate_chrome": mock.ANY,
                "hook_works": mock.ANY,
                "warn": self.warnings.append,
            },
        )

    def wait_until_all_hooks_work(self):
        return self.all_hooks_work.wait(timeout_in_seconds=_TIMEOUT_IN_SEC)

    def test_all_hooks_work_for_a_window_only_while_its_hook_works_and_after_its_exit(self):
        popen = self.fake_popen()
        start_process = popen.side_effect
        all_hooks_worked_at_start = []

        def record_state_and_start(command, **kwargs):
            all_hooks_worked_at_start.append(is_set_now(self.all_hooks_work))
            return start_process(command, **kwargs)

        popen.side_effect = record_state_and_start
        with (
            mock.patch.object(browser, "is_wsl", return_value=False),
            mock.patch.object(browser.subprocess, "Popen", popen),
            mock.patch.object(browser, "start_link_hook") as start_link_hook,
        ):
            _, chrome = self.open_window(self.prepare_launcher(wsl=False))
        self.close_pipes_after_the_test(start_link_hook)
        hook_arguments = start_link_hook.call_args.kwargs
        self.assertEqual(all_hooks_worked_at_start, [False, False])
        self.assertFalse(is_set_now(self.all_hooks_work))
        hook_arguments["hook_works"].set()
        self.assertTrue(is_set_now(self.all_hooks_work))
        hook_arguments["hook_works"].clear()
        self.assertFalse(is_set_now(self.all_hooks_work))
        chrome.wait()
        self.assertTrue(self.wait_until_all_hooks_work())

    def test_all_hooks_work_after_a_window_exits_with_a_failure_status(self):
        popen = self.fake_popen(window_waits=(KILLED_STATUS,))
        with (
            mock.patch.object(browser, "is_wsl", return_value=False),
            mock.patch.object(browser.subprocess, "Popen", popen),
            mock.patch.object(browser, "start_link_hook") as start_link_hook,
        ):
            _, chrome = self.open_window(self.prepare_launcher(wsl=False))
        self.close_pipes_after_the_test(start_link_hook)
        self.assertFalse(is_set_now(self.all_hooks_work))
        with self.assertRaises(CommandError):
            chrome.wait()
        self.assertTrue(self.wait_until_all_hooks_work())

    def test_all_hooks_work_after_a_chrome_cannot_start(self):
        cases = {
            "process": ({"popen_errors": {"windowless": OSError("no file")}}, None, CommandError),
            # The start of a process can fail before the process exists, for
            # example without a free file descriptor for the pipe.
            "pipe": (
                {"popen_errors": {"windowless": RuntimeError("no pipe")}},
                None,
                RuntimeError,
            ),
            "hook": ({}, ValueError("no hook"), ValueError),
        }
        for label, (popen_arguments, hook_error, raised_error) in cases.items():
            with (
                self.subTest(label),
                mock.patch.object(browser, "is_wsl", return_value=False),
                mock.patch.object(browser.subprocess, "Popen", self.fake_popen(**popen_arguments)),
                mock.patch.object(browser, "start_link_hook", side_effect=hook_error),
            ):
                with self.assertRaises(raised_error):
                    self.open_window(self.prepare_launcher(wsl=False))
                self.assertTrue(is_set_now(self.all_hooks_work))

    def test_a_chrome_is_ended_without_the_thread_that_removes_its_event(self):
        with (
            mock.patch.object(browser, "is_wsl", return_value=False),
            mock.patch.object(browser.subprocess, "Popen", self.fake_popen()),
            mock.patch.object(browser, "start_link_hook"),
            mock.patch.object(browser.threading, "Thread") as thread_class,
            self.assertRaisesRegex(RuntimeError, "no thread"),
        ):
            thread_class.return_value.start.side_effect = RuntimeError("no thread")
            self.open_window(self.prepare_launcher(wsl=False))
        self.assertEqual(self.events, ["start windowless", "kill windowless", "wait windowless"])
        self.assertTrue(is_set_now(self.all_hooks_work))

    def test_the_hook_gets_the_pipe_of_the_bridge(self):
        with (
            mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}),
            mock.patch.object(browser, "start_link_hook") as start_link_hook,
        ):
            self.run_wsl(_FakeWindows(base=self.base))
        bridge = self.processes["window"]
        self.assertEqual(
            start_link_hook.call_args.kwargs,
            {
                "from_chrome": bridge.stdout,
                "to_chrome": bridge.stdin,
                "app_url": APP_URL,
                "before_open": self.before_open,
                "terminate_chrome": mock.ANY,
                "hook_works": mock.ANY,
                "warn": self.warnings.append,
            },
        )

    def test_a_window_opens_the_app_after_a_chrome_without_a_window_and_without_the_page(self):
        popen = self.fake_popen()
        with (
            mock.patch.object(browser, "is_wsl", return_value=False),
            mock.patch.object(browser.subprocess, "Popen", popen),
        ):
            for chrome in self.open_window(self.prepare_launcher(wsl=False)):
                chrome.wait()
        self.assertEqual(
            [command[-2:] for command in self.commands(popen)],
            [
                ["--no-startup-window", "--remote-debugging-pipe"],
                [f"--app={APP_URL}", "--remote-debugging-pipe"],
            ],
        )
        self.assertEqual(
            self.events, ["start windowless", "start window", "wait windowless", "wait window"]
        )
        self.assertFalse(self.page.exists())

    def test_each_chrome_of_a_window_gets_a_hook_of_the_app(self):
        with (
            mock.patch.object(browser, "is_wsl", return_value=False),
            mock.patch.object(browser.subprocess, "Popen", self.fake_popen()),
            mock.patch.object(browser, "start_link_hook") as start_link_hook,
        ):
            self.open_window(self.prepare_launcher(wsl=False))
        self.close_pipes_after_the_test(start_link_hook)
        self.assertEqual(
            [call.kwargs["app_url"] for call in start_link_hook.call_args_list],
            [APP_URL, APP_URL],
        )

    def test_the_chrome_with_the_window_starts_after_the_wait_for_all_hooks(self):
        hook_works = self.all_hooks_work.add_event()
        popen = self.fake_popen()
        wait = self.all_hooks_work.wait
        events_before_the_wait = []

        def record_and_let_the_hook_work(*, timeout_in_seconds):
            events_before_the_wait.extend(self.events)
            hook_works.set()
            return wait(timeout_in_seconds=timeout_in_seconds)

        with (
            mock.patch.object(browser, "is_wsl", return_value=False),
            mock.patch.object(browser.subprocess, "Popen", popen),
            mock.patch.object(browser, "start_link_hook") as start_link_hook,
            mock.patch.object(self.all_hooks_work, "wait", record_and_let_the_hook_work),
        ):
            self.open_window(self.prepare_launcher(wsl=False))
        self.close_pipes_after_the_test(start_link_hook)
        self.assertEqual(events_before_the_wait, ["start windowless"])
        self.assertEqual(self.events, ["start windowless", "start window"])

    def test_no_window_starts_when_a_hook_does_not_work_in_time(self):
        held = []
        with (
            mock.patch.object(browser, "is_wsl", return_value=False),
            mock.patch.object(browser.subprocess, "Popen", self.fake_popen()),
            mock.patch.object(browser, "start_link_hook") as start_link_hook,
            mock.patch.object(self.all_hooks_work, "wait", return_value=False) as wait,
            self.assertRaisesRegex(
                CommandError,
                "normalbox opened no window of my-ws after a wait of"
                f" {_HOOK_WAIT_TIMEOUT_IN_SEC} seconds."
                " A Chrome of the workspace runs without a working link hook.",
            ),
        ):
            self.window_opener_of(self.prepare_launcher(wsl=False)).run(hold=held.append)
        self.close_pipes_after_the_test(start_link_hook)
        wait.assert_called_once_with(timeout_in_seconds=_HOOK_WAIT_TIMEOUT_IN_SEC)
        self.assertEqual(self.events, ["start windowless"])
        self.assertEqual(held, [mock.ANY])

    def test_no_window_starts_when_the_chrome_without_a_window_is_refused(self):
        with (
            mock.patch.object(browser, "is_wsl", return_value=False),
            mock.patch.object(browser.subprocess, "Popen", self.fake_popen()),
            mock.patch.object(browser, "start_link_hook") as start_link_hook,
            self.assertRaisesRegex(CommandError, "my-ws is stopping"),
        ):
            self.window_opener_of(self.prepare_launcher(wsl=False)).run(
                hold=mock.Mock(side_effect=CommandError("my-ws is stopping"))
            )
        self.close_pipes_after_the_test(start_link_hook)
        self.assertEqual(self.events, ["start windowless"])

    def test_the_window_opens_after_headless_chrome_exits(self):
        self.run_chrome_with_link_hook(wsl=False)
        self.assertEqual(
            self.events,
            [
                "start headless",
                "wait headless",
                "start windowless",
                "start window",
                "wait windowless",
                "wait window",
            ],
        )
        self.assertEqual(self.processes["headless"].timeouts, [60])

    def test_reports_headless_chrome_that_fails_and_removes_the_page(self):
        with self.assertRaisesRegex(CommandError, "headless '.*chrome' exited with status 3"):
            self.run_chrome_with_link_hook(wsl=False, headless_waits=(3,))
        self.assertEqual(self.events, ["start headless", "wait headless"])
        self.assertFalse(self.page.exists())

    def test_stops_headless_chrome_that_does_not_exit_or_is_interrupted(self):
        cases = {
            "timeout": (
                subprocess.TimeoutExpired("chrome", 60),
                CommandError,
                "headless '.*chrome' did not exit in 60 seconds",
            ),
            "interrupt": (KeyboardInterrupt(), KeyboardInterrupt, ""),
        }
        for label, (error, raised, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(raised, message):
                self.run_chrome_with_link_hook(wsl=False, headless_waits=(error, KILLED_STATUS))
            self.assertEqual(
                self.events,
                ["start headless", "wait headless", "kill headless", "wait headless"],
            )
            self.assertFalse(self.page.exists())

    def test_the_page_stays_for_the_browser_that_opens_it_later(self):
        self.run_chrome_with_link_hook(wsl=False)
        self.assertTrue(self.page.exists())

    def test_reports_a_browser_that_cannot_start_and_removes_the_page(self):
        windows = _FakeWindows(base=self.base)
        for wsl in (True, False):
            with (
                self.subTest(wsl=wsl),
                mock.patch.object(browser.shutil, "which", side_effect=windows.which),
                mock.patch.object(browser.subprocess, "run", side_effect=windows.run),
                self.assertRaisesRegex(
                    CommandError, "cannot start '.*chrome': no file. Set NORMALBOX_CHROME"
                ),
            ):
                self.run_chrome_with_link_hook(
                    wsl=wsl, popen_errors={"headless": FileNotFoundError("no file")}
                )
            self.assertFalse(self.page.exists())

    def test_reports_a_browser_that_fails(self):
        with self.assertRaisesRegex(CommandError, "chrome' exited with status 21"):
            self.run_chrome_with_link_hook(wsl=False, window_exit_status=21)

    def test_linux_finds_chrome_on_the_path(self):
        os.environ.pop("NORMALBOX_CHROME")
        found = {"chromium": "/usr/bin/chromium"}
        with mock.patch.object(browser.shutil, "which", side_effect=found.get):
            popen = self.run_chrome_with_link_hook(wsl=False)
        self.assertEqual({command[0] for command in self.commands(popen)}, {"/usr/bin/chromium"})

    def test_linux_reports_that_no_chrome_is_found(self):
        os.environ.pop("NORMALBOX_CHROME")
        with (
            mock.patch.object(browser.shutil, "which", return_value=None),
            self.assertRaisesRegex(CommandError, "no Chrome or Chromium is found"),
        ):
            self.run_chrome_with_link_hook(wsl=False)
        self.assertFalse(self.page.exists())

    def test_wsl_puts_the_profile_in_local_app_data(self):
        windows = _FakeWindows(base=self.base, variables={"LOCALAPPDATA": "D:\\Users\\坂原\\Local"})
        popen = self.run_wsl(windows)
        self.assertIn(
            "--user-data-dir=D:\\Users\\坂原\\Local\\normalbox\\my-ws", self.commands(popen)[0]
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
                    base=self.base,
                    variables={name: base},
                    linux_paths={f"{base}\\Google\\Chrome\\Application\\chrome.exe": str(chrome)},
                )
                with mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}):
                    popen = self.run_wsl(windows)
                self.assertEqual(self.commands(popen)[0][0], str(chrome))
                self.assertEqual(popen.call_args_list[0].kwargs["cwd"], str(chrome.parent))

    def test_wsl_reports_that_no_chrome_is_found(self):
        os.environ.pop("NORMALBOX_CHROME")
        # wslpath rejects the first path, and the file of the second is missing.
        windows = _FakeWindows(
            base=self.base,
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
                base=self.base, variables={"ProgramFiles": "C:\\P"}, wslpath_cannot_run=error
            )
            with (
                self.subTest(label),
                self.assertRaisesRegex(
                    CommandError,
                    r"cannot convert 'C:\\\\P\\\\.*' to a WSL path.*Set NORMALBOX_CHROME",
                ),
            ):
                self.run_wsl(windows)
            self.assertFalse(self.page.exists())

    def test_wsl_reads_each_variable_of_windows_once(self):
        os.environ.pop("NORMALBOX_CHROME")
        chrome = self.base / "chrome.exe"
        chrome.write_text("")
        windows = _FakeWindows(
            base=self.base,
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
                self.run_wsl(_FakeWindows(base=self.base, **case))
            self.assertFalse(self.page.exists())

    def test_wsl_gives_the_wsl_path_of_the_profile_root_to_the_check(self):
        linux_root = self.base / "profiles"
        windows = _FakeWindows(base=self.base, linux_paths={"C:\\p": str(linux_root)})
        with mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}):
            popen = self.run_wsl(windows)
        self.check_profile_root.assert_called_once_with(linux_root)
        self.assertIn("--user-data-dir=C:\\p\\my-ws", self.commands(popen)[0])

    def test_wsl_starts_no_chrome_when_the_check_refuses_the_profile_root(self):
        self.check_profile_root.side_effect = CommandError("refused")
        with (
            mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}),
            self.assertRaisesRegex(
                CommandError,
                r"^cannot use the profile root 'C:\\\\p': refused\."
                r" Set NORMALBOX_PROFILE_ROOT\.$",
            ),
        ):
            self.run_wsl(_FakeWindows(base=self.base))
        self.assertFalse(self.page.exists())

    def test_wsl_rejects_a_profile_root_that_wslpath_cannot_convert(self):
        def reject(command, **kwargs):
            raise subprocess.CalledProcessError(1, command)

        with (
            mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}),
            mock.patch.object(browser.shutil, "which", return_value=None),
            mock.patch.object(browser.subprocess, "run", side_effect=reject),
            self.assertRaisesRegex(
                CommandError,
                r"cannot convert the profile root 'C:\\\\p' to a WSL path\."
                r" Set NORMALBOX_PROFILE_ROOT\.$",
            ),
        ):
            self.run_chrome_with_link_hook(wsl=True)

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
                self.run_wsl(_FakeWindows(base=self.base))
            self.assertFalse(self.page.exists())

    def test_wsl_reports_a_page_without_a_windows_path(self):
        cases = {
            "failed": (
                {"unconvertible_paths": (str(self.page),)},
                "cannot convert '.*' to a Windows path",
            ),
            "relative": (
                {"unc": "x\\launch.html"},
                "cannot convert 'x\\\\\\\\launch.html' to a file URL",
            ),
        }
        for label, (case, message) in cases.items():
            with (
                self.subTest(label),
                mock.patch.dict(os.environ, {"NORMALBOX_PROFILE_ROOT": "C:\\p"}),
                self.assertRaisesRegex(CommandError, message),
            ):
                self.run_wsl(_FakeWindows(base=self.base, **case))
            self.assertFalse(self.page.exists())

    def test_remove_launch_page_deletes_the_page(self):
        self.run_chrome_with_link_hook(wsl=False)
        browser.remove_launch_page(self.ws)
        self.assertFalse(self.page.exists())

    def test_remove_launch_page_accepts_a_missing_page(self):
        browser.remove_launch_page(self.ws)


class ChromeWithLinkHookTest(unittest.TestCase):
    def make_chrome_with_link_hook(self, *, exits_in_time=True):
        self.process = mock.Mock()
        if not exits_in_time:
            self.process.wait.side_effect = subprocess.TimeoutExpired("chrome", 10)
        self.piped_chrome = mock.MagicMock(process=self.process)
        self.send_command = mock.Mock()
        self.warnings = []
        return browser.ChromeWithLinkHook(
            piped_chrome=self.piped_chrome,
            send_command=self.send_command,
            warn=self.warnings.append,
        )

    def test_close_asks_running_chrome_to_close_and_waits(self):
        chrome = self.make_chrome_with_link_hook()
        self.assertTrue(chrome.close(timeout_in_seconds=10))
        self.assertEqual(self.send_command.call_args.args, ("Browser.close",))
        self.process.wait.assert_called_once_with(timeout=10)
        self.process.kill.assert_not_called()

    def test_close_warns_when_chrome_rejects_the_request(self):
        self.make_chrome_with_link_hook().close(timeout_in_seconds=10)
        report = self.send_command.call_args.kwargs["then"]
        report({"id": 1, "error": {"message": "no"}})
        self.assertEqual(self.warnings, ["Chrome rejected the command that closes it: 'no'"])

    def test_close_ends_chrome_that_does_not_exit_in_time(self):
        chrome = self.make_chrome_with_link_hook(exits_in_time=False)
        self.assertFalse(chrome.close(timeout_in_seconds=10))
        self.process.kill.assert_called_once_with()

    def test_close_waits_when_the_pipe_is_broken(self):
        chrome = self.make_chrome_with_link_hook()
        self.send_command.side_effect = BrokenPipeError()
        self.assertTrue(chrome.close(timeout_in_seconds=10))
        self.process.wait.assert_called_once_with(timeout=10)
        self.assertEqual(self.warnings, [])

    def test_close_warns_about_a_request_that_cannot_be_sent(self):
        chrome = self.make_chrome_with_link_hook(exits_in_time=False)
        self.send_command.side_effect = OSError("write failed")
        self.assertFalse(chrome.close(timeout_in_seconds=10))
        self.assertEqual(self.warnings, ["cannot ask Chrome to close: write failed"])
        self.process.kill.assert_called_once_with()

    def test_close_ends_chrome_when_the_request_fails_unexpectedly(self):
        chrome = self.make_chrome_with_link_hook()
        self.send_command.side_effect = ValueError("bad state")
        with self.assertRaisesRegex(ValueError, "bad state"):
            chrome.close(timeout_in_seconds=10)
        self.process.kill.assert_called_once_with()

    def test_close_ends_chrome_when_the_wait_fails_unexpectedly(self):
        chrome = self.make_chrome_with_link_hook()
        self.process.wait.side_effect = ValueError("bad state")
        with self.assertRaisesRegex(ValueError, "bad state"):
            chrome.close(timeout_in_seconds=10)
        self.process.kill.assert_called_once_with()

    def test_wait_reports_chrome_that_fails_and_releases_the_start(self):
        chrome = self.make_chrome_with_link_hook()
        self.process.wait.return_value = 21
        self.piped_chrome.describe_exit.return_value = "chrome exited with status 21"
        with self.assertRaisesRegex(CommandError, "chrome exited with status 21"):
            chrome.wait()
        self.piped_chrome.__exit__.assert_called_once()


_PIPE_ECHO = TESTS_ROOT / "browser" / "pipe-echo.py"


class FdPipeTest(unittest.TestCase):
    def test_gives_the_pipe_to_the_fds_3_and_4(self):
        echo = browser._FdPipedChrome.start([sys.executable, str(_PIPE_ECHO)])
        echo.to_chrome.write(b"ping")
        echo.to_chrome.flush()
        self.assertEqual(echo.process.wait(), 0)
        # The pipe ends when the process exits, because only the process
        # had the other ends.
        self.assertEqual(echo.from_chrome.read(), b"--remote-debugging-pipe ping")
        echo.from_chrome.close()
        echo.to_chrome.close()

    def test_reports_a_command_that_cannot_start(self):
        with self.assertRaisesRegex(CommandError, "cannot start '/nonexistent'"):
            browser._FdPipedChrome.start(["/nonexistent"])

    def test_a_start_without_the_second_pipe_leaves_no_descriptor_open(self):
        real_pipe = os.pipe
        earlier_calls = itertools.count()

        def open_first_pipe_only():
            if next(earlier_calls):
                raise OSError("no more files")
            return real_pipe()

        descriptors_before = set(os.listdir("/proc/self/fd"))
        with (
            mock.patch("os.pipe", side_effect=open_first_pipe_only),
            self.assertRaisesRegex(OSError, "no more files"),
        ):
            browser._FdPipedChrome.start(["chrome"])
        self.assertEqual(set(os.listdir("/proc/self/fd")), descriptors_before)

    def test_a_start_without_a_buffered_writer_leaves_no_descriptor_open(self):
        descriptors_before = set(os.listdir("/proc/self/fd"))
        with (
            mock.patch.multiple(
                browser, BufferedWriter=mock.Mock(side_effect=MemoryError), subprocess=mock.DEFAULT
            ),
            self.assertRaises(MemoryError),
        ):
            browser._FdPipedChrome.start(["chrome"])
        self.assertEqual(set(os.listdir("/proc/self/fd")), descriptors_before)

    def test_a_start_without_a_buffered_writer_ends_its_process(self):
        with (
            mock.patch.multiple(
                browser, BufferedWriter=mock.Mock(side_effect=MemoryError), subprocess=mock.DEFAULT
            ) as mocks,
            self.assertRaises(MemoryError),
        ):
            browser._FdPipedChrome.start(["chrome"])
        process = mocks["subprocess"].Popen.return_value
        self.assertEqual(process.mock_calls, [mock.call.kill(), mock.call.wait()])


if __name__ == "__main__":
    unittest.main()
