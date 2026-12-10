"""Checks the bridge of chrome_bridge with the tools that NORMALBOX_WINDOWS_TEST selects.

No test runs the branches of chrome-bridge.cs for a failure of
CreateJobObjectW, SetInformationJobObject, AssignProcessToJobObject,
ResumeThread and TerminateJobObject, and for an IOException of a read of the
standard input. The bridge calls these functions with valid arguments, so a
test would need to make Windows refuse a call, or a layer that replaces the
functions. Either would cost more to maintain than the test would find in
these short branches. When a cheap way to make these fail is found, this note
no longer holds, and the branches need tests.
"""

import contextlib
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from normalbox import browser, chrome_bridge
from tests import TESTS_ROOT

MODE_VAR = "NORMALBOX_WINDOWS_TEST"
NATIVE_MODE = "native"
COMPAT_MODE = "compat"
SKIP_MODE = "skip"

BRIDGE_TEST_DIR = TESTS_ROOT / "chrome_bridge_on_windows"
# The status of a bridge that fails itself, as $BridgeFailureStatus of
# chrome-bridge.ps1 and BridgeFailureStatus of bridge-host.cs.
BRIDGE_FAILURE_STATUS = 1
# ExitStatus and CloseStatus of fake-chrome.cs.
FAKE_CHROME_EXIT_STATUS = 42
FAKE_CHROME_CLOSE_STATUS = 43
# TerminationStatus of chrome-bridge.cs, the status of a Chrome that the bridge
# ends.
TERMINATED_CHROME_STATUS = 2
# AbortStatus of bridge-host.cs.
ABORTED_HOST_STATUS = 3
BRIDGE_SOURCE_NAME = chrome_bridge.BRIDGE_SOURCE_PATH.name
BRIDGE_LIBRARY = "bridge.dll"
BRIDGE_HOST_SOURCE = "bridge-host.cs"
BRIDGE_HOST_PROGRAM = "bridge-host.exe"
FAKE_CHROME_SOURCE = "fake-chrome.cs"
FAKE_CHROME_PROGRAM = "fake-chrome.exe"
LAYOUT_SOURCE = "layout.cs"
LAYOUT_PROGRAM = "layout.exe"
WAIT_PROCESS_SOURCE = "wait-process.cs"
WAIT_PROCESS_PROGRAM = "wait-process.exe"
# The file whose creation makes bridge-host.cs end its own process.
HOST_ABORT_FILE = "abort-host"
# More than the buffer of a pipe of Windows, so that a write of the bridge to
# a fake Chrome that stalls waits.
STALLED_INPUT_SIZE = 1 << 20
PROCESS_END_TIMEOUT_IN_MS = 10000
# StillRunningStatus of wait-process.cs.
STILL_RUNNING_STATUS = 1
FAKE_BRIDGE_FILE = "fake-bridge.ps1"
# Runs FAKE_BRIDGE_FILE as a script block, because the execution policy can
# block a script file (normalbox/chrome_bridge/__init__.py). The fake stays
# out of the command line, so that the command line of a test differs from the
# command line of normalbox only by this line.
FAKE_BRIDGE_SCRIPT = (
    f". ([scriptblock]::Create([System.IO.File]::ReadAllText('{FAKE_BRIDGE_FILE}')))\n"
)
# fake-bridge.cs returns this status.
FAKE_BRIDGE_STATUS = 7
# The arguments have a space, a quote and backslashes before a quote and at
# the end, so that the tests check how CommandLineToArgvW reads the quoting
# of list2cmdline.
CHROME_ARGUMENTS = [
    "--user-data-dir=C:\\p q\\ws\\",
    '--name=a"b\\"c',
    "--app=http://localhost:1/",
]
# The directory of the fake Chrome has a space and quotes, so that the tests check
# the quoting of the path and the working directory of the fake Chrome. PowerShell
# reads U+2019 as a single quote too.
FAKE_CHROME_DIR_NAME = "fake \u2019ch'rome"
_TIMEOUT_IN_SEC = 120
READ_SIZE = 65536


@dataclass(kw_only=True)
class _Toolset:
    compiler: str
    program_runner: list[str]
    powershell: str
    work_dir: Path
    windows_work_dir: str
    env: dict[str, str] = field(default_factory=lambda: dict(os.environ))


