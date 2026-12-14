"""Opens the app in a window of Chrome in app mode, with a profile per workspace.

Each workspace gets its own profile. A Chrome that starts with a profile in
use gives its request to the Chrome that runs, as AppWindowOpener
describes, and that Chrome has the proxy of 1 workspace.

Other users of the host can read the arguments of a process. So Chrome
must get the URL that gives the token to the app only from a page that
only the Unix user of the host can read. The page is beside the token
file. Headless Chrome opens the page first, and the page navigates Chrome
to that URL. The app stores the token in a cookie of the profile. Then the
window opens the app without the token. On WSL, the page is private only
when Windows reads it as the Unix user that runs normalbox.

The window cannot open the page itself. On VS Code 1.148.0, the cookie has
SameSite=Strict, and VS Code redirects the URL with the token. A
navigation that starts on a file page is cross-site, so Chrome sends no
cookie after the redirect, even when the page is reloaded. This was
observed with Chrome 158 on Linux and with Chrome 158.0.8127.88 on
Windows.
"""

import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from io import BufferedReader, BufferedWriter
from pathlib import Path, PureWindowsPath
from typing import IO, Self

from . import HOSTTOOLS_DIR_NAME, chrome_bridge, wsl_interop
from .app_endpoint import AppEndpoint
from .devtools_pipe import CommandSender, Message
from .errors import CommandError
from .event_conjunction import EventConjunction
from .features.base import App
from .file_descriptors import wrap_descriptor_pair
from .files import PRIVATE_FILE_MODE, make_private_directory, write_atomically
from .hosttools_dirs import hosttools_data_dir
from .link_hook import start_link_hook
from .terminal_text import quote_untrusted_path
from .workspace import Workspace

LAUNCH_PAGE_NAME = "launch.html"

_CHROME_VAR = "NORMALBOX_CHROME"
_PROFILE_ROOT_VAR = "NORMALBOX_PROFILE_ROOT"

# The system drive and the mount point of a drive in WSL vary, so the
# directories come from Windows.
_WINDOWS_CHROME_BASES = ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
_WINDOWS_CHROME_PATH = "Google\\Chrome\\Application\\chrome.exe"

_LINUX_CHROMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
_CAPTURE_TIMEOUT_IN_SEC = 30

# VS Code 1.148.0 takes its language from the first entry of
# Accept-Language when no language is chosen in VS Code, and it shows a
# mix of languages for a language without a language pack.
_ACCEPT_LANGUAGE = "en-US"

_PROFILE_SETUP_VIRTUAL_TIME_IN_MS = 10_000
_PROFILE_SETUP_TIMEOUT_IN_SEC = 60

# The bridge terminates Chrome of Windows 10 seconds after its input ends
# (CloseTimeoutInMs in chrome-bridge.cs), and then exits. The timeout is
# longer, so that normalbox does not terminate a bridge that is terminating
# Chrome.
_EXIT_AFTER_HOOK_TIMEOUT_IN_SEC = 15

_HOOK_WAIT_TIMEOUT_IN_SEC = 30

_NO_WINDOW_SWITCH = "--no-startup-window"

# A debugging port would be reachable from the box, so Chrome gets a pipe.
# Chrome reads the DevTools pipe from fd 3 and writes it to fd 4
# (--remote-debugging-pipe in the Chromium source).
_PIPE_SWITCH = "--remote-debugging-pipe"
_CHROME_READ_FD = 3
_CHROME_WRITE_FD = 4
MISSING_LINK_HOOK_EXPLANATION = (
    "A Chrome of the workspace runs without a working link hook. The possible causes are the"
    " following: Chrome has not yet accepted the commands of the link hook, the policy"
    " RemoteDebuggingAllowed of Chrome is false, or the link hook stopped."
)


def is_wsl() -> bool:
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in Path("/proc/sys/kernel/osrelease").read_text().lower()
    except OSError:
        return False


def launch_page_path(ws: Workspace) -> Path:
    return ws.runtime_dir / LAUNCH_PAGE_NAME


