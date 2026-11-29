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

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from . import APP_DIR_NAME
from .editor import editor_url, token_url
from .errors import CommandError
from .files import PRIVATE_FILE_MODE, make_private_directory, write_atomically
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


@dataclass(frozen=True)
class _WorkspaceChrome:
    """The Chrome of this platform with the profile of a workspace."""

    executable: str
    user_data_dir: str
    cwd: str | None
    to_file_url: Callable[[Path], str]

    def start(self, *args: str) -> subprocess.Popen:
        """Starts Chrome with the profile and `args`.

        Raises CommandError when Chrome cannot start.
        """
        command = [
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
            raise CommandError(
                f"cannot start {self.executable}: {start_error}. Set {_CHROME_VAR}."
            ) from None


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
    # A Windows process started from WSL inherits the working directory of
    # WSL ("Working across file systems" in the WSL documentation). For a
    # Linux directory, that is a UNC path, and a Windows program may not
    # support a UNC working directory. The directory of the program is on a
    # Windows drive.
    # TODO: Check on Windows how cmd.exe and chrome.exe behave with a UNC
    # working directory, and remove this when both work.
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


def _convert_to_windows_file_url(path: Path) -> str:
    # TODO: Check on Windows that Chrome opens the page through the UNC path
    # that wslpath gives, and that Windows reads the file as the Linux user
    # that runs normalbox.
    try:
        return PureWindowsPath(
            _capture_stdout(["wslpath", "-w", os.fspath(path)]).decode().strip()
        ).as_uri()
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError, ValueError) as convert_error:
        raise CommandError(f"cannot convert {path} to a Windows path: {convert_error}") from None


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
        executable=executable, user_data_dir=os.fspath(profile), cwd=None, to_file_url=Path.as_uri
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


def _open_window(chrome: _WorkspaceChrome, port: int) -> subprocess.Popen:
    return chrome.start(f"--app={editor_url(port)}")


def run_editor_window(ws: Workspace, *, port: int, token: str) -> None:
    """Gives `token` to the editor on `port`, opens a window, and waits until Chrome exits.

    `token` must be the token that the editor on `port` accepts. After
    headless Chrome exits with 0, headless_chrome_exited_normally returns
    True, so that another run can open a window with open_another_window.
    The launch page stays too, because a running Chrome of the same profile
    can get the request of headless Chrome (the ProcessSingleton of
    Chromium) and open the page later. The caller must remove both with
    remove_profile_setup_files when the editor stops.

    Raises CommandError in the following cases:
    - No browser is found, or the browser cannot start.
    - Headless Chrome fails or does not exit in time.
    - The browser exits with a status other than 0.
    - On WSL, the profile root cannot be found or is not valid.
    - On WSL, the path of the page cannot be converted to a Windows path.
    - On WSL, cmd.exe or wslpath cannot run when it is needed.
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
        process = _open_window(chrome, port)
    except BaseException:
        remove_profile_setup_files(ws)
        raise
    status = process.wait()
    if status != 0:
        raise CommandError(f"{chrome.executable} exited with status {status}")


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
    _open_window(_prepare_chrome(ws), port)
