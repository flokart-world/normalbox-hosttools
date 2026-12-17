import subprocess
from collections.abc import Mapping
from typing import IO

from .errors import CommandError
from .filtered_output import open_filtered_output
from .terminal_text import quote_untrusted_path, quote_untrusted_text

# The user can start normalbox in a workspace, and a program in the box
# can write the workspace. No program in the box can write /, so a command
# that can read files of its working directory runs there. Compose, for
# example, looks for a Compose file in its working directory and in the
# parents.
UNWRITABLE_CWD = "/"
SHORT_COMMAND_TIMEOUT_IN_SECONDS = 30


def _run_command(
    command: list[str],
    *,
    cwd: str | None,
    timeout_in_seconds: float | None,
    capture: bool,
    pass_fds: tuple[int, ...],
    env: Mapping[str, str] | None = None,
    input_text: str | None = None,
    input_file: IO[bytes] | None = None,
) -> subprocess.CompletedProcess:
    def run(*, stdout: int, stderr: int) -> subprocess.CompletedProcess:
        return subprocess.run(
            command,
            cwd=cwd,
            env=env,
            input=input_text,
            stdin=input_file,
            timeout=timeout_in_seconds,
            stdout=stdout,
            stderr=stderr,
            text=capture,
            # The output can come from the box, which can print any bytes.
            errors="replace" if capture else None,
            pass_fds=pass_fds,
            # The command runs in a new session, so the terminal does not
            # send it SIGINT or SIGHUP. Only normalbox receives them, and it
            # ends the command itself.
            start_new_session=True,
        )

    # An argument can be a text that a program in the box chose.
    command_line = quote_untrusted_text(" ".join(command))
    try:
        if capture:
            result = run(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        else:
            with open_filtered_output() as files:
                result = run(stdout=files.stdout, stderr=files.stderr)
    except OSError as run_error:
        raise CommandError(f"cannot run {quote_untrusted_path(command[0])}: {run_error}") from None
    except subprocess.TimeoutExpired:
        raise CommandError(
            f"{command_line} did not finish in {timeout_in_seconds} seconds"
        ) from None
    if result.returncode != 0:
        details = f": {quote_untrusted_text(result.stderr.strip())}" if capture else ""
        raise CommandError(f"{command_line} failed with status {result.returncode}{details}")
    return result


def run_checked(
    command: list[str],
    *,
    cwd: str | None = None,
    timeout_in_seconds: float | None = None,
    pass_fds: tuple[int, ...] = (),
    env: Mapping[str, str] | None = None,
) -> None:
    _run_command(
        command,
        cwd=cwd,
        timeout_in_seconds=timeout_in_seconds,
        capture=False,
        pass_fds=pass_fds,
        env=env,
    )


def capture_checked(
    command: list[str],
    *,
    cwd: str | None = None,
    timeout_in_seconds: float | None = None,
    pass_fds: tuple[int, ...] = (),
    env: Mapping[str, str] | None = None,
    input_text: str | None = None,
) -> str:
    return _run_command(
        command,
        cwd=cwd,
        timeout_in_seconds=timeout_in_seconds,
        capture=True,
        pass_fds=pass_fds,
        env=env,
        input_text=input_text,
    ).stdout


def feed_checked(
    command: list[str],
    *,
    input_file: IO[bytes],
    env: Mapping[str, str] | None = None,
) -> None:
    """Runs `command` with the rest of `input_file` as its standard input.

    Reports a failure with the standard error of the command, as
    capture_checked does.
    """
    _run_command(
        command,
        cwd=None,
        timeout_in_seconds=None,
        capture=True,
        pass_fds=(),
        env=env,
        input_file=input_file,
    )


def _kill_and_reap(processes: list[subprocess.Popen]) -> None:
    for process in processes:
        process.kill()
    for process in processes:
        process.wait()
        if process.stdout is not None:
            process.stdout.close()


def pipe_checked(
    *,
    source: list[str],
    sink: list[str],
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Runs `source` and `sink`, and gives `sink` the standard output of `source` as its input.

    The rest of the output of the 2 commands passes the filter, as the
    output of run_checked does. Raises CommandError when a command cannot
    start or when a command fails. The error names each command that failed.
    """
    commands = (source, sink)
    command_lines = [quote_untrusted_text(" ".join(command)) for command in commands]
    processes: list[subprocess.Popen] = []
    try:
        with open_filtered_output() as files:
            for command, stdout in ((source, subprocess.PIPE), (sink, files.stdout)):
                try:
                    process = subprocess.Popen(
                        command,
                        cwd=cwd,
                        env=env,
                        stdin=processes[0].stdout if processes else None,
                        stdout=stdout,
                        stderr=files.stderr,
                        # The terminal sends SIGINT and SIGHUP to no command
                        # of a new session. normalbox ends the 2 commands
                        # itself.
                        start_new_session=True,
                    )
                except OSError as run_error:
                    raise CommandError(
                        f"cannot run {quote_untrusted_path(command[0])}: {run_error}"
                    ) from None
                processes.append(process)
            assert processes[0].stdout is not None
            processes[0].stdout.close()
            for process in processes:
                process.wait()
    except BaseException:
        _kill_and_reap(processes)
        raise
    failures = [
        f"{command_line} failed with status {process.returncode}"
        for command_line, process in zip(command_lines, processes, strict=True)
        if process.returncode != 0
    ]
    if failures:
        raise CommandError(", and ".join(failures))