def build_orphan_window_warning(name: str) -> str:
    """Returns the warning about the windows of the app of the workspace `name` that remain.

    A window of the profile that outlives the Chrome process that started it
    has no link hook, so a page of the box could open a link in the profile.
    """
    return (
        f"Close any window of the app of {name} that remains, because no link hook handles"
        " its links."
    )


def remove_launch_page(ws: Workspace) -> None:
    launch_page_path(ws).unlink(missing_ok=True)


def _render_launch_page(target_url: str) -> str:
    literal = json.dumps(target_url).replace("<", "\\u003c")
    return (
        f'<!doctype html>\n<meta charset="utf-8">\n<script>location.replace({literal});</script>\n'
    )


def _capture_stdout(*, command: list[str], cwd: str | None = None) -> bytes:
    return subprocess.run(
        command, cwd=cwd, capture_output=True, check=True, timeout=_CAPTURE_TIMEOUT_IN_SEC
    ).stdout


def _read_windows_variable(name: str) -> str | None:
    # By default, WSL adds the PATH of Windows to its own PATH
    # (`appendWindowsPath` in "Advanced settings configuration in WSL"), so
    # cmd.exe is found in the system directory of Windows, on any drive.
    cmd = shutil.which("cmd.exe")
    if cmd is None:
        raise CommandError(f"cmd.exe is not found, so %{name}% cannot be read")
    try:
        # /u makes cmd.exe write UTF-16LE (`cmd /?`). Without it, cmd.exe
        # writes the code page of the console, and a user name outside ASCII
        # would not decode.
        output = _capture_stdout(
            command=[cmd, "/d", "/u", "/c", f"echo %{name}%"],
            cwd=wsl_interop.start_directory_of(cmd),
        )
        value = output.decode("utf-16-le").strip()
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as run_error:
        raise CommandError(f"cannot read %{name}% from Windows: {run_error}") from None
    # cmd.exe prints the name itself when the variable is not set.
    if not value or value == f"%{name}%":
        return None
    return value


class _WindowsVariableReader:
    def __init__(self) -> None:
        self._values: dict[str, str | None] = {}

    def read(self, name: str) -> str | None:
        if name not in self._values:
            self._values[name] = _read_windows_variable(name)
        return self._values[name]


def _convert_to_linux_path(windows_path: str) -> str | None:
    try:
        return _capture_stdout(command=["wslpath", "-u", windows_path]).decode().strip()
    # A path that wslpath rejects is skipped like a missing file.
    except subprocess.CalledProcessError:
        return None
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as run_error:
        raise CommandError(
            f"cannot convert {quote_untrusted_path(windows_path)} to a WSL path: {run_error}"
        ) from None


def _find_windows_chrome(reader: _WindowsVariableReader) -> str:
    for base_name in _WINDOWS_CHROME_BASES:
        base = reader.read(base_name)
        if base is None:
            continue
        chrome = _convert_to_linux_path(f"{base}\\{_WINDOWS_CHROME_PATH}")
        if chrome is not None and os.path.isfile(chrome):
            return chrome
    places = ", ".join(f"%{name}%" for name in _WINDOWS_CHROME_BASES)
    raise CommandError(f"Chrome is not found in {places}")


def _convert_to_windows_path(path: str) -> str:
    try:
        return _capture_stdout(command=["wslpath", "-w", path]).decode().strip()
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as convert_error:
        raise CommandError(
            f"cannot convert {quote_untrusted_path(path)} to a Windows path: {convert_error}"
        ) from None


def _convert_to_windows_file_url(path: Path) -> str:
    windows_path = _convert_to_windows_path(os.fspath(path))
    try:
        return PureWindowsPath(windows_path).as_uri()
    except ValueError as convert_error:
        raise CommandError(
            f"cannot convert {quote_untrusted_path(windows_path)} to a file URL: {convert_error}"
        ) from None


def _build_chrome_start_error(*, program: str, start_error: Exception) -> CommandError:
    return CommandError(
        f"cannot start {quote_untrusted_path(program)}: {start_error}. Set {_CHROME_VAR}."
    )


