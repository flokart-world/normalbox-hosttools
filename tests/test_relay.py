"""Checks the relay of windows/ with the tools that NORMALBOX_WINDOWS_TEST selects."""

import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from normalbox import browser, windows_relay

MODE_VAR = "NORMALBOX_WINDOWS_TEST"
NATIVE_MODE = "native"
COMPAT_MODE = "compat"
SKIP_MODE = "skip"

RELAY_TEST_DIR = Path(__file__).resolve().parent / "relay"
# The status of a relay that fails itself, as $RelayFailureStatus of
# chrome-relay.ps1 and RelayFailureStatus of relay/relay-host.cs.
RELAY_FAILURE_STATUS = 1
# ExitStatus of relay/fake-chrome.cs.
FAKE_CHROME_EXIT_STATUS = 42
RELAY_SOURCE_NAME = windows_relay.RELAY_SOURCE_PATH.name
RELAY_LIBRARY = "relay.dll"
RELAY_HOST_SOURCE = "relay-host.cs"
RELAY_HOST_PROGRAM = "relay-host.exe"
FAKE_CHROME_SOURCE = "fake-chrome.cs"
FAKE_CHROME_PROGRAM = "fake-chrome.exe"
LAYOUT_SOURCE = "layout.cs"
LAYOUT_PROGRAM = "layout.exe"
# The script text that replaces Add-Type with a fake. The text goes in the
# script, and not as a file that the script loads, because the execution policy
# of PowerShell can block a script file (windows_relay.py).
FAKE_RELAY_SCRIPT = (RELAY_TEST_DIR / "fake-relay.ps1").read_text() + "\n"
# The fake relay of relay/fake-relay.ps1 returns this status.
FAKE_RELAY_STATUS = 7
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


@dataclass
class _Toolset:
    """The tools of a mode."""

    compiler: str
    program_runner: list[str]
    powershell: str
    work_dir: Path
    env: dict[str, str] = field(default_factory=lambda: dict(os.environ))


def _fail_without(test: unittest.TestCase, mode: str, *tools: str) -> None:
    missing = [tool for tool in tools if shutil.which(tool) is None]
    if missing:
        test.fail(f"{MODE_VAR}={mode} needs {', '.join(missing)}")


def _find_native_tools(test: unittest.TestCase) -> _Toolset:
    _fail_without(test, NATIVE_MODE, "powershell.exe", "cmd.exe", "wslpath")
    # Add-Type of PowerShell 5.1 compiles with csc.exe of .NET Framework 4, so
    # the tests compile the relay with the same compiler.
    windows_dir = browser._read_windows_variable("WINDIR")
    compiler = browser._convert_to_linux_path(
        f"{windows_dir}\\Microsoft.NET\\Framework64\\v4.0.30319\\csc.exe"
    )
    if compiler is None or not os.path.isfile(compiler):
        test.fail(f"{MODE_VAR}={NATIVE_MODE} needs csc.exe of .NET Framework 4")
    # A program of Windows may not support a working directory on the UNC
    # path of a directory of WSL, as _start_directory_of of browser.py says.
    temp = browser._read_windows_variable("TEMP")
    work_dir = browser._convert_to_linux_path(
        f"{temp}\\normalbox-relay-test-{uuid.uuid4().hex[:12]}"
    )
    return _Toolset(
        compiler=compiler,
        program_runner=[],
        powershell=shutil.which("powershell.exe"),
        work_dir=Path(work_dir),
    )


def _find_compat_tools(test: unittest.TestCase) -> _Toolset:
    _fail_without(test, COMPAT_MODE, "mcs", "wine", "pwsh")
    prefix = os.environ.get("WINEPREFIX") or str(Path.home() / ".wine")
    if not (Path(prefix) / "drive_c/windows/mono").is_dir():
        test.fail(f"{MODE_VAR}={COMPAT_MODE} needs Wine Mono in the prefix {prefix}")
    return _Toolset(
        compiler="mcs",
        program_runner=["wine"],
        powershell="pwsh",
        work_dir=Path(tempfile.mkdtemp()),
        env={**os.environ, "WINEPREFIX": prefix, "WINEDEBUG": "-all"},
    )


