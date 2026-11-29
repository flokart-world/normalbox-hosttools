"""Opens the editor in a Chrome app window with a profile per workspace.

Each workspace gets its own profile. On VS Code 1.148.0, the editor sets
its token cookie without HttpOnly, and cookies are not separated by port.
In a shared profile, the page of one workspace could read the token of
another workspace.

The URL of the editor holds the token, but other users of the host can read
the arguments of a process. So Chrome opens a page beside the token file,
which only the user can read, and the page navigates Chrome to the editor.
On WSL, this holds only when Windows reads the page as the Linux user that
runs normalbox.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path, PureWindowsPath
from typing import NamedTuple

from . import APP_DIR_NAME
from .errors import CommandError
from .files import PRIVATE_FILE_MODE, make_private_directory, write_atomically
from .workspace import Workspace
from .xdg import data_home

LAUNCH_PAGE_NAME = "launch.html"

_CHROME_VAR = "NORMALBOX_CHROME"
_PROFILE_ROOT_VAR = "NORMALBOX_PROFILE_ROOT"

# The system drive and the mount point of a drive in WSL vary, so the
# directories come from Windows.
_WINDOWS_CHROME_BASES = ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
_WINDOWS_CHROME_PATH = "Google\\Chrome\\Application\\chrome.exe"

_LINUX_CHROMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
_CAPTURE_TIMEOUT_IN_SEC = 30


class _Launch(NamedTuple):
    command: list[str]
    cwd: str | None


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


def remove_launch_page(ws: Workspace) -> None:
    """Removes the page that navigates Chrome to the editor, if it exists."""
    launch_page_path(ws).unlink(missing_ok=True)


def _render_launch_page(editor_url: str) -> str:
    literal = json.dumps(editor_url).replace("<", "\\u003c")
    # location.replace is used so that Back does not return to the page,
    # which is removed later.
    return (
        f'<!doctype html>\n<meta charset="utf-8">\n<script>location.replace({literal});</script>\n'
    )


def _chrome_args(*, profile: str, page_url: str) -> list[str]:
    return [
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        f"--app={page_url}",
    ]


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


def _prepare_wsl_launch(ws: Workspace, page: Path) -> _Launch:
    reader = _WindowsVariableReader()
    chrome = os.environ.get(_CHROME_VAR)
    if not chrome:
        try:
            chrome = _find_windows_chrome(reader)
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
    page_url = _convert_to_windows_file_url(page)
    return _Launch(
        [chrome, *_chrome_args(profile=f"{root}\\{ws.name}", page_url=page_url)],
        _start_directory_of(chrome),
    )


def _prepare_linux_launch(ws: Workspace, page: Path) -> _Launch:
    chrome = os.environ.get(_CHROME_VAR) or next(
        (path for path in map(shutil.which, _LINUX_CHROMES) if path), None
    )
    if not chrome:
        raise CommandError(f"no Chrome or Chromium is found. Set {_CHROME_VAR}.")
    # The profile keeps the token cookie of the editor.
    profile = data_home() / APP_DIR_NAME / ws.name / "chrome"
    make_private_directory(profile)
    return _Launch(
        [chrome, *_chrome_args(profile=os.fspath(profile), page_url=page.as_uri())], None
    )


def open_editor(ws: Workspace, editor_url: str, *, wait: bool) -> None:
    """Opens `editor_url` in an app window, and waits for the browser if `wait` is set.

    The page that navigates Chrome to `editor_url` stays after this function
    returns. Chrome hands the window to a running Chrome of the same profile
    (the ProcessSingleton of Chromium), which can open the page later. The
    caller must remove the page with remove_launch_page when the editor stops.

    When `wait` is not set, a failure of the browser after its start is not
    reported.

    Raises CommandError in the following cases:
    - No browser is found, or the browser cannot start.
    - The browser exits with a status other than 0 while this function waits.
    - On WSL, the profile root cannot be found or is not valid.
    - On WSL, the path of the page cannot be converted to a Windows path.
    - On WSL, cmd.exe or wslpath cannot run when it is needed.
    """
    page = launch_page_path(ws)
    make_private_directory(page.parent)
    write_atomically(page, _render_launch_page(editor_url), mode=PRIVATE_FILE_MODE)
    try:
        launch = _prepare_wsl_launch(ws, page) if is_wsl() else _prepare_linux_launch(ws, page)
        try:
            # The output of Chrome would mix with the messages of normalbox in
            # the terminal, so a failure is reported only through the exit
            # status.
            process = subprocess.Popen(
                launch.command,
                cwd=launch.cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as start_error:
            raise CommandError(
                f"cannot start {launch.command[0]}: {start_error}. Set {_CHROME_VAR}."
            ) from None
    except BaseException:
        remove_launch_page(ws)
        raise
    if wait:
        status = process.wait()
        if status != 0:
            raise CommandError(f"{launch.command[0]} exited with status {status}")
