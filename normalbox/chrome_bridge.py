"""Builds the script of chrome-bridge.ps1, which gives Chrome of Windows a DevTools pipe.

The bridge is a process in Windows. It starts Chrome with the pipe, and
connects the pipe to its standard input and output, which a process of WSL
can use.
"""

import base64
import gzip
import subprocess

from . import HOSTTOOLS_ROOT
from .errors import CommandError

POWERSHELL_SCRIPT_PATH = HOSTTOOLS_ROOT / "windows" / "chrome-bridge.ps1"
BRIDGE_SOURCE_PATH = HOSTTOOLS_ROOT / "windows" / "chrome-bridge.cs"
# The limit of the command line of CreateProcessW, with its terminating NUL
# character ("CreateProcessW" in the documentation of Windows).
COMMAND_LINE_LIMIT = 32767


def _format_base64_assignment(*, name: str, data: bytes) -> str:
    """Returns a PowerShell line that assigns `data` in Base64 to the variable `name`."""
    # The data goes in Base64, because PowerShell reads several characters
    # as quotes, such as U+2019, and no quote can end a Base64 string.
    return f"${name} = '{base64.b64encode(data).decode()}'\n"


def compose_script(*, chrome_path: str, arguments: list[str]) -> str:
    """Returns the script that relays the pipe of chrome.exe at `chrome_path`.

    `chrome_path` is a Windows path, and Chrome receives `arguments` after the
    switches of the pipe.
    """
    return (
        _format_base64_assignment(name="ChromePathBase64", data=chrome_path.encode())
        # Chrome on Windows splits its command line with CommandLineToArgvW
        # (base::CommandLine in the Chromium source). list2cmdline follows the
        # rules of the C runtime. For the quotes and the backslashes that
        # list2cmdline writes, the documentation of CommandLineToArgvW gives
        # the same rules.
        + _format_base64_assignment(
            name="ChromeArgumentsBase64", data=subprocess.list2cmdline(arguments).encode()
        )
        # The compression keeps the command line of powershell.exe below 32767
        # characters, which is the limit of CreateProcess.
        + _format_base64_assignment(
            name="BridgeSourceGzipBase64",
            data=gzip.compress(BRIDGE_SOURCE_PATH.read_bytes(), mtime=0),
        )
        + POWERSHELL_SCRIPT_PATH.read_text()
    )


def build_powershell_command(*, powershell: str, script: str) -> list[str]:
    """Returns the command that runs `script` in the PowerShell at `powershell`.

    Raises CommandError when the command line exceeds COMMAND_LINE_LIMIT.
    """
    # The script goes as the text of a command, and not as a file. The
    # execution policy of PowerShell applies only to a script file, and the
    # default policy of a Windows client, Restricted, blocks every script file
    # ("about_Execution_Policies" in the documentation of PowerShell). A file
    # in a directory of Windows would also need a cleanup, and another process
    # could change it before powershell.exe reads it.
    command = [
        powershell,
        "-NoProfile",
        "-NonInteractive",
        "-EncodedCommand",
        base64.b64encode(script.encode("utf-16-le")).decode(),
    ]
    # The check names the cause before Windows refuses the command.
    #
    # The length is an estimate. list2cmdline joins the arguments by the rules
    # that compose_script cites for CommandLineToArgvW, and the Base64 argument
    # needs no quotes by those rules. The length counts `powershell` as this
    # function receives it, and the command line that Windows receives may
    # hold another form of the path.
    length = len(subprocess.list2cmdline(command))
    if length >= COMMAND_LINE_LIMIT:
        raise CommandError(
            f"the command of {powershell} has {length} characters,"
            f" and Windows accepts fewer than {COMMAND_LINE_LIMIT}"
        )
    return command
