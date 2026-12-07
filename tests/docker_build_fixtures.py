"""Helps the tests of the commands of docker build that build the layers of the image."""

import re

from normalbox.features.vscode.release import VscodeRelease

# A release that no build downloads.
RELEASE = VscodeRelease(commit="a" * 40, cli_sha256="b" * 64)


def option_values(*, command, option):
    """Returns the values of each `option` of `command`, which have the form name=value."""
    values = [command[index + 1] for index, item in enumerate(command) if item == option]
    return dict(value.split("=", 1) for value in values)


def build_args(command):
    """Returns the build args of `command` by name."""
    return option_values(command=command, option="--build-arg")


def assert_declares_every_build_arg(*, test, dockerfile_text, command):
    """Asserts that the Dockerfile declares exactly the build args of `command`.

    Docker ignores an undeclared build arg with only a warning.
    """
    declared = set(re.findall(r"^ARG (\w+)$", dockerfile_text, re.MULTILINE))
    test.assertEqual(declared, set(build_args(command)))


def with_check_call(command):
    """Returns `command` changed to check the Dockerfile instead of building it.

    A build succeeds with warnings, but a check fails with them.
    """
    options_start = command.index("build") + 1
    return [*command[:options_start], "--call=check", *command[options_start:]]