def _fail_without(*tools: str, test: unittest.TestCase, mode: str) -> None:
    missing = [tool for tool in tools if shutil.which(tool) is None]
    if missing:
        test.fail(f"{MODE_VAR}={mode} needs {', '.join(missing)}")


def _find_native_tools(test: unittest.TestCase) -> _Toolset:
    _fail_without("powershell.exe", "cmd.exe", "wslpath", test=test, mode=NATIVE_MODE)
    # Add-Type of PowerShell 5.1 compiles with csc.exe of .NET Framework 4, so
    # the tests compile the bridge with the same compiler.
    windows_dir = browser._read_windows_variable("WINDIR")
    compiler = browser._convert_to_linux_path(
        f"{windows_dir}\\Microsoft.NET\\Framework64\\v4.0.30319\\csc.exe"
    )
    if compiler is None or not os.path.isfile(compiler):
        test.fail(f"{MODE_VAR}={NATIVE_MODE} needs csc.exe of .NET Framework 4")
    # A program of Windows may not support a working directory on the UNC
    # path of a directory of WSL, as start_directory_of of wsl_interop.py says.
    temp = browser._read_windows_variable("TEMP")
    windows_work_dir = f"{temp}\\normalbox-bridge-test-{uuid.uuid4().hex[:12]}"
    return _Toolset(
        compiler=compiler,
        program_runner=[],
        powershell=shutil.which("powershell.exe"),
        work_dir=Path(browser._convert_to_linux_path(windows_work_dir)),
        windows_work_dir=windows_work_dir,
    )


def _find_compat_tools(test: unittest.TestCase) -> _Toolset:
    _fail_without("mcs", "wine", "winepath", "pwsh", test=test, mode=COMPAT_MODE)
    prefix = os.environ.get("WINEPREFIX") or str(Path.home() / ".wine")
    if not (Path(prefix) / "drive_c/windows/mono").is_dir():
        test.fail(f"{MODE_VAR}={COMPAT_MODE} needs Wine Mono in the prefix {prefix}")
    env = {**os.environ, "WINEPREFIX": prefix, "WINEDEBUG": "-all"}
    work_dir = tempfile.mkdtemp()
    windows_work_dir = subprocess.run(
        ["winepath", "-w", work_dir],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=_TIMEOUT_IN_SEC,
    ).stdout.strip()
    return _Toolset(
        compiler="mcs",
        program_runner=["wine"],
        powershell="pwsh",
        work_dir=Path(work_dir),
        windows_work_dir=windows_work_dir,
        env=env,
    )


@dataclass(kw_only=True)
class _StartedBridge:
    process: subprocess.Popen
    errors: IO[bytes]
    # The process id in the last report of the fake Chrome.
    chrome_pid: str | None = None

    def read_errors(self) -> str:
        self.errors.seek(0)
        return self.errors.read().decode(errors="replace").strip()


def _parse_report(data: bytes) -> dict[str, str]:
    return dict(line.split("=", 1) for line in data.rstrip(b"\0").decode().splitlines())


