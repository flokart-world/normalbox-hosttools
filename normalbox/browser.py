"""Opens the editor in a Chrome app window with a profile per workspace.

Each workspace gets its own profile. On VS Code 1.148.0, the editor sets
its token cookie without HttpOnly, and cookies are not separated by port.
In a shared profile, the page of one workspace could read the token of
another workspace.

Other users of the host can read the arguments of a process. So Chrome
must get the URL that gives the token to the editor only from a page that
only the user can read. The page is beside the token file. Headless Chrome
opens the page first, and the page navigates Chrome to that URL. The editor
stores the token in a cookie of the profile. Then the window opens the
editor without the token. On WSL, the page is private only when Windows
reads it as the Linux user that runs normalbox.

The window cannot open the page itself. On VS Code 1.148.0, the cookie has
SameSite=Strict, and the editor redirects the URL with the token. A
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
from collections.abc import Callable
from abc import ABC, abstractmethod
from dataclasses import dataclass
from io import BufferedReader, BufferedWriter
from pathlib import Path, PureWindowsPath
from typing import IO, Self

from . import APP_DIR_NAME, windows_relay
from .editor import editor_url, token_url
from .errors import CommandError
from .files import PRIVATE_FILE_MODE, make_private_directory, write_atomically
from .links import start_link_hook
from .workspace import Workspace
from .xdg import data_home

LAUNCH_PAGE_NAME = "launch.html"
_PROFILE_SETUP_MARKER_NAME = "profile-setup"

_CHROME_VAR = "NORMALBOX_CHROME"
_PROFILE_ROOT_VAR = "NORMALBOX_PROFILE_ROOT"

# The system drive and the mount point of a drive in WSL vary, so the
# directories come from Windows.
_WINDOWS_CHROME_BASES = ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
_WINDOWS_CHROME_PATH = "Google\\Chrome\\Application\\chrome.exe"

_LINUX_CHROMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
_CAPTURE_TIMEOUT_IN_SEC = 30

# On VS Code 1.148.0, the editor takes its language from the first entry of
# Accept-Language when no language is chosen in the editor, and it shows a
# mix of languages for a language without a language pack.
_EDITOR_LANGUAGE = "en-US"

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
    """Returns the path of the page that navigates Chrome to the editor."""
    return ws.runtime_dir / LAUNCH_PAGE_NAME


def profile_setup_marker_path(ws: Workspace) -> Path:
    """Returns the path of the marker that run_editor_window writes after headless Chrome."""
    return ws.runtime_dir / _PROFILE_SETUP_MARKER_NAME


def headless_chrome_exited_normally(ws: Workspace) -> bool:
    """Returns whether headless Chrome exited with 0 in the last run_editor_window of `ws`.

    The marker of profile_setup_marker_path gives the result. The marker does
    not prove that the profile stored the token cookie.
    """
    return profile_setup_marker_path(ws).exists()


def remove_profile_setup_files(ws: Workspace) -> None:
    """Removes the launch page and the marker that run_editor_window writes, if they exist."""
    launch_page_path(ws).unlink(missing_ok=True)
    profile_setup_marker_path(ws).unlink(missing_ok=True)


def _render_launch_page(target_url: str) -> str:
    literal = json.dumps(target_url).replace("<", "\\u003c")
    return (
        f'<!doctype html>\n<meta charset="utf-8">\n<script>location.replace({literal});</script>\n'
    )


def _start_directory_of(program: str) -> str:
    # XXX: A Windows program started from WSL keeps the working directory of
    # WSL:
    # https://learn.microsoft.com/en-us/windows/wsl/filesystems#run-windows-tools-from-linux
    # For a Linux directory, that is a UNC path. cmd.exe does not support a
    # UNC path as its working directory:
    # https://devblogs.microsoft.com/oldnewthing/20070215-05/?p=28003
    # Users of WSL 2 on Windows 10 and Windows 11 reported that a Windows
    # program failed to start in a Linux directory. The issue was closed in
    # 2023, and it does not state whether a version of WSL fixed the problem:
    # https://github.com/microsoft/WSL/issues/6170
    # The directory of the program is on a Windows drive.
    return os.path.dirname(program)


def _capture_stdout(command: list[str], *, cwd: str | None = None) -> bytes:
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
            [cmd, "/d", "/u", "/c", f"echo %{name}%"], cwd=_start_directory_of(cmd)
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
        return _capture_stdout(["wslpath", "-u", windows_path]).decode().strip()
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
        return _capture_stdout(["wslpath", "-w", path]).decode().strip()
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


def _build_chrome_start_error(program: str, start_error: Exception) -> CommandError:
    return CommandError(f"cannot start {program}: {start_error}. Set {_CHROME_VAR}.")


@dataclass(frozen=True)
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


@dataclass(frozen=True)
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
                raise _build_chrome_start_error(command[0], start_error) from None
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


@dataclass(frozen=True)
class _RelayedChrome(_ChromeWithDevToolsPipe):
    """A Chrome of Windows that the relay of windows_relay started.

    `process` is the relay, and `relay_errors` holds the standard error of the
    relay.
    """

    relay_errors: IO[bytes]

    @classmethod
    def start(cls, command: list[str]) -> Self:
        """Starts `command` of Chrome of Windows through the relay.

        Raises CommandError when powershell.exe cannot start, or when the path
        of Chrome cannot be converted to a Windows path.
        """
        powershell = shutil.which("powershell.exe")
        if powershell is None:
            raise CommandError(
                "powershell.exe is not found, so Chrome cannot start with the link hook"
            )
        script = windows_relay.compose_script(_convert_to_windows_path(command[0]), command[1:])
        relay_errors = tempfile.TemporaryFile()  # noqa: SIM115 (the with block of the result closes it)
        try:
            process = subprocess.Popen(
                windows_relay.build_powershell_command(powershell=powershell, script=script),
                cwd=_start_directory_of(powershell),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=relay_errors,
            )
        except OSError as start_error:
            relay_errors.close()
            raise CommandError(f"cannot start {powershell}: {start_error}") from None
        return cls(
            executable=command[0],
            process=process,
            from_chrome=process.stdout,
            to_chrome=process.stdin,
            relay_errors=relay_errors,
        )

    def describe_exit(self, status: int) -> str:
        # Chrome has no standard error, so a text means that the relay itself
        # failed, and that the status is the status of the relay.
        self.relay_errors.seek(0)
        text = self.relay_errors.read().decode(errors="replace").strip()
        if text:
            return f"the relay of {self.executable} exited with status {status}: {text}"
        return super().describe_exit(status)

    def __exit__(self, *exception: object) -> None:
        self.relay_errors.close()


@dataclass(frozen=True)
class _WorkspaceChrome:
    """The Chrome of this platform with the profile of a workspace."""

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
            # An extension in the box can read the clipboard of the host
            # through the editor when Chrome gives the editor the permission.
            # A paste by the person needs no permission. The switch denies the
            # other permissions too, such as notifications, which the editor
            # does not need.
            "--deny-permission-prompts",
            *args,
        ]

    def start(self, *args: str) -> subprocess.Popen:
        """Starts Chrome with the profile and `args`.

        Raises CommandError when Chrome cannot start.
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
            raise _build_chrome_start_error(self.executable, start_error) from None

    def start_with_devtools_pipe(self, *args: str) -> _ChromeWithDevToolsPipe:
        """Starts Chrome with the profile, `args` and a DevTools pipe.

        Raises CommandError when Chrome cannot start.
        """
        return self.chrome_class.start(self._build_command(args))


