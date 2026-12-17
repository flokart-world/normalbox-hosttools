import contextlib
import json
import re
from pathlib import Path

from normalbox import images
from normalbox.features.vscode.release import VscodeRelease

# A release that no build downloads.
RELEASE = VscodeRelease(commit="a" * 40, cli_sha256="b" * 64)


def base_image_name(ws):
    return f"normalbox-{ws.name}-test-base"


def layer_image_name(ws):
    return f"normalbox-{ws.name}-test-layer"


@contextlib.contextmanager
def target_build_command(*, ws, config, image_layers, target, tag):
    """Gives the `docker build` command of 1 target of the bake file of `ws`.

    The command builds the target on the image `base_image_name(ws)` of the
    daemon, so that a test of 1 layer needs no builder.
    """
    with images.write_bake_file(
        ws=ws,
        config=config,
        image_layers=image_layers,
        dockerfile=Path("/dev/null"),
        context_dir=Path("/"),
    ) as bake_file:
        definition = json.loads(bake_file.path.read_text())["target"][target]
        command = ["docker", "build", "-t", tag]
        for name, value in {**definition["args"], "BASE": base_image_name(ws)}.items():
            command += ["--build-arg", f"{name}={value}"]
        yield [*command, str(bake_file.context_dirs[definition["context"]])]


def feature_layer_build_command(*, ws, config, image_layers):
    """Gives the `docker build` command of the first layer of `image_layers`.

    The command tags the result `layer_image_name(ws)`.
    """
    return target_build_command(
        ws=ws,
        config=config,
        image_layers=image_layers,
        target=images.feature_target(0),
        tag=layer_image_name(ws),
    )


def option_values(*, command, option):
    values = [command[index + 1] for index, item in enumerate(command) if item == option]
    return dict(value.split("=", 1) for value in values)


def build_args(command):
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
