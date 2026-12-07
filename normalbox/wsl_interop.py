"""Starts the programs of Windows from WSL independently of the terminal.

A Linux process of WSL runs a program of Windows through the interop server
that `WSL_INTEROP` names. The server forwards the request to its Windows
process, wsl.exe or wslhost.exe, "which will launch the requested command
and relay its output to `/init`" ("Interop" in the technical documentation
of WSL,
https://github.com/microsoft/WSL/blob/eb76fec4ad80ddd6cbdff67b6c18ce1cd9c1f860/doc/docs/technical-documentation/interop.md).
The wsl.exe of a terminal is that Windows process for the session that it
starts, until the wsl.exe ends ("Wslhost.exe" in the same documentation).
With WSL 3.0.5.0, a program of Windows that a process of the terminal
started was a child process of the wsl.exe of the terminal. When the
terminal closes, Windows sends CTRL_CLOSE_EVENT to that wsl.exe, and the
wsl.exe ends
(https://learn.microsoft.com/en-us/windows/console/handlerroutine). So the
relay of a program that started through the server of a terminal ends when
the terminal closes.

A process that must not depend on the terminal starts a wsl.exe of its own,
and sets `WSL_INTEROP` to the server of that wsl.exe. In this module, the
keeper is the Linux process of that wsl.exe. The watcher is the Python
process that the wsl.exe runs in WSL. The watcher prints the `WSL_INTEROP`
of its session, and exits when a watched process exits.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import IO

from .errors import CommandError

# The keeper itself starts through the server of the terminal, so a pipe
# from this process to the watcher depends on the relay that ends when the
# terminal closes. The watcher waits for a pidfd instead.
_WATCHER_SCRIPT = (
    "import os,select,sys;"
    "pidfd=os.pidfd_open(int(sys.argv[1]));"
    "print(os.environ['WSL_INTEROP'],flush=True);"
    "select.select([pidfd],[],[])"
)
# The technical documentation of WSL gives this form, with the pid of a process.
_INTEROP_PATH_PATTERN = re.compile(r"/run/WSL/[0-9]+_interop")

# Popen emits a ResourceWarning when it is collected while its process still
# runs, so the keepers stay referenced until this process exits.
_keepers: list[subprocess.Popen] = []


def start_directory_of(program: str) -> str:
    """Returns the working directory in which the program of Windows `program` can start."""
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


def _build_keeper_command(*, setpriv: str, wsl: str, distro: str, watched_pid: int) -> list[str]:
    return [
        setpriv,
        # With WSL 3.0.5.0, a keeper remained after the terminal closed and the
        # watcher exited. The option --pdeathsig stayed in effect after the
        # exec of wsl.exe, and its SIGTERM ended that keeper.
        "--pdeathsig",
        "TERM",
        wsl,
        "-d",
        distro,
        "-e",
        # With WSL 3.0.5.0, the command of wsl.exe -e did not get the PATH of
        # this process, so the keeper names this Python by its absolute path.
        sys.executable,
        "-I",
        "-c",
        _WATCHER_SCRIPT,
        str(watched_pid),
    ]


def _read_interop_path(*, keeper: subprocess.Popen, stderr_file: IO[bytes]) -> str:
    """Returns the path of the interop server that the first line of `keeper` names.

    The read has no time limit, because a keeper that fails closes its output
    when it exits. An exception from a signal handler ends the read.

    Raises CommandError when the keeper exits without the line, or when the
    line is not the path of an interop server.
    """
    line = keeper.stdout.readline()
    if not line:
        status = keeper.wait()
        stderr_file.seek(0)
        stderr_text = stderr_file.read().decode(errors="replace").strip()
        detail = f": {stderr_text}" if stderr_text else ""
        raise CommandError(f"the keeper of the interop server exited with status {status}{detail}")
    path = line.decode(errors="replace").removesuffix("\n")
    if not _INTEROP_PATH_PATTERN.fullmatch(path):
        raise CommandError(f"the keeper of the interop server printed {path!r}, not a path of WSL")
    return path


def start_interop_keeper() -> None:
    """Starts the keeper, and sets WSL_INTEROP of this process to the server of the keeper.

    The programs of Windows that this process starts after the call use the
    server of the keeper. The watcher exits when this process exits. The
    keeper ends when the main thread of this process exits, so only the main
    thread can call this function.

    Raises RuntimeError when a thread other than the main thread calls the
    function.

    Raises CommandError in the following cases:
    - setpriv or wsl.exe is not found, or WSL_DISTRO_NAME is not set.
    - The keeper cannot start, or exits without the path of its server.
    """
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("only the main thread can start the keeper of the interop server")
    setpriv = shutil.which("setpriv")
    if setpriv is None:
        raise CommandError("setpriv is not found, so the keeper of the interop server cannot start")
    wsl = shutil.which("wsl.exe")
    if wsl is None:
        raise CommandError("wsl.exe is not found, so the keeper of the interop server cannot start")
    distro = os.environ.get("WSL_DISTRO_NAME")
    if not distro:
        raise CommandError(
            "WSL_DISTRO_NAME is not set, so the distribution of the keeper is unknown"
        )
    command = _build_keeper_command(
        setpriv=setpriv, wsl=wsl, distro=distro, watched_pid=os.getpid()
    )
    with tempfile.TemporaryFile() as stderr_file:
        try:
            keeper = subprocess.Popen(
                command,
                cwd=start_directory_of(wsl),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=stderr_file,
            )
        except OSError as start_error:
            raise CommandError(f"cannot start {setpriv}: {start_error}") from None
        try:
            interop_path = _read_interop_path(keeper=keeper, stderr_file=stderr_file)
        except BaseException:
            # Nothing else would end the keeper before this process exits.
            keeper.kill()
            keeper.wait()
            raise
        finally:
            # The watcher prints only 1 line.
            keeper.stdout.close()
    _keepers.append(keeper)
    os.environ["WSL_INTEROP"] = interop_path
