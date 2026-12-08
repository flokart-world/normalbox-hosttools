"""Opens the app in a window of Chrome in app mode, with a profile per workspace.

Each workspace gets its own profile. VS Code 1.148.0 sets its token
cookie without HttpOnly, and cookies are not separated by port.
In a shared profile, the page of one workspace could read the token of
another workspace.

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

import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from io import BufferedReader, BufferedWriter
from pathlib import Path, PureWindowsPath
from typing import IO, Self

from . import HOSTTOOLS_DIR_NAME, chrome_bridge, wsl_interop
from .devtools_pipe import CommandSender, Message
from .errors import CommandError
from .features.base import App
from .files import PRIVATE_FILE_MODE, make_private_directory, write_atomically
from .hosttools_dirs import hosttools_data_dir
from .link_hook import start_link_hook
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

# A debugging port would be reachable from the box, so Chrome gets a pipe.
# Chrome reads the DevTools pipe from fd 3 and writes it to fd 4
# (--remote-debugging-pipe in the Chromium source).
_PIPE_SWITCH = "--remote-debugging-pipe"
_CHROME_READ_FD = 3
_CHROME_WRITE_FD = 4


def is_wsl() -> bool:
    """Returns whether this process runs in WSL."""
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in Path("/proc/sys/kernel/osrelease").read_text().lower()
    except OSError:
        return False


def launch_page_path(ws: Workspace) -> Path:
    """Returns the path of the page that navigates Chrome to the app."""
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
    """Removes the launch page that set_up_profile writes, if it exists."""
    launch_page_path(ws).unlink(missing_ok=True)


def _render_launch_page(target_url: str) -> str:
    literal = json.dumps(target_url).replace("<", "\\u003c")
    return (
        f'<!doctype html>\n<meta charset="utf-8">\n<script>location.replace({literal});</script>\n'
    )


def _capture_stdout(*, command: list[str], cwd: str | None = None) -> bytes:
    """Returns the output of `command`, which must exit with 0 in time.

    Raises OSError or subprocess.SubprocessError when the command fails.
    """
    return subprocess.run(
        command, cwd=cwd, capture_output=True, check=True, timeout=_CAPTURE_TIMEOUT_IN_SEC
    ).stdout


def _read_windows_variable(name: str) -> str | None:
    """Returns the Windows environment variable `name`, or None when it is not set.

    Raises CommandError when cmd.exe cannot run.
    """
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
    """Reads each environment variable of Windows at most once."""

    def __init__(self) -> None:
        self._values: dict[str, str | None] = {}

    def read(self, name: str) -> str | None:
        """Returns the variable `name`, or None when it is not set.

        Raises CommandError when cmd.exe cannot run.
        """
        if name not in self._values:
            self._values[name] = _read_windows_variable(name)
        return self._values[name]


def _convert_to_linux_path(windows_path: str) -> str | None:
    """Returns the path of `windows_path` in WSL, or None when wslpath rejects it.

    Raises CommandError when wslpath cannot run.
    """
    try:
        return _capture_stdout(command=["wslpath", "-u", windows_path]).decode().strip()
    # A path that wslpath rejects is skipped like a missing file.
    except subprocess.CalledProcessError:
        return None
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as run_error:
        raise CommandError(f"cannot convert {windows_path} to a WSL path: {run_error}") from None


def _find_windows_chrome(reader: _WindowsVariableReader) -> str:
    """Returns the path of Chrome in WSL.

    Raises CommandError when Chrome is not found, or when cmd.exe or wslpath
    cannot run.
    """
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
    """Returns the Windows path of `path`.

    Raises CommandError when wslpath fails.
    """
    try:
        return _capture_stdout(command=["wslpath", "-w", path]).decode().strip()
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as convert_error:
        raise CommandError(f"cannot convert {path} to a Windows path: {convert_error}") from None


def _convert_to_windows_file_url(path: Path) -> str:
    windows_path = _convert_to_windows_path(os.fspath(path))
    try:
        return PureWindowsPath(windows_path).as_uri()
    except ValueError as convert_error:
        raise CommandError(
            f"cannot convert {windows_path} to a file URL: {convert_error}"
        ) from None


def _build_chrome_start_error(*, program: str, start_error: Exception) -> CommandError:
    return CommandError(f"cannot start {program}: {start_error}. Set {_CHROME_VAR}.")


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

        Raises CommandError when the command cannot start.
        """

    def describe_exit(self, status: int) -> str:
        """Returns the message for an exit status of `process` other than 0."""
        return f"{self.executable} exited with status {status}"

    def __enter__(self) -> Self:
        return self

    @abstractmethod
    def __exit__(self, *exception: object) -> None: ...