@dataclass(frozen=True, kw_only=True)
class _ChromeWithDevToolsPipe(ABC):
    """A started Chrome and its DevTools pipe.

    The with block releases the resources of the start other than the pipe,
    so that the caller does not need to know the platform. The with block does
    not close `from_chrome` and `to_chrome`, because the reader of the pipe
    owns them.
    """

    executable: str
    process: subprocess.Popen
    from_chrome: BufferedReader
    to_chrome: BufferedWriter

    @classmethod
    @abstractmethod
    def start(cls, command: list[str]) -> Self:
        """Starts `command` with a DevTools pipe that this method adds to it.

        Raises CommandError when the command cannot start. No process of
        `command` runs when the method raises an exception.
        """

    def describe_exit(self, status: int) -> str:
        return f"{quote_untrusted_path(self.executable)} exited with status {status}"

    def __enter__(self) -> Self:
        return self

    @abstractmethod
    def __exit__(self, *exception: object) -> None: ...


@dataclass(frozen=True, kw_only=True)
class _FdPipedChrome(_ChromeWithDevToolsPipe):
    @classmethod
    def start(cls, command: list[str]) -> Self:
        to_chrome_read, to_chrome_write = os.pipe()
        try:
            from_chrome_read, from_chrome_write = os.pipe()
        except BaseException:
            os.close(to_chrome_read)
            os.close(to_chrome_write)
            raise
        chrome_ends = []
        try:
            # The ends of Chrome move above fd 4. Otherwise the dup2 of one end
            # onto fd 3 could replace the other end before its own dup2.
            for end in (to_chrome_read, from_chrome_write):
                chrome_ends.append(fcntl.fcntl(end, fcntl.F_DUPFD_CLOEXEC, _CHROME_WRITE_FD + 1))
            chrome_read, chrome_write = chrome_ends

            def map_pipe() -> None:
                os.dup2(chrome_read, _CHROME_READ_FD)
                os.dup2(chrome_write, _CHROME_WRITE_FD)

            try:
                process = subprocess.Popen(
                    [*command, _PIPE_SWITCH],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    pass_fds=(_CHROME_READ_FD, _CHROME_WRITE_FD),
                    preexec_fn=map_pipe,
                )
            except (OSError, subprocess.SubprocessError) as start_error:
                raise _build_chrome_start_error(
                    program=command[0], start_error=start_error
                ) from None
        except BaseException:
            os.close(to_chrome_write)
            os.close(from_chrome_read)
            raise
        finally:
            # Only Chrome keeps its ends, so that the pipe ends when Chrome
            # exits.
            for end in (to_chrome_read, from_chrome_write, *chrome_ends):
                os.close(end)
        try:
            raw_from_chrome, raw_to_chrome = wrap_descriptor_pair(from_chrome_read, to_chrome_write)
            try:
                from_chrome = BufferedReader(raw_from_chrome)
                to_chrome = BufferedWriter(raw_to_chrome)
            except BaseException:
                raw_to_chrome.close()
                raw_from_chrome.close()
                raise
        except BaseException:
            process.kill()
            process.wait()
            raise
        return cls(
            executable=command[0], process=process, from_chrome=from_chrome, to_chrome=to_chrome
        )

    def __exit__(self, *exception: object) -> None:
        # The start keeps no resource other than the pipe.
        pass


