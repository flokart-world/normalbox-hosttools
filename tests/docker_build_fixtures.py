"""Helps the tests of the commands of docker build that build the layers of the image."""

import re
from datetime import UTC, datetime

from normalbox import image
from normalbox.cooldown import Cooldown
from normalbox.features.base import LayerInputs
from normalbox.releases import EditorRelease

# A release that no build downloads.
RELEASE = EditorRelease(commit="a" * 40, cli_sha256="b" * 64)
NOW = datetime(2026, 12, 6, tzinfo=UTC)


def layer_inputs(configurations):
    """Returns the inputs of the layers for `configurations`, with the default cooldown at NOW."""
    return LayerInputs(configurations=configurations, cooldown=Cooldown(), now=NOW)


def layer_build_commands(ws, config, image_layers, *, no_cache=False):
    """Gives the commands of image.layer_build_commands with the default cooldown at NOW."""
    return image.layer_build_commands(
        ws, config, image_layers=image_layers, cooldown=Cooldown(), now=NOW, no_cache=no_cache
    )


def option_values(command, option):
    """Returns the values of each `option` of `command`, which have the form name=value."""
    values = [command[index + 1] for index, item in enumerate(command) if item == option]
    return dict(value.split("=", 1) for value in values)


def build_args(command):
    """Returns the build args of `command` by name."""
    return option_values(command, "--build-arg")


def assert_declares_every_build_arg(test, dockerfile_text, command):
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