@dataclass
class _StartedRelay:
    """The process of relay/relay-host.cs and the file of its standard error."""

    process: subprocess.Popen
    errors: IO[bytes]

    def read_errors(self) -> str:
        self.errors.seek(0)
        return self.errors.read().decode(errors="replace").strip()


def _parse_report(data: bytes) -> dict[str, str]:
    """Returns the fields of a report of the fake Chrome or of relay/layout.cs."""
    return dict(line.split("=", 1) for line in data.rstrip(b"\0").decode().splitlines())


class RelayTest(unittest.TestCase):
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
        for source in [*RELAY_TEST_DIR.iterdir(), windows_relay.RELAY_SOURCE_PATH]:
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

    def check_status(self, result: subprocess.CompletedProcess, what: str) -> None:
        if result.returncode != 0:
            self.fail(f"{what} exited with {result.returncode}:\n{result.stdout}{result.stderr}")

    def compile(self, source: str, *, output: str, references: tuple[str, ...] = ()) -> None:
        """Compiles the file `source` of the work directory into `output` as C# 5."""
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
        self.check_status(self.run_tool(command), f"the compile of {source}")

    def run_program(self, program: str, *args: str) -> subprocess.CompletedProcess:
        return self.run_tool([*self.tools.program_runner, program, *args])

    def run_script(self, script: str, *, text: bool = True) -> subprocess.CompletedProcess:
        return self.run_tool(
            windows_relay.build_powershell_command(powershell=self.tools.powershell, script=script),
            stdin=subprocess.DEVNULL,
            text=text,
        )

    def start_relay(self, chrome_path: str) -> _StartedRelay:
        """Starts the relay of relay/relay-host.cs with `chrome_path` as Chrome."""
        self.compile(RELAY_SOURCE_NAME, output=RELAY_LIBRARY)
        self.compile(RELAY_HOST_SOURCE, output=RELAY_HOST_PROGRAM, references=(RELAY_LIBRARY,))
        errors = tempfile.TemporaryFile()  # noqa: SIM115 (the cleanup of the test closes it)
        self.addCleanup(errors.close)
        relay = subprocess.Popen(
            [
                *self.tools.program_runner,
                f"./{RELAY_HOST_PROGRAM}",
                chrome_path,
                subprocess.list2cmdline(CHROME_ARGUMENTS),
            ],
            cwd=self.tools.work_dir,
            env=self.tools.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
        )
        self.addCleanup(relay.stdout.close)
        return _StartedRelay(process=relay, errors=errors)

    def run_fake_chrome(self) -> dict[str, str]:
        """Runs the fake Chrome through the relay, and returns its first report."""
        # The fake Chrome moves to its directory after the compile, so that the
        # compiler receives no path with quotes.
        self.compile(FAKE_CHROME_SOURCE, output=FAKE_CHROME_PROGRAM)
        (self.tools.work_dir / FAKE_CHROME_DIR_NAME).mkdir()
        (self.tools.work_dir / FAKE_CHROME_PROGRAM).rename(
            self.tools.work_dir / FAKE_CHROME_DIR_NAME / FAKE_CHROME_PROGRAM
        )
        started = self.start_relay(f"{FAKE_CHROME_DIR_NAME}\\{FAKE_CHROME_PROGRAM}")
        relay = started.process

        def ask(text: str) -> dict[str, str]:
            relay.stdin.write(text.encode() + b"\0")
            relay.stdin.flush()
            data = b""
            while not data.endswith(b"\0"):
                chunk = relay.stdout.read1(READ_SIZE)
                if not chunk:
                    errors = started.read_errors()
                    self.fail(f"the pipe ended after {data!r}. Errors of the relay: {errors}")
                data += chunk
            return _parse_report(data)

        report = ask("hello")
        self.assertEqual(ask("exit")["got"], "exit")
        relay.stdin.close()
        self.assertEqual(
            relay.wait(timeout=_TIMEOUT_IN_SEC), FAKE_CHROME_EXIT_STATUS, started.read_errors()
        )
        return report

    def test_the_relay_compiles_as_csharp_5(self):
        self.compile(RELAY_SOURCE_NAME, output=RELAY_LIBRARY)

    def test_the_structs_have_the_layout_of_the_windows_sdk(self):
        self.compile(RELAY_SOURCE_NAME, output=RELAY_LIBRARY)
        self.compile(LAYOUT_SOURCE, output=LAYOUT_PROGRAM, references=(RELAY_LIBRARY,))
        result = self.run_program(f"./{LAYOUT_PROGRAM}", RELAY_LIBRARY)
        self.check_status(result, LAYOUT_PROGRAM)
        # The values of STARTUPINFOW, STARTUPINFOEXW and PROCESS_INFORMATION
        # on x64.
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
            },
        )

    def test_the_script_gives_the_chrome_command_to_the_relay(self):
        path = "C:\\Users\\O\u2019Ne'il\\chrome.exe"
        script = FAKE_RELAY_SCRIPT + windows_relay.compose_script(path, CHROME_ARGUMENTS)
        result = self.run_script(script)
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            result.stdout.splitlines(),
            [f"path={path}", f"arguments={subprocess.list2cmdline(CHROME_ARGUMENTS)}"],
        )
        self.assertEqual(result.returncode, FAKE_RELAY_STATUS)

    def test_the_relay_starts_chrome_with_the_pipe(self):
        report = self.run_fake_chrome()
        self.assertEqual(report["got"], "hello")
        args = report["args"].split("|")
        self.assertEqual(args[0], "--remote-debugging-pipe")
        self.assertRegex(args[1], r"^--remote-debugging-io-pipes=\d+,\d+$")
        self.assertEqual(args[2:], CHROME_ARGUMENTS)
        # The fake Chrome has no standard handles of the relay.
        self.assertEqual(report["stdout"], "0")
        self.assertTrue(
            report["cwd"].rstrip("\\").endswith(f"\\{FAKE_CHROME_DIR_NAME}"), report["cwd"]
        )

    def test_the_relay_reports_a_chrome_that_cannot_start(self):
        # Chrome gets an absolute path, as from normalbox, in a directory that
        # exists on Windows and in Wine.
        started = self.start_relay("C:\\Windows\\normalbox-missing.exe")
        started.process.stdin.close()
        self.assertEqual(started.process.wait(timeout=_TIMEOUT_IN_SEC), RELAY_FAILURE_STATUS)
        # ERROR_FILE_NOT_FOUND of Windows.
        self.assertEqual(started.read_errors(), "CreateProcessW failed with the Windows error 2")

    def test_the_script_reports_a_failure_of_the_relay_in_utf_8(self):
        path = "C:\\日本\\fail.exe"
        script = FAKE_RELAY_SCRIPT + windows_relay.compose_script(path, CHROME_ARGUMENTS)
        result = self.run_script(script, text=False)
        self.assertEqual(result.returncode, RELAY_FAILURE_STATUS)
        self.assertIn(f"the fake relay failed for {path}".encode(), result.stderr)

    # Wine 10.0 gave the fake Chrome the handles that are not in the handle list.
    @unittest.skipIf(os.environ.get(MODE_VAR) == COMPAT_MODE, "Wine ignores the handle list")
    def test_chrome_inherits_only_the_pipe(self):
        self.assertEqual(self.run_fake_chrome()["other_pipe_count"], "0")


if __name__ == "__main__":
    unittest.main()