def _with_hint(error: CommandError, variable: str) -> CommandError:
    return CommandError(f"{error}. Set {variable}.")


def _prepare_wsl_chrome(ws: Workspace) -> _WorkspaceChrome:
    reader = _WindowsVariableReader()
    executable = os.environ.get(_CHROME_VAR)
    if not executable:
        try:
            executable = _find_windows_chrome(reader)
        except CommandError as find_error:
            raise _with_hint(find_error, _CHROME_VAR) from None
    root = os.environ.get(_PROFILE_ROOT_VAR)
    if not root:
        try:
            local_app_data = reader.read("LOCALAPPDATA")
        except CommandError as read_error:
            raise _with_hint(read_error, _PROFILE_ROOT_VAR) from None
        if local_app_data is None:
            raise _with_hint(CommandError("%LOCALAPPDATA% is not set"), _PROFILE_ROOT_VAR)
        root = f"{local_app_data}\\{APP_DIR_NAME}"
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
    return _WorkspaceChrome(
        executable=executable,
        user_data_dir=f"{root}\\{ws.name}",
        cwd=_start_directory_of(executable),
        to_file_url=_convert_to_windows_file_url,
        chrome_class=_RelayedChrome,
    )


def _prepare_linux_chrome(ws: Workspace) -> _WorkspaceChrome:
    executable = os.environ.get(_CHROME_VAR) or next(
        (path for path in map(shutil.which, _LINUX_CHROMES) if path), None
    )
    if not executable:
        raise CommandError(f"no Chrome or Chromium is found. Set {_CHROME_VAR}.")
    # The profile keeps the token cookie of the editor.
    profile = data_home() / APP_DIR_NAME / ws.name / "chrome"
    make_private_directory(profile)
    return _WorkspaceChrome(
        executable=executable,
        user_data_dir=os.fspath(profile),
        cwd=None,
        to_file_url=Path.as_uri,
        chrome_class=_FdPipedChrome,
    )


def _prepare_chrome(ws: Workspace) -> _WorkspaceChrome:
    return _prepare_wsl_chrome(ws) if is_wsl() else _prepare_linux_chrome(ws)