@dataclass(frozen=True, kw_only=True)
class _BridgedChrome(_ChromeWithDevToolsPipe):
    bridge_errors: IO[bytes]

    @classmethod
    def start(cls, command: list[str]) -> Self:
        powershell = shutil.which("powershell.exe")
        if powershell is None:
            raise CommandError(
                "powershell.exe is not found, so Chrome cannot start with the link hook"
            )
        script = chrome_bridge.compose_script(
            chrome_path=_convert_to_windows_path(command[0]), arguments=command[1:]
        )
        bridge_errors = tempfile.TemporaryFile()  # noqa: SIM115 (the with block of the result closes it)
        try:
            process = subprocess.Popen(
                chrome_bridge.build_powershell_command(powershell=powershell, script=script),
                cwd=wsl_interop.start_directory_of(powershell),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=bridge_errors,
            )
        except OSError as start_error:
            bridge_errors.close()
            raise CommandError(
                f"cannot start {quote_untrusted_path(powershell)}: {start_error}"
            ) from None
        return cls(
            executable=command[0],
            process=process,
            from_chrome=process.stdout,
            to_chrome=process.stdin,
            bridge_errors=bridge_errors,
        )

    def describe_exit(self, status: int) -> str:
        # Chrome has no standard error, so a text means that the bridge itself
        # failed, and that the status is the status of the bridge.
        self.bridge_errors.seek(0)
        text = self.bridge_errors.read().decode(errors="replace").strip()
        if text:
            return (
                f"the bridge of {quote_untrusted_path(self.executable)} exited with status"
                f" {status}: {text}"
            )
        return super().describe_exit(status)

    def __exit__(self, *exception: object) -> None:
        self.bridge_errors.close()