@dataclass(frozen=True, kw_only=True)
class _FdPipedChrome(_ChromeWithDevToolsPipe):
    """A Chrome of Linux that reads its DevTools pipe on the fds 3 and 4."""

    @classmethod
    def start(cls, command: list[str]) -> Self:
        to_chrome_read, to_chrome_write = os.pipe()
        from_chrome_read, from_chrome_write = os.pipe()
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
                # The fds 3 and 4 are kept, because the child closes the other
                # fds after map_pipe.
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
        return cls(
            executable=command[0],
            process=process,
            from_chrome=os.fdopen(from_chrome_read, "rb"),
            to_chrome=os.fdopen(to_chrome_write, "wb"),
        )

    def __exit__(self, *exception: object) -> None:
        # The start keeps no resource other than the pipe.
        pass


@dataclass(frozen=True, kw_only=True)
class _BridgedChrome(_ChromeWithDevToolsPipe):
    """A Chrome of Windows that the bridge of chrome_bridge started.

    `process` is the bridge, and `bridge_errors` holds the standard error of
    the bridge.
    """

    bridge_errors: IO[bytes]

    @classmethod
    def start(cls, command: list[str]) -> Self:
        """Starts `command` of Chrome of Windows through the bridge.

        Raises CommandError when powershell.exe cannot start, when its command
        line is too long for Windows, or when the path of Chrome cannot be
        converted to a Windows path.
        """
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
            raise CommandError(f"cannot start {powershell}: {start_error}") from None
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
            return f"the bridge of {self.executable} exited with status {status}: {text}"
        return super().describe_exit(status)

    def __exit__(self, *exception: object) -> None:
        self.bridge_errors.close()


@dataclass(frozen=True, kw_only=True)
class ChromeLauncher:
    """Starts the Chrome of this platform with the profile of a workspace.

    A launcher can start Chrome many times without a search for Chrome.
    """

    ws: Workspace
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
            # no permission. The switch also denies the other permissions that
            # need a prompt, such as notifications.
            "--deny-permission-prompts",
            *args,
        ]

    def start_without_pipe(self, *args: str) -> subprocess.Popen:
        """Starts Chrome with the profile and `args`, without a DevTools pipe.

        On WSL, Chrome of Windows starts directly through the interop of WSL,
        because only a pipe needs the bridge in Windows. Raises CommandError
        when Chrome cannot start.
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
        """Starts Chrome with the profile, `args` and a DevTools pipe.

        Raises CommandError when Chrome cannot start.
        """
        return self.chrome_class.start(self._build_command(args))


def _with_hint(*, error: CommandError, variable: str) -> CommandError:
    return CommandError(f"{error}. Set {variable}.")


def _prepare_wsl_launcher(ws: Workspace) -> ChromeLauncher:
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
        raise CommandError(f"the profile root {root!r} must not contain quotes")
    # chrome.exe reads the path as a Windows path. The default under
    # %LOCALAPPDATA% has a drive letter, and no other form is needed.
    if not re.match(r"[A-Za-z]:\\", root):
        raise CommandError(
            f"the profile root {root!r} must be a path on a Windows drive, such as C:\\..."
        )
    return ChromeLauncher(
        ws=ws,
        executable=executable,
        user_data_dir=f"{root}\\{ws.name}",
        cwd=wsl_interop.start_directory_of(executable),
        to_file_url=_convert_to_windows_file_url,
        chrome_class=_BridgedChrome,
    )


def _prepare_native_launcher(ws: Workspace) -> ChromeLauncher:
    """Returns the launcher of a Chrome that runs on the same system as the host tools."""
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
        executable=executable,
        user_data_dir=os.fspath(profile),
        cwd=None,
        to_file_url=Path.as_uri,
        chrome_class=_FdPipedChrome,
    )


def prepare_launcher(ws: Workspace) -> ChromeLauncher:
    """Returns the launcher of the Chrome of this platform with the profile of `ws`.

    On WSL, the search starts cmd.exe for each variable of Windows that it
    reads.

    Raises CommandError in the following cases:
    - No browser is found.
    - On WSL, the profile root cannot be found or is not valid.
    - On WSL, cmd.exe or wslpath cannot run when it is needed.
    """
    return _prepare_wsl_launcher(ws) if is_wsl() else _prepare_native_launcher(ws)


def _run_headless_chrome(*, launcher: ChromeLauncher, page_url: str) -> None:
    """Opens `page_url` in headless Chrome, so that the profile gets the token and the language.

    Raises CommandError when Chrome fails or does not exit in time.
    """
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
            f"headless {launcher.executable} did not exit in"
            f" {_PROFILE_SETUP_TIMEOUT_IN_SEC} seconds"
        ) from None
    finally:
        # Chrome must exit before this function returns, also after a timeout
        # or a stop request. Otherwise a later Chrome of the profile would
        # send its request to this Chrome.
        if process.poll() is None:
            process.kill()
            process.wait()
    if status != 0:
        raise CommandError(f"headless {launcher.executable} exited with status {status}")


def _build_app_switch(url: str) -> str:
    return f"--app={url}"


class ChromeWithLinkHook:
    """A Chrome process with a link hook on its pipe, and the sending side of the pipe.

    The process opens a window of the app. The process can be the Chrome
    that shows the windows of the profile, or a Chrome that gives its
    request to such a Chrome and exits.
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
            self._warn(f"Chrome rejected the command that closes it: {message}")

    def wait(self) -> None:
        """Waits until Chrome exits, and releases the resources of its start.

        Raises CommandError when Chrome exits with a status other than 0.
        """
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