class ChromeBridgeTest(unittest.TestCase):
    def setUp(self):
        mode = os.environ.get(MODE_VAR)
        if mode == SKIP_MODE:
            self.skipTest(f"{MODE_VAR} is {SKIP_MODE}")
        elif mode == NATIVE_MODE:
            self.tools = _find_native_tools(self)
        elif mode == COMPAT_MODE:
            self.tools = _find_compat_tools(self)
        # A run in which no check can run must fail, so the tests fail without
        # the variable, as _fail_without fails them without a tool.
        else:
            self.fail(f"set {MODE_VAR} to {NATIVE_MODE}, {COMPAT_MODE} or {SKIP_MODE}")
        self.tools.work_dir.mkdir(exist_ok=True)
        self.addCleanup(shutil.rmtree, self.tools.work_dir, ignore_errors=True)
        # The programs and the scripts run in the work directory with relative
        # paths, so that no path needs a conversion between WSL and Windows.
        for source in [*BRIDGE_TEST_DIR.iterdir(), chrome_bridge.BRIDGE_SOURCE_PATH]:
            shutil.copyfile(source, self.tools.work_dir / source.name)

    def run_tool(self, command: list[str], **kwargs) -> subprocess.CompletedProcess:
        return subprocess.run(
            command,
            cwd=self.tools.work_dir,
            env=self.tools.env,
            capture_output=True,
            timeout=_TIMEOUT_IN_SEC,
            **{"text": True, **kwargs},
        )

    def check_status(self, *, result: subprocess.CompletedProcess, what: str) -> None:
        if result.returncode != 0:
            self.fail(f"{what} exited with {result.returncode}:\n{result.stdout}{result.stderr}")

    def compile(self, source: str, *, output: str, references: tuple[str, ...] = ()) -> None:
        target = "library" if output.endswith(".dll") else "exe"
        command = [
            self.tools.compiler,
            "-nologo",
            "-langversion:5",
            f"-target:{target}",
            "-r:System.Core.dll",
            *(f"-r:{reference}" for reference in references),
            f"-out:{output}",
            source,
        ]
        self.check_status(result=self.run_tool(command), what=f"the compile of {source}")

    def run_program(self, program: str, *args: str) -> subprocess.CompletedProcess:
        return self.run_tool([*self.tools.program_runner, program, *args])

    def run_script(self, script: str, *, text: bool = True) -> subprocess.CompletedProcess:
        return self.run_tool(
            chrome_bridge.build_powershell_command(powershell=self.tools.powershell, script=script),
            stdin=subprocess.DEVNULL,
            text=text,
        )

    def start_bridge(self, chrome_path: str, *host_args: str) -> _StartedBridge:
        self.compile(BRIDGE_SOURCE_NAME, output=BRIDGE_LIBRARY)
        self.compile(BRIDGE_HOST_SOURCE, output=BRIDGE_HOST_PROGRAM, references=(BRIDGE_LIBRARY,))
        errors = tempfile.TemporaryFile()  # noqa: SIM115 (the cleanup of the test closes it)
        self.addCleanup(errors.close)
        bridge = subprocess.Popen(
            [
                *self.tools.program_runner,
                f"./{BRIDGE_HOST_PROGRAM}",
                chrome_path,
                subprocess.list2cmdline(CHROME_ARGUMENTS),
                *host_args,
            ],
            cwd=self.tools.work_dir,
            env=self.tools.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
        )
        self.addCleanup(bridge.stdout.close)
        self.addCleanup(bridge.stdin.close)
        # A failed test can leave the bridge running. The cleanups run in the
        # reverse order, so the bridge ends before its pipes close.
        self.addCleanup(bridge.kill)
        return _StartedBridge(process=bridge, errors=errors)

    def start_fake_chrome(self, *host_args: str) -> _StartedBridge:
        # The fake Chrome moves to its directory after the compile, so that the
        # compiler receives no path with quotes.
        self.compile(FAKE_CHROME_SOURCE, output=FAKE_CHROME_PROGRAM)
        (self.tools.work_dir / FAKE_CHROME_DIR_NAME).mkdir()
        (self.tools.work_dir / FAKE_CHROME_PROGRAM).rename(
            self.tools.work_dir / FAKE_CHROME_DIR_NAME / FAKE_CHROME_PROGRAM
        )
        return self.start_bridge(f"{FAKE_CHROME_DIR_NAME}\\{FAKE_CHROME_PROGRAM}", *host_args)

    def ask(self, text: str, *, started: _StartedBridge) -> dict[str, str]:
        bridge = started.process
        bridge.stdin.write(text.encode() + b"\0")
        bridge.stdin.flush()
        data = b""
        while not data.endswith(b"\0"):
            chunk = bridge.stdout.read1(READ_SIZE)
            if not chunk:
                errors = started.read_errors()
                self.fail(f"the pipe ended after {data!r}. Errors of the bridge: {errors}")
            data += chunk
        report = _parse_report(data)
        started.chrome_pid = report["pid"]
        return report

    def describe_fake_chrome(self, started: _StartedBridge) -> str:
        if started.chrome_pid is None:
            return "The test read no report of the fake Chrome."
        self.compile(WAIT_PROCESS_SOURCE, output=WAIT_PROCESS_PROGRAM)
        result = self.run_program(f"./{WAIT_PROCESS_PROGRAM}", started.chrome_pid, "0")
        if result.returncode == 0:
            return "The fake Chrome has ended."
        if result.returncode == STILL_RUNNING_STATUS:
            return "The fake Chrome still runs."
        return f"{WAIT_PROCESS_PROGRAM} exited with {result.returncode}."

    def wait_for_bridge(self, started: _StartedBridge) -> int:
        try:
            return started.process.wait(timeout=_TIMEOUT_IN_SEC)
        except subprocess.TimeoutExpired:
            # The exception names only the command. The state of the fake
            # Chrome shows which of the 2 processes did not end.
            self.fail(
                f"the bridge did not exit within {_TIMEOUT_IN_SEC} seconds. "
                f"{self.describe_fake_chrome(started)} "
                f"Errors of the bridge: {started.read_errors()}"
            )

    def assert_process_runs(self, pid: str) -> None:
        """Checks that wait-process.cs finds the process `pid` running.

        The check makes sure that a later assert_process_ends of `pid` can
        fail.
        """
        result = self.run_program(f"./{WAIT_PROCESS_PROGRAM}", pid, "0")
        self.assertEqual(result.returncode, STILL_RUNNING_STATUS, result.stdout + result.stderr)

    def assert_process_ends(self, pid: str) -> None:
        result = self.run_program(f"./{WAIT_PROCESS_PROGRAM}", pid, str(PROCESS_END_TIMEOUT_IN_MS))
        self.check_status(result=result, what=WAIT_PROCESS_PROGRAM)

    def run_fake_chrome(self) -> dict[str, str]:
        started = self.start_fake_chrome()
        report = self.ask("hello", started=started)
        self.assertEqual(self.ask("exit", started=started)["got"], "exit")
        started.process.stdin.close()
        self.assertEqual(
            self.wait_for_bridge(started), FAKE_CHROME_EXIT_STATUS, started.read_errors()
        )
        return report

    def test_the_bridge_compiles_as_csharp_5(self):
        self.compile(BRIDGE_SOURCE_NAME, output=BRIDGE_LIBRARY)

    def test_the_structs_have_the_layout_of_the_windows_sdk(self):
        self.compile(BRIDGE_SOURCE_NAME, output=BRIDGE_LIBRARY)
        self.compile(LAYOUT_SOURCE, output=LAYOUT_PROGRAM, references=(BRIDGE_LIBRARY,))
        result = self.run_program(f"./{LAYOUT_PROGRAM}", BRIDGE_LIBRARY)
        self.check_status(result=result, what=LAYOUT_PROGRAM)
        # The values of STARTUPINFOW, STARTUPINFOEXW, PROCESS_INFORMATION,
        # JOBOBJECT_BASIC_LIMIT_INFORMATION and
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION on x64.
        self.assertEqual(
            _parse_report(result.stdout.encode()),
            {
                "StartupInfo": "104",
                "StartupInfo.dwFlags": "60",
                "StartupInfo.wShowWindow": "64",
                "StartupInfo.cbReserved2": "66",
                "StartupInfo.lpReserved2": "72",
                "StartupInfo.hStdInput": "80",
                "StartupInfoEx": "112",
                "StartupInfoEx.lpAttributeList": "104",
                "ProcessInformation": "24",
                "JobObjectBasicLimitInformation": "64",
                "JobObjectBasicLimitInformation.LimitFlags": "16",
                "JobObjectExtendedLimitInformation": "144",
                "JobObjectExtendedLimitInformation.ProcessMemoryLimit": "112",
            },
        )

    def test_the_script_gives_the_chrome_command_to_the_bridge(self):
        path = "C:\\Users\\O\u2019Ne'il\\chrome.exe"
        script = FAKE_BRIDGE_SCRIPT + chrome_bridge.compose_script(
            chrome_path=path, arguments=CHROME_ARGUMENTS
        )
        result = self.run_script(script)
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            result.stdout.splitlines(),
            [f"path={path}", f"arguments={subprocess.list2cmdline(CHROME_ARGUMENTS)}"],
        )
        self.assertEqual(result.returncode, FAKE_BRIDGE_STATUS)

    def test_the_bridge_starts_chrome_with_the_pipe(self):
        report = self.run_fake_chrome()
        self.assertEqual(report["got"], "hello")
        args = report["args"].split("|")
        self.assertEqual(args[0], "--remote-debugging-pipe")
        self.assertRegex(args[1], r"^--remote-debugging-io-pipes=\d+,\d+$")
        self.assertEqual(args[2:], CHROME_ARGUMENTS)
        # The fake Chrome has no standard handles of the bridge.
        self.assertEqual(report["stdout"], "0")
        self.assertTrue(
            report["cwd"].rstrip("\\").endswith(f"\\{FAKE_CHROME_DIR_NAME}"), report["cwd"]
        )

    def test_the_bridge_reports_a_chrome_that_cannot_start(self):
        # Chrome gets an absolute path, as from normalbox. Each test gets a new
        # work directory, and setUp copies no file of this name into it.
        started = self.start_bridge(f"{self.tools.windows_work_dir}\\missing-chrome.exe")
        started.process.stdin.close()
        self.assertEqual(started.process.wait(timeout=_TIMEOUT_IN_SEC), BRIDGE_FAILURE_STATUS)
        # ERROR_FILE_NOT_FOUND of Windows.
        self.assertEqual(started.read_errors(), "CreateProcessW failed with the Windows error 2")

    def test_the_script_reports_a_failure_of_the_bridge_in_utf_8(self):
        path = "C:\\日本\\fail.exe"
        script = FAKE_BRIDGE_SCRIPT + chrome_bridge.compose_script(
            chrome_path=path, arguments=CHROME_ARGUMENTS
        )
        result = self.run_script(script, text=False)
        self.assertEqual(result.returncode, BRIDGE_FAILURE_STATUS)
        self.assertIn(f"the fake bridge failed for {path}".encode(), result.stderr)

    def test_the_bridge_closes_chrome_when_the_input_ends(self):
        started = self.start_fake_chrome()
        self.ask("hello", started=started)
        # The input ends inside a message, so the bridge must end the message
        # before the command that closes Chrome.
        started.process.stdin.write(b"partial")
        started.process.stdin.close()
        self.assertEqual(
            self.wait_for_bridge(started), FAKE_CHROME_CLOSE_STATUS, started.read_errors()
        )

    def test_the_bridge_ends_a_chrome_that_does_not_close(self):
        started = self.start_fake_chrome()
        self.ask("hold", started=started)
        started.process.stdin.close()
        self.assertEqual(
            self.wait_for_bridge(started), TERMINATED_CHROME_STATUS, started.read_errors()
        )

    def test_the_bridge_ends_a_chrome_that_stops_reading(self):
        started = self.start_fake_chrome()
        self.ask("stall", started=started)
        # The bridge must see the end of the input also while its write to
        # Chrome waits. The input goes from another thread, because the write
        # of the test waits too when the bridge does not read.

        def write_input() -> None:
            with contextlib.suppress(BrokenPipeError):
                started.process.stdin.write(b"x" * STALLED_INPUT_SIZE)
                started.process.stdin.close()

        threading.Thread(target=write_input, daemon=True).start()
        self.assertEqual(
            self.wait_for_bridge(started), TERMINATED_CHROME_STATUS, started.read_errors()
        )

    def test_chrome_ends_with_the_bridge(self):
        self.compile(WAIT_PROCESS_SOURCE, output=WAIT_PROCESS_PROGRAM)
        started = self.start_fake_chrome(HOST_ABORT_FILE)
        # The fake Chrome stays also after the end of its pipe, so only the
        # job can end it.
        pid = self.ask("hold", started=started)["pid"]
        self.assert_process_runs(pid)
        (self.tools.work_dir / HOST_ABORT_FILE).touch()
        self.assertEqual(self.wait_for_bridge(started), ABORTED_HOST_STATUS, started.read_errors())
        self.assert_process_ends(pid)

    def test_a_process_of_chrome_ends_after_chrome(self):
        self.compile(WAIT_PROCESS_SOURCE, output=WAIT_PROCESS_PROGRAM)
        started = self.start_fake_chrome()
        child_pid = self.ask("spawn", started=started)["child_pid"]
        self.assert_process_runs(child_pid)
        self.ask("exit", started=started)
        started.process.stdin.close()
        self.assertEqual(
            self.wait_for_bridge(started), FAKE_CHROME_EXIT_STATUS, started.read_errors()
        )
        self.assert_process_ends(child_pid)

    # Wine 10.0 gave the fake Chrome the handles that are not in the handle list.
    @unittest.skipIf(os.environ.get(MODE_VAR) == COMPAT_MODE, "Wine ignores the handle list")
    def test_chrome_inherits_only_the_pipe(self):
        self.assertEqual(self.run_fake_chrome()["other_pipe_count"], "0")


if __name__ == "__main__":
    unittest.main()