def _set_up_profile(chrome: _WorkspaceChrome, page_url: str) -> None:
    """Opens `page_url` in headless Chrome, so that the profile gets the token and the language.

    Raises CommandError when Chrome fails or does not exit in time.
    """
    process = chrome.start(
        "--headless",
        # The switch sets the languages of the profile when this step creates
        # the profile, and the window then shows the editor in English. On
        # Windows with Chrome 158.0.8127.88, the editor was in English for a
        # profile that this step created.
        # NOTE: The switch does not fix an existing profile. For a profile
        # whose intl.selected_languages started with ja, the switch changed
        # only intl.accept_languages, and the editor stayed in Japanese.
        f"--accept-lang={_EDITOR_LANGUAGE}",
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
            f"headless {chrome.executable} did not exit in {_PROFILE_SETUP_TIMEOUT_IN_SEC} seconds"
        ) from None
    finally:
        # Chrome must exit before this function returns, also after a timeout
        # or a stop request. Otherwise a later Chrome of the profile would
        # send its request to this Chrome.
        if process.poll() is None:
            process.kill()
            process.wait()
    if status != 0:
        raise CommandError(f"headless {chrome.executable} exited with status {status}")


def _build_app_switch(port: int) -> str:
    return f"--app={editor_url(port)}"


def _wait_with_link_hook(
    editor_window: _ChromeWithDevToolsPipe,
    *,
    port: int,
    before_open: Callable[[str], None],
    warn: Callable[[str], None],
) -> None:
    """Hooks the links of `editor_window`, and waits until its process exits.

    Raises CommandError when the process exits with a status other than 0.
    """
    with editor_window:
        start_link_hook(
            editor_window.from_chrome,
            editor_window.to_chrome,
            editor_url=editor_url(port),
            before_open=before_open,
            warn=warn,
        )
        status = editor_window.process.wait()
        if status != 0:
            raise CommandError(editor_window.describe_exit(status))


def run_editor_window(
    ws: Workspace,
    *,
    port: int,
    token: str,
    before_open: Callable[[str], None],
    warn: Callable[[str], None],
) -> None:
    """Gives `token` to the editor on `port`, opens a window, and waits until Chrome exits.

    `token` must be the token that the editor on `port` accepts. The link
    hook keeps the pages of Chrome on the editor, and opens the URLs of other
    origins in the default browser. `before_open` receives each such URL
    before the default browser opens it, as start_link_hook describes.
    `warn` receives the problems of the link hook.

    After headless Chrome exits with 0, headless_chrome_exited_normally
    returns True, so that another run can open a window with
    open_another_window.
    The launch page stays too, because a running Chrome of the same profile
    can get the request of headless Chrome (the ProcessSingleton of
    Chromium) and open the page later. The caller must remove both with
    remove_profile_setup_files when the editor stops.

    Raises CommandError in the following cases:
    - No browser is found, or the browser cannot start.
    - Headless Chrome fails or does not exit in time.
    - The browser exits with a status other than 0.
    - On WSL, the profile root cannot be found or is not valid.
    - On WSL, the path of the page or of Chrome cannot be converted to a
      Windows path.
    - On WSL, cmd.exe, wslpath or powershell.exe cannot run when it is
      needed.
    """
    profile_setup_marker_path(ws).unlink(missing_ok=True)
    page = launch_page_path(ws)
    make_private_directory(page.parent)
    write_atomically(page, _render_launch_page(token_url(port, token)), mode=PRIVATE_FILE_MODE)
    try:
        chrome = _prepare_chrome(ws)
        _set_up_profile(chrome, chrome.to_file_url(page))
        # Headless Chrome 158 on Linux also exited with 0 when the page was
        # missing and when the editor did not respond. In such a case, the
        # only sign is the error of the editor in the window.
        write_atomically(profile_setup_marker_path(ws), "", mode=PRIVATE_FILE_MODE)
        editor_window = chrome.start_with_devtools_pipe(_build_app_switch(port))
    except BaseException:
        remove_profile_setup_files(ws)
        raise
    _wait_with_link_hook(editor_window, port=port, before_open=before_open, warn=warn)


def open_another_window(ws: Workspace, *, port: int) -> None:
    """Opens another app window of the editor on `port`, and does not wait for it.

    A failure after the start is not reported.

    Raises CommandError in the following cases:
    - Headless Chrome of the last run_editor_window has not exited with 0,
      because the window gets the token only from the profile.
    - No browser is found, or the browser cannot start.
    - On WSL, the profile root cannot be found or is not valid.
    - On WSL, cmd.exe or wslpath cannot run when it is needed.
    """
    if not headless_chrome_exited_normally(ws):
        raise CommandError(
            f"the profile of {ws.name} does not have the token yet. Try again later."
        )
    # TODO: Check on Windows that the window is given to the running Chrome of
    # the profile, and that the link hook of that Chrome covers the window.
    _prepare_chrome(ws).start(_build_app_switch(port))