def set_up_profile(*, launcher: ChromeLauncher, app: App, port: int, token: str) -> None:
    """Gives `token` to `app` on `port` in the profile of `launcher`, through headless Chrome.

    `token` must be the token that `app` on `port` accepts. The function
    returns when headless Chrome exits with 0, and start_chrome_with_link_hook then
    opens the app without the token. Headless Chrome 158 on Linux also
    exited with 0 when the page was missing and when the app did not
    respond, so the return does not prove that the profile stored the token.
    In such a case, the only sign is the error of the app in the window.

    The launch page stays, because a running Chrome of the same profile can
    get the request of headless Chrome (the ProcessSingleton of Chromium) and
    open the page later. The caller must remove the page with
    remove_launch_page when the app stops.

    Raises CommandError in the following cases:
    - The browser cannot start.
    - Headless Chrome fails or does not exit in time.
    - On WSL, the path of the page cannot be converted to a Windows path.
    """
    ws = launcher.ws
    page = launch_page_path(ws)
    make_private_directory(page.parent)
    write_atomically(
        _render_launch_page(app.token_url(port=port, token=token)),
        path=page,
        mode=PRIVATE_FILE_MODE,
    )
    try:
        _run_headless_chrome(launcher=launcher, page_url=launcher.to_file_url(page))
    except BaseException:
        remove_launch_page(ws)
        raise


def start_chrome_with_link_hook(
    *,
    launcher: ChromeLauncher,
    app: App,
    port: int,
    before_open: Callable[[str], None],
    warn: Callable[[str], None],
) -> ChromeWithLinkHook:
    """Starts Chrome with `launcher` and a window that shows `app` on `port`, and hooks its links.

    set_up_profile must have run with `launcher`, `app` and `port`. The link hook
    keeps the pages of Chrome on the app, and opens the URLs of other
    origins in the default browser. `before_open` receives each such URL
    before the default browser opens it, as start_link_hook describes.
    `warn` receives the problems of the link hook.

    Every Chrome that this function starts gets a hook, because a Chrome of
    the profile can start while another one exits. The design expects the
    following behavior of the ProcessSingleton of Chromium. When a Chrome of
    the profile runs, the started Chrome gives the request of the window to
    it and exits, and the hook of the running Chrome handles the links of the
    window. Otherwise the started Chrome opens the window with its own hook.
    When both Chromes had the pipe, Chrome 158.0.8127.107 on Linux gave the
    window to the running Chrome, and the started Chrome exited with 0. On
    WSL, only 1 browser process of Chrome 159.0.8154.33 of Windows with the
    pipe remained after the second window opened. This suggests that Chrome
    of Windows also gave the window to the running Chrome.

    Raises CommandError in the following cases:
    - The browser cannot start.
    - On WSL, the path of Chrome cannot be converted to a Windows path.
    - On WSL, wslpath or powershell.exe cannot run when it is needed.
    - On WSL, the command line of powershell.exe is too long for Windows.
    """
    window_url = app.window_url(port)
    piped_chrome = launcher.start_with_pipe(_build_app_switch(window_url))
    try:
        send_command = start_link_hook(
            from_chrome=piped_chrome.from_chrome,
            to_chrome=piped_chrome.to_chrome,
            app_url=window_url,
            before_open=before_open,
            warn=warn,
        )
    except BaseException:
        with piped_chrome:
            piped_chrome.process.kill()
            piped_chrome.process.wait()
            piped_chrome.from_chrome.close()
            piped_chrome.to_chrome.close()
        raise
    return ChromeWithLinkHook(piped_chrome=piped_chrome, send_command=send_command, warn=warn)