@dataclass(frozen=True, kw_only=True)
class ChromeLauncher:
    """Starts the Chrome of this platform with the profile of a workspace.

    A launcher can start Chrome many times without a search for Chrome.
    """

    ws: Workspace
    endpoint: AppEndpoint
    executable: str
    user_data_dir: str
    cwd: str | None
    to_file_url: Callable[[Path], str]
    chrome_class: type[_ChromeWithDevToolsPipe]

    def _build_command(self, args: tuple[str, ...]) -> list[str]:
        return [
            self.executable,
            f"--user-data-dir={self.user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            # The box can read the clipboard of the host through the app when
            # Chrome gives the app the permission. A paste by the user needs
            # no permission.
            "--deny-permission-prompts",
            f"--proxy-server={self.endpoint.gateway_url}",
            # Without this rule, Chrome uses no proxy for a name under
            # localhost ("Proxy support in Chrome" of Chromium 158.0.8127.107,
            # https://chromium.googlesource.com/chromium/src/+/refs/tags/158.0.8127.107/net/docs/proxy.md).
            # The name of the app is such a name.
            "--proxy-bypass-list=<-loopback>",
            # An HTTP proxy relays no UDP packet, so WebRTC would send its
            # UDP packets without the gateway, also to the loopback interface
            # of the host.
            "--webrtc-ip-handling-policy=disable_non_proxied_udp",
            # After a page changes to a document that Chrome rendered in
            # advance, the requests of the page have a frame id that is not
            # the target id of the page, and the link hook loads their
            # documents as the documents of a frame inside a page (Chrome 159
            # on Linux). While the feature Prerender2 is disabled, Chrome
            # renders no page in advance
            # (PrerenderHostRegistry::CreateAndStartHost in
            # content/browser/preloading/prerender/prerender_host_registry.cc
            # of Chromium 158.0.8127.107).
            "--disable-features=Prerender2",
            *args,
        ]

    def start_without_pipe(self, *args: str) -> subprocess.Popen:
        """Starts Chrome with the profile and `args`, without a DevTools pipe.

        On WSL, Chrome of Windows starts directly through the interop of WSL,
        because only a pipe needs the bridge in Windows.
        """
        command = self._build_command(args)
        try:
            # The output of Chrome would mix with the messages of normalbox
            # in the terminal, so a failure is reported only through the exit
            # status.
            return subprocess.Popen(
                command,
                cwd=self.cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as start_error:
            raise _build_chrome_start_error(
                program=self.executable, start_error=start_error
            ) from None

    def start_with_pipe(self, *args: str) -> _ChromeWithDevToolsPipe:
        return self.chrome_class.start(self._build_command(args))


def _with_hint(*, error: CommandError, variable: str) -> CommandError:
    return CommandError(f"{error}. Set {variable}.")


def prepare_wsl_launcher(
    ws: Workspace, *, endpoint: AppEndpoint, check_profile_root: Callable[[Path], None]
) -> ChromeLauncher:
    """Returns the launcher of the Chrome of Windows with the profile of `ws`.

    Each Chrome of the launcher opens the app at `endpoint`. The search
    starts cmd.exe for each variable of Windows that it reads.

    `check_profile_root` receives the WSL path of the directory of Windows
    that holds the Chrome profiles of the workspaces. `check_profile_root`
    must raise CommandError to refuse the directory.
    """
    reader = _WindowsVariableReader()
    executable = os.environ.get(_CHROME_VAR)
    if not executable:
        try:
            executable = _find_windows_chrome(reader)
        except CommandError as find_error:
            raise _with_hint(error=find_error, variable=_CHROME_VAR) from None
    root = os.environ.get(_PROFILE_ROOT_VAR)
    if not root:
        try:
            local_app_data = reader.read("LOCALAPPDATA")
        except CommandError as read_error:
            raise _with_hint(error=read_error, variable=_PROFILE_ROOT_VAR) from None
        if local_app_data is None:
            raise _with_hint(
                error=CommandError("%LOCALAPPDATA% is not set"), variable=_PROFILE_ROOT_VAR
            )
        root = f"{local_app_data}\\{HOSTTOOLS_DIR_NAME}"
    # A Windows file name cannot hold a quote, so a quote is a mistake, such
    # as the quotes that "Copy as path" of Explorer adds.
    if '"' in root:
        raise CommandError(f"the profile root {quote_untrusted_path(root)} must not contain quotes")
    # chrome.exe reads the path as a Windows path. The default under
    # %LOCALAPPDATA% has a drive letter, and no other form is needed.
    if not re.match(r"[A-Za-z]:\\", root):
        raise CommandError(
            f"the profile root {quote_untrusted_path(root)} must be a path on a Windows drive,"
            " such as C:\\..."
        )
    linux_root = _convert_to_linux_path(root)
    if linux_root is None:
        raise _with_hint(
            error=CommandError(
                f"cannot convert the profile root {quote_untrusted_path(root)} to a WSL path"
            ),
            variable=_PROFILE_ROOT_VAR,
        )
    try:
        check_profile_root(Path(linux_root))
    except CommandError as check_error:
        raise _with_hint(
            error=CommandError(
                f"cannot use the profile root {quote_untrusted_path(root)}: {check_error}"
            ),
            variable=_PROFILE_ROOT_VAR,
        ) from None
    return ChromeLauncher(
        ws=ws,
        endpoint=endpoint,
        executable=executable,
        user_data_dir=f"{root}\\{ws.name}",
        cwd=wsl_interop.start_directory_of(executable),
        to_file_url=_convert_to_windows_file_url,
        chrome_class=_BridgedChrome,
    )


def prepare_native_launcher(ws: Workspace, *, endpoint: AppEndpoint) -> ChromeLauncher:
    """Returns the launcher of the Chrome of Linux with the profile of `ws`.

    Each Chrome of the launcher opens the app at `endpoint`.
    """
    executable = os.environ.get(_CHROME_VAR) or next(
        (path for path in map(shutil.which, _LINUX_CHROMES) if path), None
    )
    if not executable:
        raise CommandError(f"no Chrome or Chromium is found. Set {_CHROME_VAR}.")
    # The profile keeps the token cookie of the app.
    profile = hosttools_data_dir() / ws.name / "chrome"
    make_private_directory(profile)
    return ChromeLauncher(
        ws=ws,
        endpoint=endpoint,
        executable=executable,
        user_data_dir=os.fspath(profile),
        cwd=None,
        to_file_url=Path.as_uri,
        chrome_class=_FdPipedChrome,
    )


def _run_headless_chrome(*, launcher: ChromeLauncher, page_url: str) -> None:
    """Opens `page_url` in headless Chrome, so that the profile gets the token and the language."""
    process = launcher.start_without_pipe(
        "--headless",
        # The switch sets the languages of the profile when this step creates
        # the profile, and the window then asks the app for English. On
        # Windows with Chrome 158.0.8127.88, VS Code was in English for a
        # profile that this step created.
        # NOTE: The switch does not fix an existing profile. For a profile
        # whose intl.selected_languages started with ja, the switch changed
        # only intl.accept_languages, and VS Code stayed in Japanese.
        f"--accept-lang={_ACCEPT_LANGUAGE}",
        # Without this budget, headless Chrome 158 on Linux kept running. With
        # the budget, Chrome exited after the virtual time, and the profile
        # kept the cookie.
        f"--virtual-time-budget={_PROFILE_SETUP_VIRTUAL_TIME_IN_MS}",
        page_url,
    )
    try:
        status = process.wait(timeout=_PROFILE_SETUP_TIMEOUT_IN_SEC)
    except subprocess.TimeoutExpired:
        raise CommandError(
            f"headless {quote_untrusted_path(launcher.executable)} did not exit in"
            f" {_PROFILE_SETUP_TIMEOUT_IN_SEC} seconds"
        ) from None
    finally:
        # Chrome must exit before this function returns, also after a timeout
        # or a stop request. Otherwise a later Chrome of the profile would
        # send its request to this Chrome.
        if process.poll() is None:
            process.kill()
            process.wait()
    # Headless Chrome exits with 21 (CHROME_RESULT_CODE_PROFILE_IN_USE) while
    # a Chrome of the profile runs, because the running Chrome drops the
    # request of a headless Chrome (ProcessSingletonNotificationCallback in
    # chrome/browser/chrome_browser_main.cc at the tags 158.0.8127.107 and
    # 159.0.8154.33).
    if status != 0:
        raise CommandError(
            f"headless {quote_untrusted_path(launcher.executable)} exited with status {status}"
        )


def _terminate_chrome_unless_it_exits(
    piped_chrome: _ChromeWithDevToolsPipe, *, warn: Callable[[str], None]
) -> None:
    try:
        piped_chrome.process.wait(timeout=_EXIT_AFTER_HOOK_TIMEOUT_IN_SEC)
    except subprocess.TimeoutExpired:
        warn(
            f"{quote_untrusted_path(piped_chrome.executable)} did not exit in"
            f" {_EXIT_AFTER_HOOK_TIMEOUT_IN_SEC} seconds after the link hook died, so normalbox"
            " terminated its process"
        )
        piped_chrome.process.kill()


def _build_app_switch(url: str) -> str:
    return f"--app={url}"


class ChromeWithLinkHook:
    """A Chrome process with a link hook on its pipe, and the sending side of the pipe.

    The process can be the Chrome that shows the windows of the profile, or
    a Chrome that gives its request to such a Chrome and exits.
    """

    def __init__(
        self,
        *,
        piped_chrome: _ChromeWithDevToolsPipe,
        send_command: CommandSender,
        warn: Callable[[str], None],
    ) -> None:
        self._piped_chrome = piped_chrome
        self._send_command = send_command
        self._warn = warn

    def _report_rejected_close(self, reply: Message) -> None:
        if "error" in reply:
            message = reply["error"].get("message")
            self._warn(f"Chrome rejected the command that closes it: {message!r}")

    def wait(self) -> None:
        with self._piped_chrome:
            status = self._piped_chrome.process.wait()
            if status != 0:
                raise CommandError(self._piped_chrome.describe_exit(status))

    def close(self, *, timeout_in_seconds: float) -> bool:
        """Asks Chrome to close its windows, and ends the process when it does not exit in time.

        Returns whether Chrome exited in time. Warns when the request cannot
        be sent for a reason other than a broken pipe. Ends the process before
        it raises any exception. Any thread can call this method, also while
        another thread waits in wait.

        NOTE: On WSL, the process that the method waits for and ends is the
        bridge, not Chrome of Windows. The bridge ends Chrome of Windows when
        its standard input ends.
        """
        process = self._piped_chrome.process
        try:
            try:
                self._send_command("Browser.close", then=self._report_rejected_close)
            except BrokenPipeError:
                # FIXME: On WSL, the method returns True without a warning
                # after a broken pipe, also when Chrome of Windows has not
                # exited.
                pass
            except OSError as send_error:
                self._warn(f"cannot ask Chrome to close: {send_error}")
            try:
                process.wait(timeout=timeout_in_seconds)
            except subprocess.TimeoutExpired:
                process.kill()
                return False
            return True
        except BaseException:
            process.kill()
            raise


def set_up_profile(*, launcher: ChromeLauncher, app: App, token: str) -> None:
    """Gives `token` to `app` in the profile of `launcher`, through headless Chrome.

    `token` must be the token that `app` at the endpoint of `launcher` accepts. The function
    returns when headless Chrome exits with 0, and
    AppWindowOpener.run then opens the app without the token.
    Headless Chrome 158 on Linux also
    exited with 0 when the page was missing and when the app did not
    respond, so the return does not prove that the profile stored the token.
    In such a case, the only sign is the error of the app in the window.

    The launch page stays, and the caller must remove the page with
    remove_launch_page when the app stops.
    """
    ws = launcher.ws
    page = launch_page_path(ws)
    make_private_directory(page.parent)
    write_atomically(
        _render_launch_page(app.token_url(endpoint=launcher.endpoint, token=token)),
        path=page,
        mode=PRIVATE_FILE_MODE,
    )
    # TODO: Remove the launch page when headless Chrome exits, because no
    # Chrome opens the page later.
    try:
        _run_headless_chrome(launcher=launcher, page_url=launcher.to_file_url(page))
    except BaseException:
        remove_launch_page(ws)
        raise


@dataclass(frozen=True, kw_only=True)
class AppWindowOpener:
    """Opens the windows of `app` in Chromes that `launcher` starts, and hooks their links.

    `before_open` receives each URL that the link hook opens in the default
    browser, as start_link_hook describes.

    Each started Chrome has an event in `all_hooks_work` until its process
    exits. The event is set while the hook of the Chrome works.

    When the hook asks to terminate Chrome, and the started process still
    runs at the time limit for its exit, normalbox terminates that process
    and warns.

    Every started Chrome gets a hook, because a Chrome of the profile can
    start while another one exits. The design expects the following behavior
    of the ProcessSingleton of Chromium. When a Chrome of the profile runs,
    the started Chrome gives its request to it and exits, and the hook of
    the running Chrome handles the links of a window of the request.
    Otherwise the started Chrome serves the request with its own hook. The
    source of Chromium at the tags 158.0.8127.107 and 159.0.8154.33 shows
    this behavior on Linux and on Windows. The started Chrome gives the
    request to the running Chrome (chrome/browser/process_singleton_posix.cc
    and chrome/browser/process_singleton_win.cc), and exits with the status 0
    (chrome/app/chrome_main_delegate.cc and chrome/app/chrome_main.cc). On
    WSL, only 1 browser process of Chrome 159.0.8154.33 of Windows with the
    pipe remained after the second window opened.
    """

    launcher: ChromeLauncher
    app: App
    all_hooks_work: EventConjunction
    before_open: Callable[[str], None]
    warn: Callable[[str], None]

    @property
    def _app_url(self) -> str:
        return self.app.window_url(self.launcher.endpoint)

    def _start_chrome(self, window_switch: str) -> ChromeWithLinkHook:
        with contextlib.ExitStack() as rollback:
            # The event exists before the process, so that the Chrome cannot run
            # without it.
            hook_works = self.all_hooks_work.add_event()
            rollback.callback(self.all_hooks_work.remove_event, hook_works)
            piped_chrome = self.launcher.start_with_pipe(window_switch)

            def kill_chrome_and_close_pipes() -> None:
                with piped_chrome:
                    piped_chrome.process.kill()
                    piped_chrome.process.wait()
                    piped_chrome.from_chrome.close()
                    piped_chrome.to_chrome.close()

            rollback.callback(kill_chrome_and_close_pipes)

            def terminate_chrome() -> None:
                threading.Thread(
                    target=_terminate_chrome_unless_it_exits,
                    args=(piped_chrome,),
                    kwargs={"warn": self.warn},
                    daemon=True,
                ).start()

            send_command = start_link_hook(
                from_chrome=piped_chrome.from_chrome,
                to_chrome=piped_chrome.to_chrome,
                app_url=self._app_url,
                before_open=self.before_open,
                terminate_chrome=terminate_chrome,
                hook_works=hook_works,
                warn=self.warn,
            )

            def remove_event_after_exit() -> None:
                piped_chrome.process.wait()
                self.all_hooks_work.remove_event(hook_works)

            threading.Thread(target=remove_event_after_exit, daemon=True).start()
            rollback.pop_all()
        return ChromeWithLinkHook(
            piped_chrome=piped_chrome, send_command=send_command, warn=self.warn
        )

    def run(self, *, hold: Callable[[ChromeWithLinkHook], None]) -> None:
        """Opens a window of the app, and gives each Chrome that it starts to `hold`.

        `hold` receives each Chrome that the method starts, before the method
        continues. When `hold` raises, the method starts no further Chrome.
        The method closes no Chrome that `hold` has received, because it
        cannot know whether a later window opens in that Chrome.

        The window opens in a Chrome whose hook already works, with 1
        exception. When the Chrome of the profile that runs at the end of the
        wait exits before the second Chrome starts, the second Chrome opens
        the window itself, and Chrome can then leave the requests of the
        first document of that window without a pause. The hook still closes
        the window when it shows another site.

        set_up_profile must have run with the launcher and the app.

        Raises CommandError when `all_hooks_work` is not set at the time
        limit of the wait that follows the first start. The method then
        starts no second Chrome, and `hold` has received the first one.
        """
        # The hook must pause the requests of the first document of the
        # window, because that document can redirect to another site. A
        # Chrome cannot pause them for a window that it opens at its own
        # start. So the window must open in a Chrome that already runs with a
        # working hook, and this start provides such a Chrome when no Chrome
        # of the profile runs.
        #
        # The design relies on the following behaviors of Chrome. The source
        # of Chromium 158.0.8127.107 shows each one at the places below it.
        #
        # 1. Chrome decides whether DevTools pauses the requests of a
        #    navigation when it creates the loader of the navigation. A
        #    redirect uses the same loader.
        #
        #        NavigationURLLoaderImpl::NavigationURLLoaderImpl
        #            content/browser/loader/navigation_url_loader_impl.cc
        #        FetchHandler::MaybeCreateProxyForInterception
        #            content/browser/devtools/protocol/fetch_handler.cc
        #
        # 2. A Chrome opens the windows of its start before its main loop
        #    runs, and it handles each command of the pipe as a task of that
        #    loop.
        #
        #        ChromeBrowserMainParts::PreMainMessageLoopRunImpl
        #            chrome/browser/chrome_browser_main.cc
        #        PipeReaderBase::HandleMessage
        #            content/browser/devtools/devtools_pipe_handler.cc
        #
        # 3. A Chrome that starts with `--no-startup-window` and a DevTools
        #    pipe runs until DevTools closes it or its pipe ends, also while
        #    it has no window.
        #
        #        ChromeDevToolsManagerDelegate::ChromeDevToolsManagerDelegate
        #            chrome/browser/devtools/chrome_devtools_manager_delegate.cc
        #
        # 4. A running Chrome opens no window for a request that has
        #    `--no-startup-window`.
        #
        #        StartupBrowserCreator::ProcessCmdLineImpl
        #            chrome/browser/ui/startup/startup_browser_creator.cc
        #
        # Because of 1 and 2, the navigation of a window that a Chrome opens
        # at its start can begin before Chrome accepts `Fetch.enable`, and
        # Chrome then cannot pause any request of that navigation. Because of
        # 3, this Chrome keeps running without a window, and the second Chrome
        # gives the window to it. Because of 4, this start changes nothing
        # when a Chrome of the profile runs.
        hold(self._start_chrome(_NO_WINDOW_SWITCH))
        # The Chrome that opens the window must have a working hook before
        # the request of the window exists.
        if not self.all_hooks_work.wait(timeout_in_seconds=_HOOK_WAIT_TIMEOUT_IN_SEC):
            raise CommandError(
                f"normalbox opened no window of {self.launcher.ws.name} after a wait of"
                f" {_HOOK_WAIT_TIMEOUT_IN_SEC} seconds. {MISSING_LINK_HOOK_EXPLANATION}"
            )
        hold(self._start_chrome(_build_app_switch(self._app_url)))
